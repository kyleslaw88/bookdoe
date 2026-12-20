# Audiobookshelf-compatible API: libraries and items

bookdoe can answer the Audiobookshelf (ABS) server routes that third-party players use to browse a
library (see [COMPAT_PLAYERS.md](COMPAT_PLAYERS.md) for which players use which routes). Code:
`bookdoe/app/abs_compat_api.py`. Tests: `bookdoe/tests/test_abs_compat_items.py`.

**Off by default.** The routes are only mounted when `BOOKDOE_COMPAT_ABS=1` is set. When it is off,
the paths do not exist at all.

Authentication is the normal bookdoe identity: a session or an API key (`Authorization: Bearer
alx_...`). The ABS login (`/login`) and compat tokens are issue #211; audio streaming
(`/api/items/:id/file/:ino`) is issue #213. Every route is read-only and applies the same visibility
as the Player API: a kids account sees only its own shelf, and an item it may not see answers 404.

## Routes

| Method | Path | Answer |
| --- | --- | --- |
| GET | `/api/libraries` | `{"libraries": [library]}` |
| GET | `/api/libraries/:id` | the library object |
| GET | `/api/libraries/:id/items` | `{results, total, limit, page, sortBy, sortDesc, filterBy, minified, ...}` |
| GET | `/api/items/:id` | one item; `expanded=1` adds `media.tracks`, `media.duration`, `media.size` and the joined name fields (`authorName`, `narratorName`, `seriesName`) |
| GET | `/api/items/:id/cover` | bookdoe's cached cover image; `width`/`height` ask for a scaled copy |

### Paging, sorting and filtering (`/api/libraries/:id/items`)

* `limit` (0 = everything) and a 0-based `page`, as ABS does. `total` is the count after the filter.
* `sort` takes the ABS keys `media.metadata.title` (bookdoe's sort title), `media.metadata.authorName`,
  `media.metadata.authorNameLF`, `media.metadata.narratorName`, `media.metadata.seriesName`,
  `media.metadata.publishedYear`, `media.duration`, `size`, `addedAt`, `updatedAt` (`birthtimeMs` and
  `mtimeMs` are read as `addedAt` and `updatedAt`). Unknown or missing keys sort by title. `desc=1`
  reverses. Items with no value sort last, and ties are broken by id, so pages never overlap.
* `filter=<group>.<base64 value>`, the ABS form. Groups: `authors` (contributor id), `series`
  (series id, or `no-series`), `narrators`, `genres`, `tags`, `languages` (the plain value). Any other
  group, or a value that is not base64, is a 400.
* `minified=1` returns the short ABS list shape (`numFiles`, `media.numTracks`, no file lists).
* `collapseseries` and `include` are accepted and ignored.

## Mapping rules

| ABS | bookdoe |
| --- | --- |
| Library | One library, "Audiobooks" (`mediaType: book`), with the fixed id `ab81e008-8c50-59ac-b7a6-246a41c0b536`. |
| Library item | **One audiobook MediaAsset becomes one item.** The item id is the asset id. |
| Multipart audiobook | **One item with ordered tracks.** An asset with several audio files is one item. Its tracks are the files in playing order: part number, then the track tag, then the natural file name (the same order as bookdoe's own player). Each track has its `startOffset` in the whole book. |
| Ebook-only work | **Not listed in an audiobook library.** Only `kind='audiobook'` assets become items, so a work with only an ebook never appears, and a work with both is listed once, by its audiobook. Ebook files are not attached (`ebookFile: null`). |
| Which assets | Owned (`status='owned'`) audiobook assets with at least one present (not missing) playable audio file (`.m4b .m4a .mp3 .flac .ogg .opus .aac .wav`). Wanted or discovered slots are never items. |
| Two audiobook assets of one work | Two items (for example an m4b and an mp3 set), one per asset. |
| Converted copies (derived assets) | Hidden. When the work is set to offer converted copies to older clients, the copy is listed in place of its source. This is the same rule the Player API uses for a client that names no formats. |
| `media.metadata.title`, `subtitle`, `description` | the Work |
| `authors` | the Work's author contributors, in credit order (`{id, name}`) |
| `narrators` | the asset's narrator list; when it is empty, the Work's narrator contributors |
| `series` | the Work's series memberships, `{id, name, sequence}`; `sequence` is the stored position |
| `genres` | the Work's provider categories; when there are none, the `genre` tag of the first audio file |
| `tags` | the Work's manual bookdoe tags (system tags such as `kids` are not sent) |
| `publishedYear`, `publishedDate` | the year of the asset's Edition release date, else of the Work's first publication date |
| `publisher`, `language` | the asset's Edition (language falls back to the Work's primary language) |
| `abridged` | the asset |
| `audioFiles`, `tracks` | the asset's files. `contentUrl` is `/api/items/:id/file/:ino`, where `ino` is the media file id (served by the streaming routes, #213). |
| `duration` | the sum of the file durations; when none are known, the asset's or the Edition's duration |
| `chapters` | A single file: its embedded chapter markers (read with ffprobe). A multi-file book, or a file with no markers: one chapter per track, as ABS builds them. |
| `coverPath` and the cover route | bookdoe's cached cover of the Work, or `null` and 404 when there is none |
| `addedAt`, `updatedAt` | the asset's added time; the later of the asset's and the Work's update times (milliseconds) |

### IDs are stable across restarts

Nothing in an id depends on process state, row order or a counter. The library id is a constant
(a UUID derived from a fixed name), and an item id is the asset's stored id, so restarts, rescans and
work merges keep every id a client has saved. Track `ino`s are the stored media file ids.

### What is never sent

Filesystem paths. ABS clients get a display file name (`<title>.m4b`, or `<title> - Part N.mp3`) and a
path made from the item and file ids.
