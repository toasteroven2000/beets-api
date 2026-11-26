# Beets API

An HTTP API for reading and changing a beets library, including the import flow. It uses beets' own terminology wherever beets has a word for the concept.

## Language

### Library

**Library**:
The beets database of music, together with the directory holding its files.
_Avoid_: Collection, catalog

**Item**:
A single music file known to the Library.
_Avoid_: Track, song

**Album**:
A group of Items stored as one record in the Library, whose album-level fields can be copied down to its Items.
_Avoid_: Release, record

### Changing metadata

**Modify**:
A change to the metadata of the Items or Albums matched by a query, equivalent to `beet modify`.
_Avoid_: Edit, batch edit

**Modification**:
One requested Modify, from its Preview through to its outcome.
_Avoid_: Edit, job

**Scope**:
Whether a query (in a Modify or a listing) matches Items or Albums, like `beet modify` with or without `-a`. Album-scoped changes to shared fields are copied down to the Album's Items.
_Avoid_: Album flag, mode

**Preview**:
The exact changes a Modification would make, shown before anything changes.
_Avoid_: Diff, pretend, dry run

**Confirm**:
Approving a whole Preview so its changes get applied.
_Avoid_: Approve, commit

**Removal**:
One requested removal of the Items or Albums matched by a query, like `beet remove`: its Preview, then Confirm, which moves their files to the Trash. Files outside the music directory are never moved.
_Avoid_: Delete

### Trash

**Trash**:
The directory named by `BEETS_API_TRASH_DIR` that files are moved into instead of being deleted, one folder per operation. Nothing leaves the Library's files by any other route, so while it is unset every action that would delete a file is refused.
_Avoid_: Deleted, Bin, Archive, Recycle bin

**Purge**:
Deleting Trash folders for good, after a Preview and a Confirm like a Modification's. The only step that cannot be undone.
_Avoid_: Empty, clean up

### Importing

**Import**:
Bringing music files from server paths into the Library. This is a core beets command, not a Plugin.
_Avoid_: Ingest, upload

**Import Path**:
A directory beets-api allows Imports to read from. Whatever is picked for an Import lies inside one.
_Avoid_: Inbox, source folder, drop folder

**Import Task**:
One Album's or one Item's worth of files within an Import, which needs its own Choice.
_Avoid_: Job

**Candidate**:
A possible metadata match for an Import Task, found by a metadata source.
_Avoid_: Result, suggestion

**Choice**:
What to do with an Import Task, such as applying a Candidate, importing as-is, or skipping.
_Avoid_: Decision, answer

### Audit

**Audit**:
The append-only record of every change the API made to the Library or its Trash. Previews, rejected Modifications and skipped Import Tasks change nothing, so they are not in it.
_Avoid_: History, log, revisions

**Audit entry**:
One change to one Album or Item (including its art): when, by which Client and Actor, what changed, and the Modification or Import that caused it.
_Avoid_: Event, revision

**Client**:
The program making a request, named by the caller in the `X-Beets-API-Client` header. Without authentication it is a label, not proof.
_Avoid_: User, caller

**User**:
A person beets-api knows, with its own id. A User is made the first time a request names a new `X-Beets-API-Actor` value, kept as the User's username, and found by that exact value afterwards. Audit entries and Imports point at Users, so a person's history stays theirs.
_Avoid_: Account, member

**Actor**:
The User a Client acted for, named in the `X-Beets-API-Actor` header. beets-api does not sign anyone in, so the Client asserts it, such as beets-web reading it from the proxy that did. It is recorded on Audit entries and on each Choice of an Import, both as the User and as the header value given at the time, so every Library change says who made it. Empty when the Client names nobody, and then there is no User.
_Avoid_: Account, Client

**Extension endpoint**:
An endpoint under `/ext/` for a feature of beets-api itself that beets has no equivalent of, such as Users. Not a beets Plugin.
_Avoid_: Plugin

### Beets extensions

**Plugin**:
An optional beets extension, which can add commands, metadata sources or import steps. A Plugin is _configured_ when beets' config lists it, and _loaded_ when beets actually started it; a configured Plugin can fail to load. Only a loaded Plugin's features are offered.
_Avoid_: Addon, extension

**Plugin endpoint**:
An endpoint under `/plugins/<name>/` for a feature a beets Plugin provides, available only while that Plugin is loaded. The counterpart of an Extension endpoint, which is for beets-api's own features.
_Avoid_: Extension endpoint

**Lyrics fetch**:
One request to fetch lyrics for the Items or Albums a query matches, using the lyrics Plugin, like `beet lyrics`. It takes effect straight away, with no Preview. It skips Items that already have lyrics, and Items another running Lyrics fetch is working on. What it finds is stored in the Library and, when beets writes tags, in the files, with timestamps when the lyrics are synced.
_Avoid_: Lyrics job, lyrics import, lyrics download
