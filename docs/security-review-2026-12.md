# Security review, 2026-12 (bookdoe server and API)

Issue #933. Read-only review of the working tree at `main` (fb1c85c) and of the full git history.
No production config or running service was touched. Findings are filed as separate issues (see "Findings"); none is fixed here.

## Scope

| Surface | Where | Reviewed |
| --- | --- | --- |
| Server and API | `bookdoe/app/` (FastAPI; `main.py`, `auth.py`, `player_api.py`, `discover_api.py`, `podcast*_api.py`, `services/`) | yes |
| Container and deploy | `bookdoe/Dockerfile`, `docker-compose.yml`, `deploy/demo/` | yes |
| Audiobookshelf bridge | `bridge/audiobookshelf/bridge_abs/` | yes (LAN-only by design) |
| Clients | `bookdoe/app/static/*.js`, `ios/` and `android/` token storage | token storage only |
| Git history | 1575 commits, all refs | secret patterns and added file names |
| Not reviewed | OpenReads (`openreads/`), NPM/Cloudflare/Authentik configuration, the demo seed database | not in the repository |

Public hostnames named in the issue:

- The main public instance runs `BOOKDOE_AUTH_MODE=oidc`. There is no forward auth in front, so the checks below are the only ones.
- The public demo is `deploy/demo/` (local auth, internal-only app network, nginx edge). See #938.
- A retired hostname for the old product name still has a public record and returns 502 (origin port `8795`, the compose default).
  The app answers nothing there and the code no longer uses the name. Nothing should answer there; the proxy host and
  the public DNS record can be deleted. That is a proxy/DNS change, so it is left to the overseer (it is not a code finding).

## Routes

Enumerated from the FastAPI app and its four routers (about 270 route entries). Guard column is the dependency the route declares.

| Group | Routes | Guard |
| --- | --- | --- |
| Probes: `/health`, `/readyz`, `/api/v1/version` | 3 | public by design (version, no secrets) |
| Sign-in: `/api/v1/auth/login`, `/auth/login`, `/auth/callback`, `/api/player/v1/auth/login`, `/api/player/v1/device/code`, `/api/player/v1/device/token` | 6 | public; throttled (login) or budgeted (pairing) |
| `GET /api/v1/auth/me`, `GET /api/player/v1/capabilities` | 2 | public; returns mode and capability flags only |
| First-run: `/api/v1/auth/setup`, `/api/v1/setup/{status,check,complete}` | 4 | open only in local mode with zero users (`main.py:660`, `_require_setup_open`); `status` is admin-only afterwards |
| SPA shell, `/assets`, `/manifest.webmanifest`, `/sw.js`, `/setup`, `/manage`, `/{path}` | 7 | static HTML/JS; no data |
| Player and library reads/writes (`/api/v1/library*`, `/files`, `/authors`, `/series`, `/tags`, `/api/player/v1/*`) | about 90 | `require_user` (+ `require_csrf` on writes); object checks via `tagging.is_visible_to` and `user_id=?` in every per-user query |
| Approvals, kid chats | 16 | `require_approver` / `chat_approver`: session only, admin or an adult assigned to that kid |
| Management and admin (`/api/v1/...` everything else) | about 130 | `require_full_access` / `require_admin` (+ `require_csrf`): administrators only, never a device |
| API keys, sign-out-everywhere | 4 | `require_session_user` / `require_user` (+ CSRF); a key cannot mint or list keys |
| OPDS: `/opds/v1/catalog.xml`, `/opds/v2/catalog.json`, `/opds/files/{id}` | 3 | `_opds_user` (#934) |

`bookdoe/tests/test_security_review_2026_12.py` walks every `/api` and `/opds` route and asserts that all except the 11 public ones answer 401/403
to an anonymous caller, with and without forged identity headers. It found no open route.

## Checks

### 1. Auth bypass if the origin is reached without Authentik

- Identity headers: the only identity header the code reads is `settings.proxy_user_header` (`auth.py:399`), and only in `proxy` mode and only when the
  TCP peer is in `BOOKDOE_TRUSTED_PROXIES` (`auth.py:59`). In `local`/`oidc` mode no forwarded or `X-authentik-*` header is read for identity.
  `Remote-User`, `X-Real-IP`, `CF-Connecting-IP` and `X-Forwarded-Host` are not read anywhere in `bookdoe/app/`.
  `X-Forwarded-Proto` is read once, to add HSTS (`main.py:174`), which is harmless. Tests: `test_forged_proxy_identity_headers_are_ignored_outside_proxy_mode`,
  `test_proxy_mode_refuses_forged_identity_when_the_peer_is_not_a_listed_proxy`.
- Peer address: **the image starts uvicorn with `--proxy-headers --forwarded-allow-ips=*` (`Dockerfile:40`, `deploy/demo/docker-compose.yml:11`).** Uvicorn then
  replaces `request.client.host` with the first `X-Forwarded-For` entry from any peer. Every IP-based control (`client_ip`, `is_trusted_proxy`, the login and pairing
  throttles) can therefore be steered by a client that reaches the origin directly. `docs/SECURITY.md` already notes the caveat. Throttle bypass and the `proxy`-mode impersonation are issue #935.
- Login: local login stays enabled in `oidc` mode (`main.py:704`). Throttled per IP and per username (`auth.py:96`), argon2, equal work for unknown users (`auth.py:252`).
- Logout: `POST /api/v1/auth/logout` clears the cookie and forgets the trusted browser; `logout-all` bumps `session_version`, which invalidates every session cookie.
- OIDC callback (`auth.py:1165`): state is in a signed, 10-minute cookie and compared in constant time; PKCE S256 and a nonce are sent and the nonce is checked;
  the ID token is verified with the provider JWKS, the signing algorithm taken from the JWK, `aud` = client id, `iss` = the discovery issuer after it is
  checked against the configured one, and `exp iat iss sub` are required. The post-login target comes from the signed cookie and goes through `safe_next_path`.
  Tests: `test_oidc_callback_needs_the_signed_state_cookie`, `test_oidc_login_redirect_carries_state_nonce_and_pkce_s256`, `test_sign_in_redirect_target_never_leaves_the_origin`.
  Weaknesses: #936 (account takeover by username) and #939 (state cookie not host-bound).
- "Internal only" routes: none found. `/health` and `/readyz` are public and carry no secrets.

### 2. Missing authorization and IDOR

- All routes were listed (above) and swept by test. Management routes use `require_full_access`, which also refuses device credentials.
- Per-object checks: bookmarks and devices filter on `user_id` (`player_api.py:165,175`, `auth.py:850`); work, cover, file and OPDS reads call `tagging.is_visible_to` (kids scope);
  kid chats re-check the viewer against the kid (`discover_chat._kid_for_viewer`); API-key list/revoke are scoped to the owner unless admin (`main.py:782`).
  Adults are Player users and cannot reach Management.
- Gap: OPDS does not use `require_user` (#934).

### 3. SSRF, injection, unsafe upload

- SQL: every f-string query was read. Interpolated parts are column lists built from fixed allowlists (`player_api.py:156`, `main.py:860`), `ORDER BY` from a dict keyed by a
  `Literal` (`player_api.py:875`) or placeholder lists; values are bound. No injection found.
- Commands: all `subprocess` calls pass argument lists (no `shell=True`), with file paths from the database or library, not from request fields.
- Paths: file serving resolves the stored path against the known roots and serves the resolved path (`devices.resolve_library_file`); an escaping symlink is refused (existing tests in `test_security_hardening.py`).
- Outbound fetches: `covers._fetch` follows redirects, accepts any host, and is reachable by an administrator (`PUT /library/{id}/cover`) and by a `cover_url` in provider metadata (#937).
  OPDS/OIDC/OpenReads/LLM clients use fixed configured base URLs. Podcast feeds are read from a local directory (`BOOKDOE_PODCASTS_DIR`), not fetched. Indexer and download-client URLs are administrator settings.
- Uploads: the only upload is the raw cover body (`main.py:1344`, administrators). The type is sniffed from magic bytes (`covers.sniff`, no SVG/HTML), the name is the work id, the file lives in the cover
  directory and is served with the sniffed type. The body is read whole before it is size-checked (administrator only, #937).

### 4. Secrets in the repository and its history

- Working tree: only `.env.example` files, with placeholders. `tests/test_repo_hygiene.py` scans tracked files in CI for private keys, bookdoe keys, secret assignments and private IPs.
- History (1575 commits, all refs): searched every patch for private-key blocks, `AKIA`, `ghp_`/`gho_`, `sk-`, `xox[bp]-`, `alex_`/`alxd_` keys, `BOOKDOE_SECRET_KEY`/`OIDC_CLIENT_SECRET`/`BOOTSTRAP_PASSWORD`
  with a long value and quoted `client_secret`; and every added file name for `.env`, `.pem`, `.key`, `.db`, keystores. Only test fixtures and placeholders matched. No finding.
- Note: a JUnit result file was committed once under a pre-rename directory and removed (`784bd33`); it holds test names only.

### 5. Session and token handling

- Session cookie: `__Host-bookdoe_session` over https, `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`, no Domain (`auth.py:326`); 24 h, or the "remember" lifetime with an absolute cap. Test: `test_session_cookie_flags_and_csrf_over_https`.
- CSRF: every state-changing route depends on `require_csrf`; the token is derived from the session id and the server secret and compared in constant time. Cookie-based trusted browsers also need it. Bearer devices and API keys are exempt (not ambient credentials).
- Signing: sessions are HMAC-SHA256 over the payload with a key derived from `BOOKDOE_SECRET_KEY`; an empty key refuses to start outside `none` mode (`crypto.py:20`). Revocation: `session_version` is checked on every request.
- Browser storage: only UI preferences and unsent reading positions are in `localStorage`; no token. iOS stores credentials in the Keychain (`CredentialStore.swift`).
- Device tokens: 32 random bytes, only the SHA-256 is stored, bearer tokens are limited to `/api/player/` and the file/cover routes, and revocation is immediate. Pairing: `device_code` is single use, the approver must be a signed-in session. Paired tokens have no
  expiry unless one is set (by design; they can be listed and revoked). Test: `test_device_token_and_read_only_api_key_never_reach_administration`.
- API keys: hashed, scoped read/write/admin, expiring, cannot manage keys.

### Also checked

- Audiobookshelf bridge (`bridge/audiobookshelf`): documented LAN-only; credentials are static (derived login token, no expiry, no revocation), accepted in `?token=` query strings (scrubbed from its logs), the login throttle keys on `request.remote`,
  and Socket.IO allows any origin (`app.py:59`). Fine on a LAN; it must never be published. Not exposed in the public inventory. No finding raised.
- Demo (`deploy/demo/`): the app is on an `internal: true` network (no internet, no LAN), reads the seed read-only and wipes `/config` daily; credentials come from `demo.env` outside the repo. The edge blocks `/manage` and `/setup` only (#938).
- Host header: OPDS links use `request.base_url` (the Host header). Only the requester sees the result. Informational.

## Findings

Severity is for the production deployment (`BOOKDOE_AUTH_MODE=oidc` behind a reverse proxy and CDN). Each has its own issue, labelled `area/security` and `bug`. The `approved`/`ready` labels are left to the overseer (`ready` does not exist in this repo).

| # | Severity | Finding |
| --- | --- | --- |
| #934 | high | OPDS routes skip the pending-account and device-route checks: any identity Authentik lets sign in (pending, no role) can list and download the whole library via `/opds/*`. Confirmed with a real session. |
| #935 | medium | `--forwarded-allow-ips=*` lets any direct client choose its own source address through `X-Forwarded-For`: login/pairing IP throttles are bypassable, and in `proxy` mode the trusted-proxy check is void (any request can impersonate any user, admin included). |
| #936 | low | OIDC sign-in links to an existing never-linked account by `preferred_username`: an IdP user who can choose that name (self-enrolment) takes over a local account such as the administrator. |
| #937 | low | Cover fetch follows redirects to any host (SSRF, administrator or provider-supplied `cover_url`; only image bytes come back) and the upload body is read unbounded before the size check. |
| #938 | low | Demo edge blocks `/manage` and `/setup` but not the administrator API under `/api/v1`; if the demo's seed has an administrator whose password is public or weak, the admin API is reachable. Needs the seed checked on the host. |
| #939 | low | The OIDC state cookie `bookdoe_oidc` is not `__Host-` prefixed, unlike the session cookies, so a sibling subdomain can plant it (login CSRF). |

## Tests added

`bookdoe/tests/test_security_review_2026_12.py` (runs in the normal suite): anonymous and forged-header sweep of every non-public route, forged identity headers ignored outside proxy mode and from an unlisted peer,
setup closed once an account exists and in OIDC mode, callback state/nonce/PKCE, redirect target, cookie flags and CSRF, tampered cookie, device token and read-only key limits.
The tests that must fail before each fix are described in the finding's issue; they are not in this pull request because they would fail on `main`.
