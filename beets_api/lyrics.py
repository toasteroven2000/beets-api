"""Lyrics fetch: `beet lyrics` for what a query matches, run in the background.

It takes effect straight away, with no Preview. Several can run at once; each
claims the Items it will look up, so no two work on the same one.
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
                if item.lyrics:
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
                target=self._run, args=(id_, plugin, result, claim, caller), daemon=True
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

    def _run(self, id_: int, plugin, result: dict, claimed: list[dict], caller: Caller) -> None:
        progress = Progress(self.store, id_, interval=0.5)
        status = "completed"
        try:
            with self.lib.music_dir_context():
                for entry in claimed:
                    try:
                        entry.update(self._fetch(id_, plugin, entry["id"], result["write"], caller))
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

    def _fetch(self, id_: int, plugin, item_id: int, write: bool, caller: Caller) -> dict:
        item = self.lib.get_item(item_id)
        if item is None:
            return {"outcome": "failed", "error": "the Item is no longer in the Library"}
        if item.lyrics:
            return {"outcome": "had_lyrics"}
        old = item.lyrics
        # beets' own lookup and storing. The tags are written below instead, as
        # beets doesn't say whether its write worked.
        plugin.add_item_lyrics(item, False)
        item = self.lib.get_item(item_id)  # as it is now: the lookup takes a while
        new = item.lyrics
        if new == old:
            return {"outcome": "not_found"}
        self.store.audit(
            "item.lyrics", f"item:{item_id}", {"lyrics": {"old": old, "new": new}}, caller, id_
        )
        lyrics = Lyrics.from_item(item)
        write_failed = False
        if write:
            write_failed = not item.try_write(tags={"synced_lyrics": lyrics.sylt if lyrics.synced else None})
            if not write_failed:
                item.store()  # the file's new modification time
        if new == config["lyrics"]["fallback"].get():
            outcome = "not_found"
        else:
            outcome = "synced" if lyrics.synced else "plain"
        return {"outcome": outcome, "write_failed": write_failed}
