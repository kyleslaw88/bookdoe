# Metadata and OpenReads v2

## Compatibility and canonical APIs

OpenReads preserves its original Readarr/rreading-glasses-compatible endpoints so existing Readarr clients can remain operational during migration. The new `/api/v2` interface is the canonical metadata contract for bookdoe and future native clients.

## Canonical entities

OpenReads v2 stores provider-independent UUID entities for contributors, works, editions and series. Legacy Open Library / Readarr-compatible identifiers are retained as mappings rather than primary identity.

## Provenance

Metadata is not flattened into a last-writer-wins record. OpenReads records:

- **Observation**: a provider supplied a value for a field at a point in time.
- **Decision**: the currently selected canonical value and why/source.
- **Lock**: a human-selected canonical value that provider refresh must not overwrite.

The Metadata Studio UI exposes competing observations and allows field-level selection/locking.

## Provider strategy

The existing stack uses Open Library as the primary work/edition graph, Google Books for supplementary edition data, and AudiobookDB for series enrichment. Existing throttling, caching, negative caching, matching and backoff remain in place.

Provider failures are isolated. A single provider must not make existing metadata or bookdoe's library unusable.

## Metadata source plugins

Enrichment beyond OpenReads runs through pluggable metadata sources (`bookdoe/app/services/metadata_plugins.py`). A source has a `name` and two methods: `search(query)` returns a list of candidate matches, and `get_details(identifier)` returns enriched metadata for one work (or `None`). Identifiers are `isbn:<ISBN>` or the source's own id (a candidate's `source_id`). Open Library (priority 10) and Google Books (priority 20) are built in.

Extra sources are Python files or packages in the plugin directory (`BOOKDOE_PLUGIN_DIR`, default `<data dir>/plugins`, so `/config/plugins/` in the container). A plugin exposes `METADATA_SOURCES`, a list of source classes or instances; subclassing `MetadataSource` is optional. A plugin that fails to import, defines no sources, or lacks a required method is logged with the reason and skipped; the app still starts. Plugins run with the app's own privileges, so only install code you trust.

Per-source settings live in `<plugin dir>/sources.json`:

```json
{"enrich_on_import": false,
 "sources": {"openlibrary": {"priority": 10, "rate_limit_per_minute": 60},
             "googlebooks": {"enabled": true, "priority": 20, "api_key": "..."}}}
```

`enabled`, `priority` (lower runs first), `api_key` and `rate_limit_per_minute` (0 = unlimited) apply to any source; Google Books falls back to `BOOKDOE_GOOGLE_BOOKS_API_KEY`. Enrichment asks every enabled source in priority order (ISBN first, then title and author search), merges the results field by field (the first source with a value wins; identifiers are unioned), records each merged value as an observation with source `plugin:<name>`, and fills only empty, unlocked work fields. A failing source never stops the others; when every source fails, the result reports `ok: false` with each source's error. It runs manually through `POST /api/v1/library/{work_id}/enrich`, and after each import when `enrich_on_import` is true. `GET /api/v1/admin/metadata-sources` lists the sources, their settings (key presence only) and load errors; `POST /api/v1/admin/metadata-sources/reload` re-scans the directory.

## Audience signals

For the kids shelf, OpenReads also records each provider's audience hints as observations: Google Books `categories` and `maturityRating` (MATURE / NOT_MATURE), language, publisher and page count, and Open Library `subjects`. bookdoe stores them per provider (`work_audience_signals`) and the kids gate reads only that stored data. Provider calls happen in the metadata refresh and the rate-limited `audience-backfill` job, never in the classifier.

## Local LLM

The optional LLM is deliberately subordinate to evidence. The model can compare observations and assist with ambiguity; it cannot originate bibliographic identifiers or silently invent facts. In metadata-selection mode the model is constrained to return an existing observation ID, which is validated before a suggestion is shown. Applying a suggestion remains explicit and auditable.

Evidence preference is approximately:

`exact identifier > verified provider mapping > normalized exact metadata > deterministic fuzzy match > LLM-assisted review > human review`
