# WatchBridge

WatchBridge is a single Docker service that reads the **Keep Watching** row on Paramount+ Home, infers finished episodes/movies forward-only, and writes them to PublicMetaDB (PMDB). It is a pilot for Paramount+ only; future services can return the same small snapshot shape and reuse the differ, resolver, queue, and PMDB writer.

It does **not** play, remove, clear, or change anything on Paramount+. It does **not** store your Paramount+ password. The browser profile volume holds the session cookies.

## What is in the box

- **Poller** — Playwright Chromium with a persistent profile in `watchbridge_profile`. It loads Home once per poll, checks that the visible profile label is `SRIKANTH`, and extracts Keep Watching cards. It aborts on a login wall, CAPTCHA, wrong profile, missing row, or implausible card-count collapse.
- **Differ** — SQLite state in `watchbridge_data`. It compares the accepted snapshot with the previous one and emits auto-write candidates plus review-queue items.
- **PMDB writer** — TMDB matching with a remembered binding for ambiguous titles, PMDB history dedupe, a persistent retry queue, and `POST /api/external/watched?dedupe=true` with `Authorization: Bearer <PMDB_API_KEY>`.
- **Audit** — every snapshot is kept as a small JSON file under `/data/snapshots`.
- **Sign-in view** — optional noVNC on Xvfb, published on host loopback only by default. Scheduled polls stay paused while remote view is on.

Only one container and no extra services are used.

## Host layout and conventions

This repository is the stack folder (`compose.yaml` matches Dockhand's naming). On the host it fits under the existing Production Dockhand stack area:

```text
/media/SSD_MOVIES/Config/dockhand_data/stacks/Production/watchbridge/
  compose.yaml
  .env                         # host-only secrets, chmod 600
  ...
```

The compose file follows the host pattern: `container_name: watchbridge`, `restart: unless-stopped`, a healthcheck, `mem_limit`/`memswap_limit`, and a loopback-published port. It does **not** add a Caddy route. The noVNC port is published as `127.0.0.1:6080` by default.

Named volumes, as requested:

| Volume | Container path | Contents |
| --- | --- | --- |
| `watchbridge_data` | `/data` | `watchbridge.db`, `snapshots/`, `backups/`, control socket |
| `watchbridge_profile` | `/profile` | Chromium profile; Paramount+ session cookies only here |

## Requirements

- Docker Engine with Compose v2 on the Ubuntu host.
- A PublicMetaDB API key: PublicMetaDB → **Settings → API → Create**.
- A TMDB API key (v3) **or** a TMDB v4 read access token. TMDB matching is needed for live writes and for cross-season episode counts. Without it, events are held as `needs-match`; the first baseline does not need it.
- No Paramount+ password in `.env`, compose, code, logs, or chat.

The PMDB writer contract was checked against `https://publicmetadb.com/api-docs`:

- Read history: `GET /api/external/watched?page=N&perPage=500` → `{items, total, page, perPage, totalPages}`.
- Mark watched: `POST /api/external/watched?dedupe=true` with JSON `tmdb_id`, `media_type` (`movie`/`tv`), `season` + `episode` for TV, and `watched_at` (ISO 8601). Success is 2xx with `{success: true, item: ...}`.
- Auth: `Authorization: Bearer pm-...`.
- 429 and 5xx are retryable; failures stay in the local queue for the next poll.

## First-time setup

1. Put these files in the stack folder on the host (for example by cloning/copying the repo there).
2. Create `.env`:

   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

   Fill in `PMDB_API_KEY` and either `TMDB_API_KEY` or `TMDB_BEARER_TOKEN`. Keep `WATCHBRIDGE_DRY_RUN=true` for now. Keep `WATCHBRIDGE_REMOTE_VIEW=0` until you are ready to sign in.

   Secrets can instead be read from files with `PMDB_API_KEY_FILE`, `TMDB_API_KEY_FILE`, or `TMDB_BEARER_TOKEN_FILE`. If you use a `*_FILE` variable, mount that file read-only into the container and set the variable to the path inside the container.

3. Build and start:

   ```bash
   docker compose up -d --build
   docker compose ps
   docker compose exec watchbridge watchbridge status
   ```

   The stack is healthy when the daemon control socket answers. `status` shows whether the baseline exists, the last poll, and queue counts.

4. Sign in **before** the first poll. The next section is the sign-in flow.

## Sign in the first time (and re-login later)

The remote view is a temporary sign-in helper. Keep it on loopback or your Tailscale tailnet only. Never add it to Caddy or publish it to the internet.

1. In `.env`, set:

   ```dotenv
   WATCHBRIDGE_REMOTE_VIEW=1
   ```

2. Recreate the container so supervisord starts Xvfb, x11vnc, noVNC, and a headed Chromium on the profile volume:

   ```bash
   docker compose up -d --force-recreate
   ```

3. Open noVNC from a trusted machine, using one of these:

   - **SSH tunnel (default, safest):**

     ```bash
     ssh -L 6080:127.0.0.1:6080 <user>@<docker-host>
     ```

     Then open `http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale`.

   - **Tailscale Serve** on the host (tailnet-only), proxying to the loopback port. Do not use a public reverse proxy.

   - **Temporary LAN access:** set `WATCHBRIDGE_NOVNC_BIND` to the host's LAN or Tailscale address and recreate. Revert to `127.0.0.1` after sign-in. Anyone who can reach that address can control the browser while the view is on.

4. In the noVNC browser window, sign in to Paramount+ yourself. Select the **SRIKANTH** profile and confirm the Home page shows **Keep Watching**. WatchBridge never submits your password and never tries to solve a CAPTCHA.

5. While remote view is still on, run the first dry-run poll:

   ```bash
   docker compose exec watchbridge watchbridge poll
   ```

   Scheduled polls are paused while remote view is on, so this manual poll is the one that runs. The first accepted poll is the **baseline**. It prints every extracted card and writes nothing to PMDB. Expect about 15 shows. Check titles, seasons, episodes, and minutes-left/Next Episode status.

   Example baseline report shape:

   ```text
   WatchBridge poll (manual, dry-run) - baseline
   Baseline saved: 15 titles. No inference on the first snapshot.
     - Show Name S01E02 [12m left]
     - Another Show S02E01 [Next Episode]
     - A Movie [4m left]
   Snapshot: /data/snapshots/20270101T200000.123456Z.json
   ```

   If extraction fails, the title count is wrong, or a card is missing, use the still-open remote view to inspect the Home layout and check `docker compose logs --tail=200 watchbridge`. The extractor is heuristic because the Paramount+ DOM is not public. The snapshot file and the extractor in `watchbridge/extractor.py` are the places to adjust. No inference starts until a baseline is accepted.

6. Turn the remote view off and recreate:

   ```bash
   # set WATCHBRIDGE_REMOTE_VIEW=0 in .env
   docker compose up -d --force-recreate
   ```

   Now no noVNC, VNC, or Xvfb processes start. The published port has no listener inside the container. Confirm `watchbridge status` says `remote view: disabled`.

If the session expires later, `status` shows `paused: needs_relogin` and scheduled polls stop. Repeat the same remote-view flow, sign in, run `watchbridge poll`, and turn remote view off again. A manual poll clears the pause; it never loops login attempts.

## Daily use

### Manual poll

```bash
docker compose exec watchbridge watchbridge poll
```

This sends a request to the running daemon over a Unix socket inside the container. Only one poll runs at a time. A second request returns "a poll is already running".

Scheduled polls run every 6 hours (configurable). The first scheduled poll is one interval after the last completed poll; there is no immediate poll on a fresh install so the baseline is under your control.

### Status

```bash
docker compose exec watchbridge watchbridge status
```

Shows mode (`dry-run`/`live`), profile, baseline time, pause reason, last poll, event counts, pending PMDB writes, open review items, and storage paths.

### Dry-run reports

Dry-run is the default (`WATCHBRIDGE_DRY_RUN=true`). A dry-run poll still updates observed state and advances the baseline. It logs/reports `would mark X S/E watched` and writes nothing to PMDB. The report appears on `poll` output and in container logs only when there is something to report (dry-run/live writes, new review items, failures, or the baseline).

- Dry-run candidates are recorded with status `dry_run` in `/data/watchbridge.db`.
- **When you flip to live, dry-run candidates are not replayed.** State has already advanced. Only later detected events go live. This keeps the switch forward-only.
- If `PMDB_API_KEY` is set in dry-run, candidates already in PMDB history are skipped and not reported as "would mark". If the key is missing or history cannot be read, dry-run still reports, with a note that PMDB history was not checked.

Read logs:

```bash
docker compose logs -f --tail=200 watchbridge
```

### Flip to live

After you have watched dry-run reports for your chosen period (the plan is 2 weeks):

1. Set `WATCHBRIDGE_DRY_RUN=false` in `.env`.
2. Recreate the container: `docker compose up -d --force-recreate`.
3. Check `watchbridge status` says `mode: live`.
4. Trigger `watchbridge poll` and check the report.

Live writes are sent with `?dedupe=true` and also checked against PMDB history. Failures are stored in `pending_writes` and retried on the next poll. Retries keep the same `(TMDB ID, media type, season, episode)` dedupe key, so a retry does not double-mark. If a POST reaches PMDB but the reply is lost, the server-side `dedupe=true` handles the repeat.

### Review queue

Review items never auto-write. They are reported when new. List them with:

```bash
docker compose exec watchbridge watchbridge review
```

Bind a TMDB ambiguity/unmatched item once; the binding is remembered in SQLite:

```bash
docker compose exec watchbridge watchbridge bind <review-id> <tmdb-id>
docker compose exec watchbridge watchbridge poll
```

Held events for that title are processed on the next poll. `watchbridge bind` validates the TMDB ID and stores season episode counts for cross-season advances.

To clear informational review items you do not need to act on:

```bash
docker compose exec watchbridge watchbridge ack <review-id>
# or
docker compose exec watchbridge watchbridge ack all
```

`ack` on a TMDB match item is not a substitute for `bind`; the next poll will ask again until a binding exists.

## Inference rules

The differ is pure and offline (`watchbridge/differ.py`). It compares the previous accepted snapshot with the current one.

Auto-write candidates:

- Episode advances from S/E to a later S'/E' → mark every episode from the old point up to, but not including, the new point. A move of exactly 10 episodes is allowed; more than 10 goes to review.
- In-progress S/E becomes **Next Episode** at S/E+1 → mark S/E.
- Movie seen with ≤5 minutes left, then absent → mark the movie.
- An in-progress TV episode seen with ≤5 minutes left, then absent → mark that episode (for example a season finale that leaves the row).
- Cross-season advances use TMDB season episode counts. If counts are unavailable, the advance goes to review instead of guessing.

Review only, never auto-write:

- A title disappears with more than 5 minutes left (or with progress unknown), or a show disappears while showing **Next Episode**.
- A resume point jumps backward. Nothing is un-marked in PMDB.
- A new show first appears mid-season (not at S1E1). Earlier episodes are not assumed watched.
- A single interval advances more than 10 episodes.
- A cross-season advance has no episode counts.
- A TMDB match is ambiguous or has no exact title match. One ask per title; bind once and remember it.
- Status changes to **Next Episode** at the same S/E point without advancing.

No event:

- Minutes-left decreases only (same episode, no status change).
- **Next Episode** is unchanged.
- A new show first appears at S1E1 in progress.
- A movie is still present, even at ≤5 minutes left.

Guardrails:

- Profile label not `SRIKANTH` → abort, report `profile_mismatch`, write nothing, keep previous state.
- Login wall, CAPTCHA, or expired session → abort, report `session_expired`, set `paused: needs_relogin`, keep previous state. Never loop login, never solve CAPTCHA.
- Keep Watching row missing → extraction failure, previous state kept.
- Card count collapse from at least 4 cards to ≤40% of the previous count (for example 15 → 0) → extraction failure, not mass disappearance. Previous state is kept and a report is logged. Thresholds are configurable.
- Every successful extraction is saved as JSON even when the collapse guard rejects it for inference.

## State, snapshots, and backups

Inside the container:

- `/data/watchbridge.db` — SQLite state, bindings, events, pending writes, reviews, poll runs.
- `/data/snapshots/*.json` — every snapshot, including rejected extraction snapshots, with `accepted` and `error` fields.
- `/data/watchbridge.sock` — local daemon control socket; never published.
- `/profile/chromium/` — browser profile and cookies.
- `/data/backups/` — backup archives.

Create a consistent backup of state and snapshots:

```bash
./scripts/backup.sh
```

This uses SQLite's online backup API, archives `watchbridge.db` and `snapshots/` into `backups/watchbridge-<utc>.tar.gz` on the host, and leaves the archive mode `600`. It does not include the browser profile or API keys. Wire `scripts/backup.sh` into your existing host backup job, or copy `backups/` with your usual config backup.

Restore (stop the container first; browser profile is left alone and may require re-login if the host changed):

```bash
docker compose stop watchbridge
docker run --rm \
  -v watchbridge_data:/data \
  -v "$PWD/backups:/backup:ro" \
  alpine:3.20 sh -c 'rm -f /data/watchbridge.db /data/watchbridge.db-wal /data/watchbridge.db-shm && tar xzf /backup/watchbridge-YYYYMMDDTHHMMSSZ.tar.gz -C /data'
docker compose up -d
```

## Configuration

All settings are environment variables in `.env`. Defaults are in `watchbridge/config.py`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `WATCHBRIDGE_DRY_RUN` | `true` | Log/report only; no PMDB writes. Set `false` for live. |
| `WATCHBRIDGE_REMOTE_VIEW` | `0` | `1` starts Xvfb/x11vnc/noVNC and a headed browser; scheduled polls pause. |
| `WATCHBRIDGE_PROFILE_NAME` | `SRIKANTH` | Required profile label before any extraction. |
| `WATCHBRIDGE_POLL_INTERVAL_HOURS` | `6` | Scheduled poll interval. |
| `WATCHBRIDGE_NEAR_END_MINUTES` | `5` | "Near end" threshold for movie/TV disappearance and movie near-end rule. |
| `WATCHBRIDGE_BINGE_CAP` | `10` | More than this many episodes in one interval goes to review. |
| `WATCHBRIDGE_COLLAPSE_MIN_PREVIOUS` | `4` | Minimum prior cards before the collapse guard can trigger. |
| `WATCHBRIDGE_COLLAPSE_RATIO` | `0.4` | Reject when current cards ≤ previous × ratio. |
| `WATCHBRIDGE_NOVNC_BIND` | `127.0.0.1` | Host bind address for noVNC. Keep loopback or tailnet. |
| `WATCHBRIDGE_NOVNC_PORT` | `6080` | Host port for noVNC. |
| `WATCHBRIDGE_PAGE_TIMEOUT_SECONDS` | `45` | Browser navigation timeout. |
| `WATCHBRIDGE_SETTLE_SECONDS` | `20` | Maximum wait for Home content/profile. |
| `PMDB_API_KEY` or `PMDB_API_KEY_FILE` | unset | PMDB API key. |
| `PMDB_BASE_URL` | `https://publicmetadb.com` | PMDB base URL. |
| `TMDB_API_KEY` / `TMDB_API_KEY_FILE` | unset | TMDB v3 API key. |
| `TMDB_BEARER_TOKEN` / `TMDB_BEARER_TOKEN_FILE` | unset | TMDB v4 read token (alternative to v3 key). |
| `TMDB_BASE_URL` | `https://api.themoviedb.org/3` | TMDB base URL. |

Reporting is only container logs and `watchbridge status` / `watchbridge review` for now. No external notification service is wired.

## Tests

The differ, parser, TMDB matching, PMDB client contract, and poll pipeline tests use fixture snapshots and local fake HTTP servers. No browser or external network is needed.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Covered: episode advance, next-episode flip, binge cap (including the exact-10 boundary), disappearance with lots left, movie near-end, backward jump, new mid-season show, cross-season counts, extraction collapse, minutes-left-only silence, card parsing, PMDB pagination/payload/auth/retry classification, TMDB ambiguity/year binding, dry-run, live write, failed-write retry, and session pause.

## Prior art and licenses

Clean-room implementation. No code was copied from the reference projects. Patterns taken:

- **ScroSync** (AGPL-3.0) — adapter discipline: read inside the signed-in session, read-only paths, low request budget, no login retry. No Paramount+ adapter exists there.
- **Universal Trakt Scrobbler** (MIT) — per-service adapter structure and page-scraping patterns. No Paramount+ support.
- **Plekt** (AGPL-3.0) — canonical local history, durable queue, dedupe, backup thinking, scaled down to one sink.
- **CrossWatch** (AGPL-3.0) — PMDB provider reference for watched-history shape, dedupe, and queue/retry behavior. Its new Fetcher extension does **not** list Paramount+ among supported services (as of this build), so this pilot is still needed. If you copy any AGPL code later, keep the AGPL obligations in mind; this repo currently copies none.

## Known limits

- Paramount+ has no viewing-history page. This is forward-only polling inference from Keep Watching; it can miss a show that is watched and removed between two polls.
- `watched_at` in PMDB is the poll's detection time, not the exact time you watched. PMDB accepts it as an ISO timestamp.
- The Keep Watching DOM extractor is heuristic and was tested offline with synthetic cards and fixtures. The first real baseline after sign-in is the required verification step.
- Only Paramount+ is implemented. A future adapter should return the same snapshot shape (`kind`, `title`, `season`, `episode`, `status`, `minutes_left`, `progress`, optional year/episode title) from a `capture()` method; the differ, resolver, queue, and PMDB writer stay unchanged.
- The sign-in view has no app-level login. Keep it on loopback or a tailnet, and turn `WATCHBRIDGE_REMOTE_VIEW` back off after use.
- Chromium runs as non-root with `--no-sandbox` because the container does not grant the Chromium sandbox privileges.
