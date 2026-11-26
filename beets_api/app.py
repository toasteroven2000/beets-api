"""HTTP routes. Run with:

python -m uvicorn --factory beets_api.app:create_app --host 127.0.0.1 --port 8338
"""

import json
from datetime import datetime
import logging
import os
from itertools import islice
from typing import Annotated, Literal

from beets import config
from beets.dbcore.query import ParsingError
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, responses
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .caller import Caller, caller
from .import_paths import browse, import_roots
from .imports import Imports
from .art import AlbumArt
from .audio import audio_response
from .library import default_store_path, open_library, to_json
from .lyrics import LyricsFetches
from .modify import Modifications
from .plugin_status import plugin_status
from .purges import Purges
from .removals import Removals
from .roots import Roots
from .store import Store
from .trash import Trash
from .users import User, UserPage

log = logging.getLogger(__name__)


# A page can't be asked to be bigger: building and sending it blocks the server.
MAX_LIMIT = 1000
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]


class JSONResponse(responses.JSONResponse):
    """Beets builds field names from a set, so their order differs between processes."""

    def render(self, content) -> bytes:
        return json.dumps(
            content, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()


class ModificationRequest(BaseModel):
    scope: Literal["item", "album"]
    query: str
    set: dict[str, str] = Field(default_factory=dict)
    delete: list[str] = Field(default_factory=list)


class RemovalRequest(BaseModel):
    scope: Literal["item", "album"]
    query: str


class PurgeRequest(BaseModel):
    folders: list[str] | None = None
    older_than: datetime | None = None


class LyricsFetchRequest(BaseModel):
    scope: Literal["item", "album"]
    query: str
    # True looks up again the Items that already have lyrics, like `beet lyrics -f`.
    force: bool = False


class ImportRequest(BaseModel):
    paths: list[str]
    singletons: bool = False
    # False imports again what earlier Imports finished or skipped.
    resume: bool = True


class ChoiceRequest(BaseModel):
    prompt_id: str
    action: str
    candidate: int | None = None
    artist: str | None = None
    name: str | None = None
    search_ids: list[str] = Field(default_factory=list)


class MusicDirMiddleware:
    """Beets resolves stored relative paths through a ContextVar, set per context."""

    def __init__(self, app, lib):
        self.app = app
        self.lib = lib

    async def __call__(self, scope, receive, send):
        with self.lib.music_dir_context():
            await self.app(scope, receive, send)


def create_app() -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    lib = open_library()
    store_path = os.environ.get("BEETS_API_DB") or default_store_path()
    log.info("history: %s", store_path)
    store = Store(store_path)
    store.mark_interrupted(("previewing", "queued", "applying", "running", "waiting_for_choice"))
    trash = Trash(os.environ.get("BEETS_API_TRASH_DIR"), lib.directory)
    modifications = Modifications(lib, store)
    removals = Removals(lib, store, trash)
    purges = Purges(store, trash)
    roots = import_roots(os.environ.get("BEETS_API_IMPORT_PATHS"))
    if roots is None:
        log.warning("BEETS_API_IMPORT_PATHS is unset: imports may read any path")
    else:
        log.info("imports allowed from: %s", roots)
    if not trash.configured:
        log.warning("BEETS_API_TRASH_DIR is unset: anything that would delete files is refused")
    else:
        log.info("trash: %s", trash.directory)
        trash.warn_if_inside(roots)
    imports = Imports(lib, store, trash, roots)
    art = AlbumArt(lib, store, trash)
    lyrics = LyricsFetches(lib, store)
    configured_plugins = plugin_status()  # beets loaded them when the Library opened

    app = FastAPI(title="beets-api", default_response_class=JSONResponse)
    app.state.lib = lib
    app.state.store = store
    app.add_middleware(MusicDirMiddleware, lib=lib)

    @app.exception_handler(ParsingError)
    def invalid_query(_: Request, exc: ParsingError):
        return JSONResponse({"detail": f"invalid query: {exc}"}, status_code=400)

    @app.get("/ping")
    def ping():
        return responses.Response(status_code=200)

    @app.get("/list")
    def list_(
        scope: Literal["item", "album"],
        query: str = "",
        limit: Limit = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
        fields: str | None = None,
    ):
        results = lib.albums(query) if scope == "album" else lib.items(query)
        names = fields.split(",") if fields else None
        return {
            "total": len(results),
            "limit": limit,
            "offset": offset,
            "results": [to_json(o, names) for o in islice(results, offset, offset + limit)],
        }

    @app.get("/items/{id_}")
    def get_item(id_: int):
        if (item := lib.get_item(id_)) is None:
            raise HTTPException(404, "item not found")
        return to_json(item)

    @app.get("/items/{id_}/audio", response_class=responses.FileResponse)
    def get_item_audio(id_: int):
        """The Item's file, for playing; only from inside the music directory."""
        if (item := lib.get_item(id_)) is None:
            raise HTTPException(404, "item not found")
        return audio_response(item.path, Roots([lib.directory]), "the item's file is outside the music directory")

    @app.get("/albums/{id_}")
    def get_album(id_: int):
        if (album := lib.get_album(id_)) is None:
            raise HTTPException(404, "album not found")
        return to_json(album)

    @app.get("/albums/{id_}/art", response_class=responses.FileResponse)
    def get_album_art(id_: int):
        return responses.FileResponse(art.file(id_))

    @app.put("/albums/{id_}/art")
    async def put_album_art(
        id_: int, request: Request, who: Annotated[Caller, Depends(caller)]
    ):
        """The body is the image itself (JPEG or PNG), not a multipart form."""
        data = await request.body()
        return await run_in_threadpool(art.upload, id_, data, who)

    @app.delete("/albums/{id_}/art")
    def delete_album_art(id_: int, who: Annotated[Caller, Depends(caller)]):
        if (entry := art.remove(id_, who)) is None:
            return responses.Response(status_code=204)
        return entry

    @app.get("/audit")
    def get_audit(
        target: str | None = None,
        action: Annotated[list[str], Query()] = [],
        operation_id: int | None = None,
        user_id: int | None = None,
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        """Every change made to the Library through the API, newest first."""
        total, entries = store.audit_page(limit, offset, target, action, operation_id, user_id)
        return {"total": total, "limit": limit, "offset": offset, "results": entries}

    @app.get("/audit/{id_}")
    def get_audit_entry(id_: int):
        if (entry := store.audit_entry(id_)) is None:
            raise HTTPException(404, "audit entry not found")
        return entry

    @app.get("/config")
    def get_config():
        return config.flatten(redact=True)

    @app.get("/plugins")
    def get_plugins():
        """Each configured Plugin, whether beets loaded it, and why not."""
        return configured_plugins

    # Plugin endpoints: each works only while its Plugin is loaded.
    @app.post("/plugins/lyrics/fetches", status_code=202)
    def create_lyrics_fetch(body: LyricsFetchRequest, who: Annotated[Caller, Depends(caller)]):
        """Fetch lyrics for what a query matches, like `beet lyrics`. Poll until not `running`."""
        return lyrics.create(body.model_dump(), who)

    @app.get("/plugins/lyrics/fetches/{id_}")
    def get_lyrics_fetch(id_: int):
        return lyrics.get(id_)

    @app.post("/modifications", status_code=202)
    def create_modification(body: ModificationRequest):
        return modifications.create(body.model_dump())

    @app.get("/modifications")
    def list_modifications(
        status: Annotated[list[str], Query()] = [],
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return modifications.page(status, limit, offset)

    @app.get("/modifications/{id_}")
    def get_modification(id_: int):
        return modifications.get(id_)

    @app.post("/modifications/{id_}/confirm", status_code=202)
    def confirm_modification(id_: int, who: Annotated[Caller, Depends(caller)]):
        return modifications.confirm(id_, who)

    @app.post("/removals", status_code=202)
    def create_removal(body: RemovalRequest):
        """Preview removing what a query matches, and deleting its files. Confirm applies it."""
        return removals.create(body.model_dump())

    @app.get("/removals")
    def list_removals(
        status: Annotated[list[str], Query()] = [],
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return removals.page(status, limit, offset)

    @app.get("/removals/{id_}")
    def get_removal(id_: int):
        return removals.get(id_)

    @app.post("/removals/{id_}/confirm", status_code=202)
    def confirm_removal(id_: int, who: Annotated[Caller, Depends(caller)]):
        return removals.confirm(id_, who)

    @app.get("/trash")
    def get_trash():
        """What is in the Trash, a folder per operation."""
        return purges.listing()

    @app.post("/purges", status_code=202)
    def create_purge(body: PurgeRequest):
        """Preview deleting Trash folders for good. With no filters, all of them."""
        return purges.create(body.model_dump(mode="json"))

    @app.get("/purges")
    def list_purges(
        status: Annotated[list[str], Query()] = [],
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return purges.page(status, limit, offset)

    @app.get("/purges/{id_}")
    def get_purge(id_: int):
        return purges.get(id_)

    @app.post("/purges/{id_}/confirm", status_code=202)
    def confirm_purge(id_: int, who: Annotated[Caller, Depends(caller)]):
        return purges.confirm(id_, who)

    @app.get("/import-paths")
    def get_import_paths(
        path: str | None = None,
        limit: Limit = 200,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        """Without a path, the Import Paths; with one, a page of that directory's children."""
        return browse(roots, path, limit, offset)

    @app.get("/import-paths/audio", response_class=responses.FileResponse)
    def get_import_path_audio(path: str):
        """A file under an Import Path, for playing before it is imported."""
        if not os.path.isabs(path):
            raise HTTPException(400, "path must be absolute")
        return audio_response(os.path.normpath(path), roots, "path is outside BEETS_API_IMPORT_PATHS")

    @app.post("/imports", status_code=202)
    def create_import(body: ImportRequest, who: Annotated[Caller, Depends(caller)]):
        return imports.start(body.model_dump(), who)

    @app.get("/imports")
    def list_imports(
        status: Annotated[list[str], Query()] = [],
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        """Import history, newest first."""
        return imports.page(status, limit, offset)

    @app.get("/imports/{id_}")
    def get_import(id_: int):
        return imports.get(id_)

    @app.get("/imports/{id_}/tasks")
    def import_tasks(
        id_: int,
        state: Annotated[list[str], Query()] = [],
        limit: Annotated[int, Query(ge=1)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        """The Import Tasks beets expects, each done, current or pending, in the order it will ask."""
        return imports.tasks(id_, state, limit, offset)

    @app.post("/imports/{id_}/choice", status_code=202)
    def choose(id_: int, body: ChoiceRequest, who: Annotated[Caller, Depends(caller)]):
        return imports.choose(id_, body.model_dump(), who)

    @app.get("/imports/{id_}/undo")
    def preview_undo(id_: int):
        """What undoing the Import would remove, and why it may not be undone."""
        return imports.undo_preview(id_)

    @app.post("/imports/{id_}/undo", status_code=202)
    def undo_import(id_: int, who: Annotated[Caller, Depends(caller)]):
        """Remove what the Import added and the files it copied. 409 when unsafe."""
        return imports.undo(id_, who)

    @app.delete("/imports/{id_}", status_code=202)
    def abort_import(id_: int, who: Annotated[Caller, Depends(caller)]):
        return imports.abort(id_, who)

    # Features of beets-api itself, which beets has no equivalent of.
    ext = APIRouter(prefix="/ext", tags=["ext"])

    @ext.get("/users", response_model=UserPage)
    def list_users(
        username: Annotated[str | None, Query(description="Only the User with exactly this username.")] = None,
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        """Everyone who has made a change through the API, oldest first."""
        total, users = store.users.page(limit, offset, username)
        return {"total": total, "limit": limit, "offset": offset, "results": users}

    @ext.get("/users/{id_}", response_model=User, responses={404: {"description": "No User has this id"}})
    def get_user(id_: int):
        if (user := store.users.get(id_)) is None:
            raise HTTPException(404, "user not found")
        return user

    app.include_router(ext)
    return app
