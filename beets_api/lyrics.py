"""Lyrics fetch: `beet lyrics` for what a query matches, run in the background.

It takes effect straight away, with no Preview. Several can run at once; each
claims the Items it will look up, so no two work on the same one.

Items that have lyrics are skipped unless the fetch is forced. A forced fetch
never leaves an Item worse off: its lyrics stay when nothing is found, or when
only plain ones are found for synced ones.
"""

import logging
import threading

from beets import config, plugins, ui
from beets.util.lyrics import Lyrics
from fastapi import HTTPException

from .caller import Caller
from .library import check_query
from .store import Progress, Store

log = logging.getLogger(__name__)

KIND = "lyrics_fetch"


class LyricsFetches:
    def __init__(self, lib, store: Store):
        self.lib = lib
        self.store = store
        self.claimed: set[int] = set()  # Items a running fetch is working on
        self.lock = threading.Lock()

    def _plugin(self):
        for plugin in plugins.find_plugins():
            if plugin.name == "lyrics":
                return plugin
        raise HTTPException(409, "the lyrics Plugin is not loaded")

    def create(self, request: dict, caller: Caller = Caller()) -> dict:
        plugin = self._plugin()
        album, query = request["scope"] == "album", request["query"]
        if not query.strip():
            raise HTTPException(422, "a query is required: an empty one matches the whole Library")
        check_query(query, album)
        if album:
            matched = [item for a in self.lib.albums(query) for item in a.items()]
        else:
            matched = list(self.lib.items(query))

        entries, claim = [], []
        with self.lock:
            for item in matched:
                entry = {"id": item.id, "outcome": None}
                if item.lyrics and not request["force"]:
                    entry["outcome"] = "had_lyrics"
                elif item.id in self.claimed:
                    entry["outcome"] = "in_another_fetch"
                else:
                    claim.append(entry)
                    self.claimed.add(item.id)
                entries.append(entry)
        try:
            result = {"write": ui.should_write(), "items": entries}
            id_ = self.store.create(KIND, "running", request, result)
            threading.Thread(
                target=self._run,
                args=(id_, plugin, result, claim, request["force"], caller),
                daemon=True,
            ).start()
        except BaseException:
            self._release(claim)
            raise
        return self.get(id_)

    def get(self, id_: int) -> dict:
        op = self.store.get(id_, KIND)
        if op is None:
            raise HTTPException(404, "lyrics fetch not found")
        return op

    def _release(self, entries: list[dict]) -> None:
        with self.lock:
            self.claimed.difference_update(e["id"] for e in entries)

    def _run(
        self, id_: int, plugin, result: dict, claimed: list[dict], force: bool, caller: Caller
    ) -> None:
        progress = Progress(self.store, id_, interval=0.5)
        status = "completed"
        try:
            with self.lib.music_dir_context():
                for entry in claimed:
                    try:
                        entry.update(
                            self._fetch(id_, plugin, entry["id"], result["write"], force, caller)
                        )
                    except Exception as exc:
                        log.exception("lyrics fetch %s failed on item %s", id_, entry["id"])
                        entry.update(outcome="failed", error=str(exc))
                    progress.save("running", result)
        except Exception as exc:
            log.exception("lyrics fetch %s failed", id_)
            status, result["error"] = "failed", str(exc)
        finally:
            # Released first, so a fetch seen as finished no longer holds anything.
            self._release(claimed)
            self.store.update(id_, status, result)

    def _fetch(
        self, id_: int, plugin, item_id: int, write: bool, force: bool, caller: Caller
    ) -> dict:
        item = self.lib.get_item(item_id)
        if item is None:
            return {"outcome": "failed", "error": "the Item is no longer in the Library"}
        if item.lyrics and not force:
            return {"outcome": "had_lyrics"}
        old = item.lyrics
        before = _lyrics_fields(plugin, item)
        had_synced = bool(old) and Lyrics.from_item(item).synced
        # beets skips an Item with lyrics unless its config forces it, which would
        # affect Imports too, so it is given the Item without them. Not stored.
        item.lyrics = ""
        # beets' own lookup and storing. The tags are written below instead, as
        # beets doesn't say whether its write worked.
        plugin.add_item_lyrics(item, False)
        item = self.lib.get_item(item_id)  # as it is now: the lookup takes a while
        new = item.lyrics
        fallback = config["lyrics"]["fallback"].get()
        if new == old:
            # Finding nothing and finding the same lyrics look alike from here.
            return {"outcome": "unchanged" if old else "not_found"}
        if old and (new == fallback or (had_synced and not Lyrics.from_item(item).synced)):
            _restore(item, before)
            return {"outcome": "unchanged"}
        self.store.audit(
            "item.lyrics", f"item:{item_id}", {"lyrics": {"old": old, "new": new}}, caller, id_
        )
        lyrics = Lyrics.from_item(item)
        write_failed = False
        if write:
            write_failed = not item.try_write(tags={"synced_lyrics": lyrics.sylt if lyrics.synced else None})
            if not write_failed:
                item.store()  # the file's new modification time
        if new == fallback:
            outcome = "not_found"
        else:
            outcome = "synced" if lyrics.synced else "plain"
        return {"outcome": outcome, "write_failed": write_failed}


def _lyrics_fields(plugin, item) -> dict:
    """The lyrics an Item has, with what beets records about where they came from."""
    names = ["lyrics", *(n for n in plugin.item_types if n.startswith("lyrics_"))]
    return {n: item[n] for n in names if n in item.keys()}


def _restore(item, fields: dict) -> None:
    for name in [n for n in item.keys() if n.startswith("lyrics_") and n not in fields]:
        del item[name]
    for name, value in fields.items():
        item[name] = value
    item.store()
