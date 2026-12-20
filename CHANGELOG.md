# Changelog

## Unreleased

- Metadata source plugins: a registry loads built-in Open Library and Google Books sources plus
  plugins from `BOOKDOE_PLUGIN_DIR` (default `/config/plugins`), each implementing `search(query)` and
  `get_details(identifier)`. Per-source `enabled`, `priority`, `api_key` and `rate_limit_per_minute`
  in `sources.json`. `POST /api/v1/library/{work_id}/enrich` (and optionally every import) tries the
  sources in priority order and merges the results; broken plugins are logged and skipped (#444).
- OPDS 1.2 catalog at `/opds`: a navigation root listing the libraries (all books, ebooks,
  audiobooks) and categories, browse feeds by author, series, tag and recent additions
  (`/opds/navigation/...`), publication feeds with descriptions and cover links
  (`/opds/publications`, `/opds/covers/<work>`), and OpenSearch over title, author and description
  (`/opds/search`, `/opds/search.xml`). Same authentication as the existing catalogs (#409).
- Audiobookshelf bridge: other ABS players can stream and download. `/api/items/<id>/file/<ino>` (and
  `.../download`) and `/public/session/<id>/track/<index>` with Range, content types in the tracks, and chapters
  for multipart books (one per track); bookdoe's audio manifest falls back to the chapters stored at scan time (#213).
- Admin backup and restore API: `POST /api/v1/admin/backup` downloads an online snapshot,
  `POST /api/v1/admin/restore` (with a token from `/api/v1/admin/restore/token`) integrity-checks an
  uploaded database and replaces the live one, `GET /api/v1/admin/backups` lists the newest
  `BOOKDOE_BACKUP_HISTORY` (default 5) backups (#300).
- Security: the image no longer starts uvicorn with `--forwarded-allow-ips=*`. The entrypoint trusts
  `X-Forwarded-For` only from `BOOKDOE_TRUSTED_PROXIES` (loopback when unset). Installs behind a
  reverse proxy must list the proxy in `BOOKDOE_TRUSTED_PROXIES`; the demo compose needs
  `DEMO_INTERNAL_SUBNET` (#935).
- Audiobookshelf-compatible libraries and library items (`/api/libraries`, `/api/items/:id`, cover),
  off unless `BOOKDOE_COMPAT_ABS=1`. Mapping rules: [docs/COMPAT_ABS.md](docs/COMPAT_ABS.md) (#212).

## 1.0.0 - 2026-11-18

First public release. Release notes: [docs/RELEASE_NOTES_1.0.0.md](docs/RELEASE_NOTES_1.0.0.md).

- Server and web UI under the name bookdoe: ebook and audiobook acquisition, in-place
  library adoption, managed imports, metadata, monitoring and a one-time Readarr migration.
- Native iOS and Android apps.
- Docker image published to `ghcr.io/<owner>/bookdoe` on version tags.
- Environment variables are `BOOKDOE_*`; the earlier prototype names keep working with a
  deprecation warning (see [docs/UPGRADING.md](docs/UPGRADING.md)).

Per-change history before 1.0.0 lives in `docs/changes/`.
