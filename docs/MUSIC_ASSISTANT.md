# Music Assistant: the bookdoe Audiobookshelf bridge

Play bookdoe audiobooks and podcasts on [Music Assistant](https://music-assistant.io) (MA) speakers, and so
from Home Assistant dashboards and Assist, through MA's own **stock Audiobookshelf provider**. A small
service, the **bookdoe Audiobookshelf bridge**, answers MA as if it were an Audiobookshelf server and gets
everything from bookdoe's player API with a device token. **Nothing is installed in Music Assistant**, so MA
add-on updates, restarts and rebuilds cannot remove it.

Code, variables and tests: [`bridge/audiobookshelf/`](../bridge/audiobookshelf/README.md). Decision record and
validation: issue #736 (validation note on branch `validation/issue-736`, `docs/validation/abs-translator/`).

> **LAN only.** The bridge speaks plain HTTP and trusts whoever holds a bridge credential. Bind it to the LAN
> address of the NAS and never forward its port or put it behind a public reverse proxy.

## How it fits

```
speaker <- Music Assistant (stock Audiobookshelf provider) -- ABS API --> bridge -- player API + device token --> bookdoe
```

- One bridge serves several people (`alice`, `bob`, `carol`). Each **bridge user** has a bridge credential (what
  you type into MA) and exactly one bookdoe **device token**; MA never sees the device token.
- Tested with the real `aioaudiobookshelf` client at the version of **MA 2.10.13** (0.1.25) and of MA's newest
  beta (0.2.2 when this was written); a weekly job re-checks the newest beta and files an issue if it breaks.

## Set up

1. **bookdoe device token per person.** In bookdoe, signed in as that person, pair a device named "Music
   Assistant" and keep its `alxd_...` token (Player API, "Device onboarding"). Use a normal (non-admin) account
   for the household members. A kid's token lists only the kid's approved shelf. Revoking the device in
   Settings cuts the bridge off for that person.
2. **Deploy the bridge** from the image built on the workbench (`bookdoe-abs-bridge`), see
   [`bridge/audiobookshelf/docker-compose.yml`](../bridge/audiobookshelf/docker-compose.yml) and
   [Operations](OPERATIONS.md#audiobookshelf-bridge). Put each token and each bridge password in its own file
   under `secrets/`, and list the users in `bridge.env` on the host (copy `bridge.env.example`:
   `BRIDGE_USERS`, `BRIDGE_USER_ALICE_BOOKDOE_TOKEN_FILE`, `BRIDGE_USER_ALICE_PASSWORD_FILE`). The compose file
   itself names nobody, so adding a person needs no change to the repo. The data volume `/data` keeps
   the signing key, so logins survive restarts and re-creates.
3. **In Music Assistant:** Settings > Providers > Add > **Audiobookshelf**.
   - URL: `http://<nas-address>:13378`
   - Username: the bridge user (`alice`) and the bridge password, **or** leave both empty and enter the bridge
     API key as "API token". A wrong password or key is rejected on the form.
4. Wait for the first sync (a large library takes a couple of minutes; the first sync also measures missing
   durations, see below). Books, authors, narrators, series and podcasts then appear as MA audiobooks and podcasts.

### Adding users

Add the name to `BRIDGE_USERS` (comma list), give it `BRIDGE_USER_<NAME>_BOOKDOE_TOKEN(_FILE)` and
`BRIDGE_USER_<NAME>_PASSWORD(_FILE)`, restart the bridge, then add **one MA Audiobookshelf provider instance per
person** with that person's bridge user. Existing users keep their tokens and sessions across the restart.

### Recommended household setup (several people)

Validated against a throwaway MA 2.10.13 with three fake accounts (issue #760). **Do not configure more than one
user anywhere until the owner has decided on the setup.**

1. One provider instance per person, each with that person's bridge user.
2. Set `BRIDGE_USER_<NAME>_SEPARATE_ITEMS=1` for each. Without it MA merges a book that is on several shelves into
   one entry that points at every account, and a play from an account with no provider filter (an admin, Home
   Assistant) writes the position to **all** of them and resumes from whichever answers first. Both per-user ids
   and per-user titles ("Owen: ...") are needed; either alone still merged.
3. One MA user per person with a `provider_filter` of their own instance (children also get a `player_filter` to
   their speakers).
4. Home Assistant dashboard buttons and scripts pass `username:` to `music_assistant.play_media`, `search` and
   `get_library`.

Limits: kid safety is "out of sight" in MA, not enforced there (in 2.10.13 an author search ignores the provider
filter, and a queue started by someone else resumes under their account). The real barrier is each child's own
bookdoe shelf: the bridge answers 404 for any item outside the logged-in user's shelf, and writes progress only to
the account of the login that asked. Plain voice ("play X on the kitchen speaker") runs as the Home Assistant
account and may pick someone else's copy. The household library looks multiplied to an admin or the HA account.
A single shared "household" bridge user is the simple fallback if per-person bookmarks on speakers are not needed.

## What works

- **Library:** audiobooks (one library item per book, a multi-file book plays as one book across its parts),
  podcasts with their episodes, authors, narrators, series, covers.
- **Resume and seek:** a book or episode starts at the position bookdoe has for that person, whatever device
  saved it, and seeks across parts.
- **Progress** goes back to bookdoe for that person (every ~30 s, on seek and on stop) and shows in bookdoe's
  Continue listening.
- **Durations.** Most imported MP3 books have no duration in bookdoe, and MA refuses to seek and ignores the resume
  position without one. The bridge uses bookdoe's value when present; otherwise it measures the file once with
  `ffprobe` and caches it on disk (`/data/durations.json`). Until a file is measured the book plays from the start;
  after the next MA sync it resumes and seeks.

## Limits

- **"Finished" is saved as 100 %.** bookdoe has no device route that marks a book finished, so a book played to the
  end (or marked finished in MA) is saved at 100 % and counted finished by the bridge, but bookdoe's own
  "finished" shelf state is not set from the speaker. Tracked in a separate bookdoe issue. Marking a book unplayed
  in MA forgets its position. Podcast episodes are marked played normally.
- **Voice (Home Assistant Assist).** "Play *Dune*" works through MA like any MA audiobook. Podcast episodes are
  not found by voice search; an episode's MA id has the form `<provider>://podcast_episode/pod_<show> <episode>`
  (contains a space) and must be passed as is to `music_assistant.play_media`. Authors and narrators become MA
  artists, so "play <author name>" can clash with a music artist of the same name.
- **No live updates.** The bridge answers MA's socket handshake but pushes no events: new books show up on MA's
  next sync, not instantly. Bookmarks are not mapped.
- **Chapters** are passed through as bookdoe has them; for multi-file books chapter times are assumed to be
  relative to the whole book (not verified on real data).
- **Cover URLs carry the bridge token (MA 2.10.x).** MA 2.10.x builds cover URLs as `.../cover?token=<token>`
  and stores them in its library, so **every MA app user can read that token**; in password mode MA's own
  `_part_stream` route also redirects to a URL with it. It is the **bridge** token (login or API key of that bridge
  user), never the bookdoe device token: it lets someone on your LAN list and stream what that person's bookdoe
  account sees and overwrite their positions, and nothing else (a device token is confined to the player API).
  MA 2.11 removes both. Keep the bridge on the LAN, give each person their own bridge user, and rotate the bridge
  credential (change the password, or delete `/data/signing.key` and restart) if it leaks.
- **Failures are contained.** A book bookdoe cannot serve is skipped and logged on the bridge; it never fails the
  whole MA sync. If bookdoe is down, MA gets a clear error and retries.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| MA setup says login failed | the bridge user / password (or API key); `docker logs bookdoe-abs-bridge` shows `failed login` (never the password) |
| Everything errors with 502 | bookdoe unreachable, or that person's device token revoked: the bridge log says which user |
| Playback fails after a bridge re-create | the data volume was not kept, so the signing key changed: reload the MA provider (re-enter the credential) |
| A book plays from the start, no seeking | durations not measured yet: wait for the next MA sync; `ffprobe` failures are in the bridge log |

## Not the supported route: the custom MA provider

`bookdoe/integrations/music_assistant/bookdoe/` is a custom MA provider copied into the MA container (volume
mount or `docker cp`). **It is no longer the supported way**: MA does not support custom providers, MA add-on
updates and restarts delete the copy, and each MA upgrade can break it. It stays in the repository with its
contract tests (MA 2.10.13 up to, not including, 2.11.0) for anyone who already runs it; new setups use the
bridge. Its old installation steps were removed from this page; see git history before issue #760 if you need them.
