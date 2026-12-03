# Third-party notices

bookdoe and openreads are released under the licence in [LICENSE](LICENSE) (openreads: [openreads/LICENSE](openreads/LICENSE)).
They use the following third-party components. Each keeps its own licence; none is modified.

## Server dependencies (pinned in `bookdoe/requirements.txt`, `openreads/requirements.txt`)

| Component | Licence |
| --- | --- |
| FastAPI, Starlette, Uvicorn | MIT / BSD-3-Clause |
| httpx, anyio, idna, certifi | BSD-3-Clause / MIT / MPL-2.0 (certifi) |
| pydantic, PyJWT, defusedxml | MIT / PSF |
| cryptography | Apache-2.0 OR BSD-3-Clause |
| argon2-cffi | MIT |
| mutagen | GPL-2.0-or-later (used as a library for audio tags) |
| mobi (KindleUnpack), loguru, standard-imghdr | GPL-3.0-only (mobi, run only as a separate subprocess, never imported), MIT, PSF |

Test-only tools (pytest and plugins, Playwright) are not distributed with the images.

## Browser components

| Component | Licence | How it is used |
| --- | --- | --- |
| epub.js | BSD-2-Clause | EPUB rendering, loaded from a pinned, integrity-checked CDN URL |
| JSZip | MIT | EPUB unzip, same loading |

## Fonts and icons

The web UI uses the system font stack; no font files are bundled. The UI icons are inline SVG drawn for this
project and ship under the project licence. The PWA and app icons are generated from the brand mark.

## Brand assets

The name "bookdoe", the wordmark and the mark in `bookdoe/app/static/brand/` are covered by the project licence for
use in unmodified copies of this software and in references to it. Do not use them to imply that a fork or a
service is the official project; rename forks and replace the brand files.

## Metadata providers

Data from Open Library, Hardcover, Google Books and AudiobookDB is fetched at runtime under each provider's own
terms (see [openreads/README.md](openreads/README.md#providers-terms-and-keys)). No provider data is bundled in this repository.
