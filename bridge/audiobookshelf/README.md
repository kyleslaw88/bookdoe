# bookdoe Audiobookshelf bridge

A small standalone service that lets Music Assistant's **stock Audiobookshelf provider** play bookdoe
audiobooks and podcasts. It speaks the Audiobookshelf server API to Music Assistant (MA) and bookdoe's
player API (`/api/player/v1`, device tokens) on the other side. Nothing is installed in MA, so MA
add-on updates cannot wipe it. User guide: [docs/MUSIC_ASSISTANT.md](../../docs/MUSIC_ASSISTANT.md).

**LAN only.** The bridge speaks plain HTTP and trusts whoever holds a bridge credential. Bind it to
the LAN address and never forward its port or put it behind a public proxy.

## Run

```sh
docker compose up -d   # see docker-compose.yml; the image is built on the workbench, never on the NAS
```

| Variable | Meaning |
| --- | --- |
| `BRIDGE_BOOKDOE_URL` | bookdoe base URL (required) |
| `BRIDGE_USERS` | comma list of bridge users, e.g. `alice,bob,carol` (required) |
| `BRIDGE_USER_<NAME>_BOOKDOE_TOKEN` or `..._FILE` | that user's bookdoe device token `alxd_...` (required) |
| `BRIDGE_USER_<NAME>_SEPARATE_ITEMS` | `1` gives this user their own item ids (`<name>~...`) **and** title prefix, so Music Assistant keeps each person's copy of a shared book as a separate entry (ids alone or titles alone still merge). Default off: leave it off for a single-user install |
| `BRIDGE_USER_<NAME>_TITLE_PREFIX` | the title prefix used with `SEPARATE_ITEMS`; default `Name: ` |
| `BRIDGE_USER_<NAME>_SHOW_UNCERTAIN_SERIES` | `1` also shows this user's uncertain series (one book whose only series evidence is uncertain or rejected), like "Show uncertain series" on bookdoe's Series page. Default off: they are left out of series lists, series pages, author pages, item metadata and search |
| `BRIDGE_USER_<NAME>_PASSWORD` or `..._FILE` | what is typed into MA as password (the user name is the bridge user) |
| `BRIDGE_USER_<NAME>_API_KEY` or `..._FILE` | alternative: typed into MA as "API token" (16+ characters) |
| `BRIDGE_HOST` / `BRIDGE_PORT` | bind address (default `127.0.0.1`, the image sets `0.0.0.0`) and port (`13378`) |
| `BRIDGE_DATA_DIR` | `/data`: signing key, sessions, measured durations. Keep it on a volume |
| `BRIDGE_FFPROBE`, `BRIDGE_PROBE_CONCURRENCY`, `BRIDGE_PROBE_TIMEOUT`, `BRIDGE_PROBE_WAIT` | duration probing (below) |
| `BRIDGE_SESSION_TTL_HOURS` | idle sessions older than this are dropped (48) |
| `BRIDGE_LOGIN_MAX_FAILURES` | failed logins per client address and 10 minutes before 429 (10) |
| `BRIDGE_API_TIMEOUT` | seconds before a catalogue or progress call to bookdoe gives up (15; connect limit 5). Streams keep a long limit |
| `BRIDGE_LOG_LEVEL` | `INFO` |

Whatever the setting, the bridge answers 404 for any item outside the logged-in user's bookdoe shelf, and
progress is only ever written to the account of the login that made the request.

A book newly added in bookdoe can take up to 15 seconds to show up in Music Assistant (the bridge caches the library list that long).

Catalogue reads that fail because bookdoe is restarting (connection dropped, 502/503/504) are retried for about 30 seconds before the bridge answers 502; writes are not retried here, the last unsent position is resent on the next sync or close.

Tokens and credentials are read from the environment or `_FILE` secret files only; they are not in the image or the repository.

## How it behaves

- **Accounts.** Each bridge user has its own bridge credential and maps to exactly one bookdoe device token,
  so catalogue (kids' shelves included), positions and writes are per person. Login tokens are derived
  (HMAC) from a signing key kept in the data directory, so the tokens MA stored survive a restart and a
  container re-create (as long as the data directory is kept). Open playback sessions are persisted too.
- **Surface.** login / authorize / refresh / logout, libraries, items (books, podcasts and episodes), covers,
  authors, narrators, series, collections, search, home shelves, playback sessions (single and multi-file),
  session sync and close, offline sessions (`POST /api/session/local`, `/api/session/local-all`), progress read /
  write / delete (`GET /api/me/progress` for the whole list, `PATCH /api/me/progress/batch/update` for a queue),
  items in progress, the media routes other ABS players use (below) and the socket.io handshake (no live events are pushed:
  MA re-syncs on its own schedule). Unknown endpoints answer `404 {"error": ...}`.
- **Browsing.** Series lists, series pages and an author's series give the books in series order (bookdoe's
  position, books without one last) with the position in `media.metadata.series.sequence`. There is one collection,
  `Favorites`: the user's bookdoe favourites that have an audiobook, newest first. `GET /api/libraries/<id>/search?q=`
  matches title, author, narrator and series name (case-insensitive) and returns ABS's `book` / `authors` /
  `narrators` / `series` lists (podcasts: `podcast`, by show title), each at most `limit` (12) long.
- **Durations.** bookdoe's `duration_seconds` when present, otherwise `ffprobe` measures the file once (reading
  it through a loopback URL with a one-time key, so ffprobe never sees a credential) and the result is cached
  in `/data/durations.json`. A request waits at most `BRIDGE_PROBE_WAIT` seconds for probes; the rest finishes
  in the background and shows up on MA's next sync (the item's `updatedAt` moves).
  The loopback probe URL forwards `Range`, and ffprobe hanging up once it has read enough is debug-logged, not a
  500. ffprobe tries the container duration, then stream durations, then a 100 MB probesize, then size / bit rate. A file ffprobe rejects as `Invalid data found when processing input`
  (corrupt, truncated, unsupported codec) stays without a duration and is logged at INFO, not WARNING; it is retried hourly.
- **Progress.** Resume comes from bookdoe (file + seconds, mapped onto the whole book); writes go back for the
  mapped account. A finished book is saved as 100 % (bookdoe has no device route for "finished").
  Progress is stored in bookdoe per person, so it shows in bookdoe's web (Continue listening, Resume) and follows
  the listener between bookdoe's own players and any Audiobookshelf client.
- **Conflicts.** Every write carries the time the client made the update: `lastUpdate` from a progress `PATCH`,
  `updatedAt` from an offline session (both epoch ms), and the time of arrival for a live session sync, which has
  none. bookdoe judges by it (docs/PLAYER_API.md, "Conflict rule"): the latest update wins, whichever client sent
  the last request, and a finished book is never un-finished by an older update. A refused update is not an
  error: an offline session answers `progressSynced: false`, the client reads the newer state on its next sync.
- **Offline queues.** `local-all` and `batch/update` apply their entries oldest first (by timestamp, else as
  sent); `local-all` answers `{results: [{id, success, progressSynced}]}` in the order sent. An entry that fails
  (an item off this person's shelf, bookdoe down) is that entry's answer, never the whole batch's.
- **Items in progress.** `GET /api/me/items-in-progress` lists books and podcast episodes together, newest first by
  bookdoe's `updated_at`. A podcast is its show with `mediaType: "podcast"` and `recentEpisode` (the episode id).
  When no episode is in progress, the show listened to last (remembered in `/data/last_show.json` from the
  bridge's own playback and progress writes; bookdoe dates only episodes still in progress) comes with its next
  unplayed episode as `recentEpisode`. Listening done only in bookdoe's own web player is not seen here.
- **`/api/me`.** Built from one progress read and the cached show details (no read per book); episode
  `lastUpdate` is bookdoe's time for in-progress episodes and 0 when bookdoe has none.
- **Streaming and download for other ABS players.** `GET /api/items/<id>/file/<ino>` streams one audio file by the
  `ino` the item lists in `audioFiles` (Plappa streams this way), with the bridge credential as `Authorization: Bearer`
  or `?token=`; `.../file/<ino>/download` is the same file as an attachment (the official app downloads a multipart book
  one file at a time). `GET /public/session/<session id>/track/<index>` (index from 1) is the official app's stream
  URL; as in Audiobookshelf the open session's id (128 random bits) is its credential and dies with the session.
  All three keep `Range` (seeking in large m4b and mp3 files; bookdoe answers 206) and bookdoe's content type
  (`audio/mp4` for m4b and m4a, `audio/mpeg` for mp3), which the tracks also list as `mimeType`. Only a file listed
  in the manifest bookdoe gives this account is served: an id with `..`, `/` or `\` is refused before bookdoe is asked,
  and bookdoe only serves library files inside an enabled root.
- **Chapters.** A single-file book has bookdoe's chapters: the file's tags, or the chapters stored at scan time when
  the file cannot be probed. A multipart book without them gets one chapter per track, as Audiobookshelf does.
- **Safety.** Stream URLs are per session (`/bridge/stream/<random key>/<n>`) and die with the session. A broken
  item is skipped and logged, never fatal for the list it is in. Logs carry no token, password, stream key or session id.

## Tests

```sh
pip install -r requirements-test.txt aioaudiobookshelf==0.1.25   # the client version MA 2.10.13 pins
PYTHONPATH=. pytest -q
```

`tests/` runs the real `aioaudiobookshelf` client against the bridge on top of a fake bookdoe
(`tests/fake_bookdoe.py`). CI runs it for every version in `tests/ma_pins.json` through
`bookdoe/tests/test_abs_bridge.py`; the scheduled workflow `the CI workflow` runs it against the
client that MA's newest beta pins and files an issue when that fails.
