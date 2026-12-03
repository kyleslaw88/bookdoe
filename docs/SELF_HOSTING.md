# Self-hosting bookdoe and openreads

bookdoe needs a metadata service for search, authors and series. That service, **openreads**, lives in this
repository (`openreads/`), so one checkout runs the whole stack.

## Run it

```bash
cp .env.example .env
cp bookdoe/.env.example bookdoe/.env       # set BOOKDOE_SECRET_KEY to a long random value
cp openreads/.env.example openreads/.env   # keys are optional, see below
docker compose up -d --build
```

bookdoe is on `http://localhost:8795` (`BOOKDOE_PORT`). openreads is only reachable from bookdoe over the private
`books` compose network (`expose`, no published port). Both services have healthchecks and bookdoe waits for openreads
to be healthy. Paths, ports, image names and the user ids are variables in `.env`; defaults keep everything under `./data`.

Checks: `curl localhost:8795/readyz` and, inside the stack, `docker compose exec bookdoe python -c "import urllib.request as u; print(u.urlopen('http://openreads:8790/api/v2/health').read())"`.

## Keys and what works without them

| Without any key | Open Library only: search, authors, works. No series data. |
| --- | --- |
| `HARDCOVER_API_KEY` | series and positions (free Hardcover account, API section) |
| `GOOGLE_BOOKS_API_KEY` | richer covers and descriptions (Google Cloud console, enable the Books API) |
| `AUDIOBOOKDB_API_KEY` | higher daily cap for audiobook series enrichment |
| `OPENREADS_LLM_ENABLED` / `BOOKDOE_LLM_ENABLED` | off by default; optional OpenAI-compatible endpoint |

Provider terms, rate limits and attribution: [openreads/README.md](../openreads/README.md#providers-terms-and-keys).

## Data and backups

- `BOOKDOE_CONFIG_DIR` (default `./data/bookdoe`): database, covers, setup, nightly backups in `backups/`.
- `OPENREADS_DATA_DIR` (default `./data/openreads`): the metadata cache (SQLite). It can be rebuilt, but a backup saves re-fetching.
- Libraries are mounted read-only unless they are the managed-import destinations.

Stop the stack and copy both directories to back up.

## Upgrading

```bash
git pull && docker compose pull && docker compose up -d --build
```

Read [UPGRADING.md](UPGRADING.md) and the changelog first; migrations run on start.

## Smoke test

`.github/workflows/smoke.yml` brings both services up with `docker compose` from a clean checkout of the public
snapshot, mocks the metadata provider, and checks `/readyz`, `/api/v2/health` and one search.
Run it locally with `scripts/smoke-compose.sh`.
