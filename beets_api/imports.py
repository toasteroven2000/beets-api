"""The beets importer, with its prompts answered over HTTP.

A beets import runs in its own thread. When beets asks for a Choice, the thread
publishes a prompt and waits until a request answers it.
"""

import logging
import os
import queue
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from beets import config
from beets.autotag import tag_album, tag_item
from beets.importer import Action, DuplicateAction, ImportAbortError, ImportSession
from beets.importer.tasks import ImportTaskFactory
from fastapi import HTTPException

from .caller import Caller
from .changes import AlbumImport, ItemImport, Replaced
from .roots import Roots
from .trash import Trash
from .library import forget_cached_paths, json_value, to_json
from .store import Store
from .undo import Undo, import_mode

log = logging.getLogger(__name__)

KIND = "import"
ACTIONS = {
    "asis": Action.ASIS,
    "skip": Action.SKIP,
    "tracks": Action.TRACKS,
    "albums": Action.ALBUMS,
}
DUPLICATE_ACTIONS = {
    "skip": DuplicateAction.SKIP,
    "keep": DuplicateAction.KEEP,
    "remove": DuplicateAction.REMOVE,
    "merge": DuplicateAction.MERGE,
}


def _paths(paths) -> list[str]:
    return [json_value(p) for p in paths]


# Fields a person checks a Candidate by. They are sent whether or not they
# change, so a client can show what a Candidate is, not only what it changes.
SHOWN_FIELDS = (
    "albumartist", "album", "year", "month", "day", "label", "catalognum",
    "country", "media", "albumtype", "artist", "title", "track", "disc", "length",
)


def _track_changes(item, data: dict) -> dict:
    changes = {
        key: {"old": json_value(item.get(key)), "new": json_value(value)}
        for key, value in data.items()
        if item.get(key) != value
    }
    fields = {
        key: {"old": json_value(item.get(key)), "new": json_value(data.get(key, item.get(key)))}
        for key in SHOWN_FIELDS
    }
    return {"path": json_value(item.path), "changes": changes, "fields": fields}


def _describe_album_match(index: int, match) -> dict:
    info = match.info
    return {
        "index": index,
        "distance": float(match.distance),
        "artist": info.get("artist"),
        "album": info.get("album"),
        "year": info.get("year"),
        "id": info.get("album_id"),
        "data_source": info.get("data_source"),
        "tracks": [_track_changes(item, data) for item, data in match.merged_pairs],
        "extra_items": [json_value(i.path) for i in match.extra_items],
        "extra_tracks": [t.get("title") for t in match.extra_tracks],
    }


def _describe_track_match(index: int, match) -> dict:
    info = match.info
    return {
        "index": index,
        "distance": float(match.distance),
        "artist": info.get("artist"),
        "title": info.get("title"),
        "id": info.get("track_id"),
        "data_source": info.get("data_source"),
        "track": _track_changes(match.item, dict(info.item_data)),
    }


def _summary(op: dict) -> dict:
    """An Import without its prompt, whose Candidates can be large."""
    result = op["result"]
    outcomes = result.get("outcomes", [])
    counts = {
        "choices": len(result["choices"]),
        "tasks": len(outcomes),
        "skipped": sum(o["skipped"] for o in outcomes),
        "items": sum(len(o["items"]) for o in outcomes),
    }
    keys = ("id", "status", "request", "created_at", "updated_at")
    return {k: op[k] for k in keys} | {"counts": counts}


def plan_tasks(session) -> list[tuple[str, ...]]:
    """The Import Tasks beets will find, in the order it will ask, found the way it finds them.

    One per folder of music (or per file when importing singletons), each as its
    paths, leaving out what an earlier Import already finished. It is an estimate:
    choosing "Import as tracks" or "Group albums" for a folder changes the Tasks
    after it, which beets can't know of yet.
    """
    session.set_config(config["import"])  # beets does this again when it runs
    plan = []
    for toppath in session.paths:
        session.ask_resume(toppath)  # what a resumed Import skips depends on it
        for dirs, paths in ImportTaskFactory(toppath, session).paths():
            if session.config["singletons"]:
                plan += [(json_value(p),) for p in paths if not session.already_imported(toppath, [p])]
            elif not session.already_imported(toppath, dirs):
                plan.append(tuple(json_value(d) for d in dirs))
    return plan


class ApiImportSession(ImportSession):
    def __init__(
        self, lib, paths: list[str], op_id: int, store: Store, trash: Trash,
        caller: Caller = Caller(), mode: str | None = None, resume: bool = True,
    ):
        super().__init__(lib, None, [os.fsencode(p) for p in paths], None)
        self.op_id = op_id
        self.store = store
        self.trash = trash
        self.client = caller.client
        self.started_by = caller
        # Who gave the Choice that decided each Task, so each Library change is
        # attributed to the person who made it, not only to whoever started the Import.
        self.deciders: dict[int, Caller] = {}
        self.mode = mode
        self.resume = resume
        self.expected: int | None = None  # Tasks beets will ask about, counted at the start
        self.plan: list[tuple[str, ...]] = []  # those Tasks, in the order beets will ask
        self.finished: set[tuple[str, ...]] = set()  # the paths of the Tasks beets has finished
        self.tasks_done = 0  # Tasks beets has finished, skipped ones too
        self.lock = threading.Lock()
        self.answers: queue.Queue = queue.Queue()
        self.prompt: dict | None = None
        self.abort_requested = False
        self.history: list[dict] = []
        self.tasks: list = []

    def already_imported(self, toppath, paths) -> bool:
        # beets' incremental history would skip a folder even with resume off.
        return self.resume and super().already_imported(toppath, paths)

    def _save(self, status: str, **extra) -> None:
        result = {
            "prompt": self.prompt, "choices": self.history, "mode": self.mode,
            "actor": self.started_by.actor, "user_id": self.started_by.user_id,
            "expected_tasks": self.expected, "tasks_done": self.tasks_done,
        } | extra
        self.store.update(self.op_id, status, result)

    def _ask(self, task, kind: str, choices: list[str], **details) -> dict:
        with self.lock:
            if self.abort_requested:
                raise ImportAbortError()
            self.prompt = {
                "id": str(uuid.uuid4()),
                "kind": kind,
                "paths": _paths(task.paths),
                "choices": [*choices, "abort"],
                **details,
            }
            self._save("waiting_for_choice")
        answer = self.answers.get()
        if kind != "duplicate":
            self.deciders[id(task)] = Caller(self.client, answer.get("actor"), answer.get("user_id"))
        self.history.append({"paths": _paths(task.paths), "kind": kind, **answer})
        self._save("running")
        if answer["action"] == "abort":
            raise ImportAbortError()
        return answer

    def answer(self, request: dict) -> None:
        with self.lock:
            prompt = self.prompt
            if prompt is None or prompt["id"] != request["prompt_id"]:
                raise HTTPException(409, "this prompt is no longer current")
            action = request["action"]
            if action not in prompt["choices"]:
                raise HTTPException(422, f"choose one of {prompt['choices']}")
            if prompt["kind"] == "duplicate" and action == "remove":
                self.trash.require()  # the old files go to the Trash
            if action == "apply" and not (
                request["candidate"] is not None
                and 0 <= request["candidate"] < len(prompt["candidates"])
            ):
                raise HTTPException(422, "apply needs a valid candidate index")
            if action == "search" and not (
                request["search_ids"] or (request["artist"] and request["name"])
            ):
                raise HTTPException(422, "search needs search_ids, or artist and name")
            self.prompt = None
            self.answers.put(request)

    def abort(self, caller: Caller = Caller()) -> None:
        with self.lock:
            self.abort_requested = True
            if self.prompt is not None:
                self.prompt = None
                self.answers.put(
                    {"prompt_id": None, "action": "abort", "actor": caller.actor, "user_id": caller.user_id}
                )

    def _choices(self, candidates, base: list[str]) -> list[str]:
        return (["apply"] if candidates else []) + base

    def _track(self, task) -> None:
        """Audit the task once beets has finished it, files and all."""
        if task in self.tasks:
            return
        self.tasks.append(task)
        finalize = task.finalize

        def finalize_and_audit(session):
            finalize(session)
            self._audit(task)
            with self.lock:
                self.finished.add(tuple(_paths(task.paths)))
                self.tasks_done += 1
                self._save("waiting_for_choice" if self.prompt else "running")

        task.finalize = finalize_and_audit

    def _audit(self, task) -> None:
        if task.skip:
            return
        match = (
            {"data_source": task.match.info.get("data_source"),
             "id": task.match.info.get("album_id" if task.is_album else "track_id")}
            if task.match and task.choice_flag is Action.APPLY else "asis"
        )
        source = _paths(task.paths)
        if task.is_album:
            target = f"album:{task.album.id}"
            changes = AlbumImport(source, match, [to_json(i, ["id", "path"]) for i in task.imported_items()])
        else:
            target = f"item:{task.item.id}"
            changes = ItemImport(source, match, json_value(task.item.path))
        model = target.split(":")[0]
        decider = self.deciders.get(id(task), self.started_by)
        self.store.audit(f"{model}.import", target, changes, decider, self.op_id)
        # Only the "remove" Choice deletes the duplicates from the Library.
        if getattr(task, "api_removed_duplicates", None):
            for dup in task.api_removed_duplicates:
                trashed, left = task.api_trashed.get(dup["id"], ([], []))
                self.store.audit(
                    f"{dup['model']}.remove", f"{dup['model']}:{dup['id']}",
                    Replaced(dup["fields"], target, trashed, left),
                    Caller(self.client, dup["actor"], dup["user_id"]), self.op_id,
                )

    def choose_match(self, task):
        self._track(task)
        while True:
            answer = self._ask(
                task,
                "album",
                self._choices(task.candidates, ["asis", "skip", "tracks", "albums", "search"]),
                current={"artist": task.cur_artist, "album": task.cur_album},
                recommendation=task.rec.name,
                candidates=[_describe_album_match(i, m) for i, m in enumerate(task.candidates)],
            )
            action = answer["action"]
            if action == "apply":
                return task.candidates[answer["candidate"]]
            if action != "search":
                return ACTIONS[action]
            _, _, proposal = tag_album(
                task.items, answer["artist"], answer["name"], answer["search_ids"]
            )
            task.candidates, task.rec = proposal

    def choose_item(self, task):
        self._track(task)
        while True:
            answer = self._ask(
                task,
                "item",
                self._choices(task.candidates, ["asis", "skip", "search"]),
                current={"artist": task.item.artist, "title": task.item.title},
                recommendation=task.rec.name,
                candidates=[_describe_track_match(i, m) for i, m in enumerate(task.candidates)],
            )
            action = answer["action"]
            if action == "apply":
                return task.candidates[answer["candidate"]]
            if action != "search":
                return ACTIONS[action]
            task.candidates, task.rec = tag_item(
                task.item, answer["artist"], answer["name"], answer["search_ids"]
            )

    def get_duplicate_action(self, task, found_duplicates):
        fields = ["id", "albumartist", "album"] if task.is_album else ["id", "artist", "title"]
        choices = ["skip", "keep", "remove", *(["merge"] if task.is_album else [])]
        answer = self._ask(
            task,
            "duplicate",
            choices,
            existing=[to_json(d, fields) for d in found_duplicates],
        )
        if answer["action"] == "remove":
            model = "album" if task.is_album else "item"
            task.api_removed_duplicates = [
                {"model": model, "id": d.id, "fields": to_json(d),
                 "actor": answer.get("actor"), "user_id": answer.get("user_id")}
                for d in found_duplicates
            ]
            task.api_trashed = {}
            # beets' own remove_duplicates deletes the old files; this moves them to the Trash.
            task.remove_duplicates = lambda lib: self._trash_duplicates(task, lib)
        return DUPLICATE_ACTIONS[answer["action"]]

    def _trash_duplicates(self, task, lib) -> None:
        for dup in task.find_duplicates(lib):
            if task.is_album:
                files = [*(i.path for i in dup.items()), dup.artpath]
                dup.remove(delete=False, with_items=True)
            else:
                files = [dup.path]
                dup.remove(delete=False)
            task.api_trashed[dup.id] = self.trash.put_all(str(self.op_id), files)

    def _outcomes(self) -> list[dict]:
        outcomes = []
        for task in self.tasks:
            items = [] if task.skip else task.imported_items()
            outcomes.append({
                "paths": _paths(task.paths),
                "skipped": task.skip,
                "items": [to_json(i, ["id", "album_id", "path"]) for i in items if i.id],
            })
        return outcomes

    def execute(self) -> None:
        try:
            try:
                self.plan = plan_tasks(self)
                self.expected = len(self.plan)
            except Exception:  # progress is a courtesy: never stop an Import over it
                log.exception("could not count the tasks of import %s", self.op_id)
            self._save("running")
            self.run()
            status = "aborted" if self.abort_requested else "completed"
            extra = {}
        except Exception as exc:
            log.exception("import %s failed", self.op_id)
            status, extra = "failed", {"error": str(exc)}
        # An abort Choice ends the run the same way as an abort request.
        if any(c["action"] == "abort" for c in self.history):
            status = "aborted"
        self.prompt = None
        self.plan = []  # nothing is left to come
        self._save(status, outcomes=self._outcomes(), **extra)

    def planned(self) -> list[dict]:
        """Each planned Task and where it is: done, current (being asked about) or pending."""
        with self.lock:
            current = tuple(self.prompt["paths"]) if self.prompt else None
            return [
                {"paths": list(key),
                 "state": "done" if key in self.finished else "current" if key == current else "pending"}
                for key in self.plan
            ]


class Imports:
    def __init__(self, lib, store: Store, trash: Trash, roots: Roots | None = None):
        self.lib = lib
        self.store = store
        self.roots = roots
        self.trash = trash
        self.undoer = Undo(lib, store, trash)
        # Undoing moves files, so it runs in the background, one at a time.
        self.undo_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="undo")
        self.undoing: set[int] = set()
        self.lock = threading.Lock()
        self.sessions: dict[str, ApiImportSession] = {}
        self.active: ApiImportSession | None = None

    def start(self, request: dict, caller: Caller = Caller()) -> dict:
        paths = request["paths"]
        if not paths:
            raise HTTPException(422, "no paths given")
        if missing := [p for p in paths if not os.path.exists(p)]:
            raise HTTPException(422, f"paths do not exist: {missing}")
        if self.roots is not None and (
            outside := [p for p in paths if not self.roots.contains(p)]
        ):
            raise HTTPException(403, f"paths are outside BEETS_API_IMPORT_PATHS: {outside}")
        with self.lock:
            if self.active is not None:
                raise HTTPException(409, f"import {self.active.op_id} is still active")
            if self.undoing:
                raise HTTPException(409, f"an undo of import {min(self.undoing)} is still running")
            # Beets' import config is global, which is why one Import runs at a time.
            settings = config["import"]
            settings["autotag"] = True  # Without autotag there are no prompts.
            # Finished Import Tasks are skipped if re-imported, unless this Import
            # is to consider them again. Without resume, beets neither reads nor
            # changes earlier progress.
            resume = request.get("resume", True)
            settings["resume"] = resume
            settings["quiet"] = False
            settings["pretend"] = False
            settings["singletons"] = request["singletons"]
            forget_cached_paths(self.lib)
            # Kept with the Import: config can change later, and undo depends on it.
            mode = import_mode(settings)
            result = {"prompt": None, "choices": [], "mode": mode, "expected_tasks": None, "tasks_done": 0}
            id_ = self.store.create(KIND, "running", request, result)
            session = ApiImportSession(self.lib, paths, id_, self.store, self.trash, caller, mode, resume)
            self.sessions[id_] = session
            self.active = session
        threading.Thread(target=self._run, args=(session,), daemon=True).start()
        return self.get(id_)

    def _run(self, session: ApiImportSession) -> None:
        try:
            with self.lib.music_dir_context():
                session.execute()
        finally:
            with self.lock:
                self.active = None

    def _load(self, id_: int) -> dict:
        """The Import as stored, for saving back."""
        op = self.store.get(id_, KIND)
        if op is None:
            raise HTTPException(404, "import not found")
        return op

    def get(self, id_: int) -> dict:
        op = self._load(id_)
        return op | {"result": self._with_users(op["result"]), "undoing": id_ in self.undoing}

    def _with_users(self, result: dict) -> dict:
        """Each `user_id` shown as its User."""
        choices = result.get("choices", [])
        users = self.store.users.describe([result.get("user_id"), *(c.get("user_id") for c in choices)])
        shown = result | {"choices": [c | {"user": users.get(c.get("user_id"))} for c in choices]}
        if "user_id" in result:
            shown["user"] = users.get(result["user_id"])
        return shown

    def tasks(self, id_: int, states: list[str], limit: int, offset: int) -> dict:
        """The Tasks an active Import expects, in the order beets will ask. Empty once it ends."""
        self._load(id_)
        if unknown := sorted(set(states) - {"done", "current", "pending"}):
            raise HTTPException(422, f"states are done, current and pending, not {unknown}")
        session = self.sessions.get(id_)
        planned = [t for t in (session.planned() if session else []) if not states or t["state"] in states]
        return {"total": len(planned), "limit": limit, "offset": offset, "results": planned[offset:offset + limit]}

    def page(self, statuses: list[str], limit: int, offset: int) -> dict:
        total, ops = self.store.page(KIND, statuses, limit, offset)
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "results": [_summary(op) for op in ops],
        }

    def _active_session(self, id_: int) -> ApiImportSession:
        self._load(id_)
        with self.lock:
            active = self.active
        if active is None or active.op_id != id_:
            raise HTTPException(409, "this import is not active")
        return active

    def choose(self, id_: int, request: dict, caller: Caller = Caller()) -> dict:
        self._active_session(id_).answer(request | {"actor": caller.actor, "user_id": caller.user_id})
        return self.get(id_)

    def abort(self, id_: int, caller: Caller = Caller()) -> dict:
        self._active_session(id_).abort(caller)
        return self.get(id_)

    def undo_preview(self, id_: int) -> dict:
        """What undoing the Import would remove, and whether it may. Changes nothing."""
        return self.undoer.plan(self._load(id_), self._is_active(id_))

    def undo(self, id_: int, caller: Caller = Caller()) -> dict:
        """Refuse now if it is unsafe; otherwise undo in the background.

        Poll the Import: `undoing` is true until it finishes, then `result.undone`
        is set, or `result.undo_error` says what went wrong.
        """
        plan = self.undoer.plan(self._load(id_), self._is_active(id_))  # reads only
        if not plan["allowed"]:
            raise HTTPException(409, "cannot undo this Import: " + "; ".join(plan["reasons"]))
        with self.lock:  # no Import starts, nor another undo runs, meanwhile
            if self.undoing:
                raise HTTPException(409, f"an undo of import {min(self.undoing)} is still running")
            self.undoing.add(id_)
        self.undo_executor.submit(self._undo, id_, caller)
        return self.get(id_)

    def _undo(self, id_: int, caller: Caller) -> None:
        try:
            with self.lib.music_dir_context():
                self.undoer.run(self._load(id_), False, caller)
        except Exception as exc:
            log.exception("undo of import %s failed", id_)
            op = self._load(id_)
            error = exc.detail if isinstance(exc, HTTPException) else str(exc)
            self.store.update(id_, op["status"], op["result"] | {"undo_error": error})
        finally:
            with self.lock:
                self.undoing.discard(id_)

    def _is_active(self, id_: int) -> bool:
        return self.active is not None and self.active.op_id == id_
