# KinoProof Studio

KinoProof Studio is a browser front end for the pipeline in `skills/kinoproof/scripts/kinoproof.py`. It shows a run while it happens: the call sheet, the live storyboard, the six production phases, the vision review, the repair prompt changes, the director log, the cost meter and the final cut. Every run also has a public read-only viewer link that needs no account.

- Live read-only gallery and viewer (Vercel): <https://kinoproof.vercel.app>
- Public live studio (Vercel `/studio`, proxied to the VPS director): <https://kinoproof.vercel.app/studio>
- Source: <https://github.com/GekkeTovie/kinoproof>

## What runs where

| Part | Where | Notes |
| --- | --- | --- |
| Static frontend, built-in fallback gallery, public viewer | Vercel (`web/` + `vercel.json`) | `vercel deploy --prod` works without a build step. `/runs`, `/studio` and `/v/<token>` rewrite to `index.html`. `/gallery-data/*` and `/gallery-media/*` rewrite to the VPS gallery routes. |
| Published gallery data and media | NUC MinIO bucket `kinoproof-gallery` (`social-rejects-storage-minio-1`), read by the studio server through a reverse SSH tunnel from NUC `127.0.0.1:9100` to VPS `127.0.0.1:19100` | Publishing uploads files straight to the bucket. No git commit, push or GitHub token is needed. |
| Live director (start, stop, queue, SSE, real pipeline runs) | VPS `tovie.it.com` (systemd user service `kinoproof-studio`, 127.0.0.1:8910), exposed at `https://kinoproof.vercel.app/studio` through a Vercel rewrite to `kinoproof-origin.185.228.82.238.nip.io` | A run takes 20 s to several minutes of FFmpeg and paid API calls. That does not fit the Vercel function time limit, so the director is a separate long-lived Python process behind Caddy. |
| Live viewer during a run | Same studio server (`/v/<token>`) | Read-only, no account, same SSE stream as the director view. |
| Gallery of a live run | `studio_runs/<id>/` until published; then the S3 bucket | A finished, approved run is published with **Publish to gallery**; it appears on `/runs` and `/v/<token>` through the VPS gallery routes. |

No Pollinations key exists on the Vercel site. The static site contains the UI, fonts and the built-in fallback runs (`web/data/runs/`, media from raw.githubusercontent.com). Published runs come from the S3 bucket through the VPS; when that route or the NUC is down, the gallery falls back to the built-in list and the old Dawn Crossing viewer keeps working.

## Start the studio locally

```bash
# FFmpeg/ffprobe must be on PATH, or set FFMPEG_BIN and FFPROBE_BIN.
python studio/server.py --port 8787
```

Open <http://127.0.0.1:8787> and sign in with Pollinations. Optional flags:

- `--store <dir>`: where run folders are kept (default `studio_runs/`, gitignored).
- `--public-url https://studio.example.com`: public base URL, used for the OAuth redirect URI.
- `--no-examples`: do not import the example runs into the gallery.
- `--dev-login`: loopback-only test sign-in with `POLLINATIONS_API_KEY` from the environment. Never use it on a public host; the server refuses to start with it outside loopback.

Environment variables: `STUDIO_HOST`, `STUDIO_PORT`, `STUDIO_STORE`, `STUDIO_PUBLIC_URL`, `STUDIO_DEV_LOGIN=1` (loopback only), `POLLINATIONS_APP_KEY` (optional OAuth client id, see below), `FFMPEG_BIN`, `FFPROBE_BIN`.

## Pollinations sign-in (OAuth 2.1 + PKCE)

The pre-review on #23646 asked to replace API-key entry with Pollinations sign-in. The flow found in the Pollinations docs at <https://enter.pollinations.ai/.well-known/oauth-authorization-server> is the OAuth consent flow behind Pollinations Pay.

- Discovery: `GET https://enter.pollinations.ai/.well-known/oauth-authorization-server` gives authorize, token and userinfo endpoints.
- Authorize: `https://enter.pollinations.ai/authorize` with `response_type=code`, `client_id` (optional App Key `pk_...`), `redirect_uri`, `state`, `code_challenge` (S256), `code_challenge_method=S256`, `scope=profile usage` and the extra parameters `budget=5` and `expiry=7`. Without an App Key the consent screen names the redirect host ("Unknown app" + `127.0.0.1`); with an App Key at <https://enter.pollinations.ai> it shows the app name. The user can change the budget and expiry on the consent screen.
- Token: `POST https://enter.pollinations.ai/api/oauth/token` with the authorization code, PKCE verifier and redirect URI. The response is an API key (a user key) with the approved budget and a 7-day expiry. No refresh token is issued.
- Userinfo: `GET https://enter.pollinations.ai/api/device/userinfo` with the token gives the display name and avatar for the top bar.
- The studio keeps the token and the session id in server memory only, behind an `HttpOnly; SameSite=Lax` cookie named `kp_session` (Secure when the request is HTTPS). It never reaches the browser UI, events, logs or repository. Only the pipeline child process receives it, as `POLLINATIONS_API_KEY` in its environment.
- The consent page can sign the user in with GitHub or Google, or with a Vercel-hosted Pollinations account if present. The redirect URI must match the studio's `/api/auth/callback` exactly; set `STUDIO_PUBLIC_URL` for a public host.

For a permanent public studio, create an App Key at Pollinations with redirect URI `https://kinoproof.vercel.app/studio/api/auth/callback` and set `POLLINATIONS_APP_KEY=pk_...`.

## Event stream and SSE

Every run folder gets `events.jsonl` next to `plan.json`, `result.json` and `render/log.txt`. Each line is one JSON object:

```json
{"v":1,"seq":17,"ts":"2026-12-19T20:42:40Z","type":"shot.status","data":{"shot":"s1","status":"image-generating","attempt":1}}
```

Event types: `run.start`, `phase.start`, `phase.end`, `plan.ready`, `shot.status`, `shot.media`, `render.file`, `review.start`, `review.frame`, `review.contact`, `review.round`, `repair.start`, `repair.prompt`, `repair.done`, `cost.update`, `log.line`, `deliver.file`, `deliver.media`, `run.done`, `run.error`, `run.stopped`.

SSE was chosen over WebSocket because updates only go from server to browser: the standard library can stream it, `EventSource` reconnects by itself and sends `Last-Event-ID` (the server also accepts `?after=<seq>`), and the studio has no extra dependency. The server tails `events.jsonl` every 200 ms and writes one unnamed SSE message per event (`id: <seq>` + `data: <json>`), so `onmessage` receives every event. The browser applies each event to one reducer in `web/assets/app.js`; the same reducer drives live runs, viewer pages and replay. A finished run reloads through the same endpoint, and a page refresh during a run reconnects to the active run.

## Security model

- One run per signed-in visitor: the studio keeps one active run slot and a bounded queue (see `limits` in `/api/config`).
- Hard cost limit: `--max-cost` (default $0.25 in the studio UI, allowed range $0.05–$0.50) is passed to the pipeline. Before every paid call the pipeline subtracts a reserve; after every call it reads the real balance and aborts with `run.error` when the limit would be exceeded.
- Stop button: `POST /api/runs/<id>/stop` kills the pipeline process tree and writes `run.stopped`.
- No arbitrary commands from the browser: the server only runs the fixed pipeline script with validated options (prompt length, title length, shots 1–6, repairs 0–4, seed range, voice allowlist).
- Director endpoints require the session cookie and run ownership. Viewer endpoints (`/api/view/<token>`, `/api/view/<token>/stream`, `/api/view/<token>/events`, `/v/<token>`) are read-only; viewer tokens are random 32-character URL-safe strings and write endpoints are not routed for them.
- Output is scrubbed for keys and local paths before it reaches an SSE message or log (`scrub_text` in `studio/server.py`). Media files are served with path traversal checks and Range support for video seeking.

## Hosting on Vercel

`vercel.json` has `outputDirectory: "web"`, SPA rewrites for `/runs`, `/studio` and `/v/(.*)` to `/index`, and security headers (CSP, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`). The gallery data lives in `web/data/runs/index.json` and `web/data/runs/<token>.json`, built from `examples/`:

```bash
python studio/build_static.py
```

Run that after changing the built-in examples, then commit `web/data/runs/` and deploy (`vercel deploy --prod` or the Git integration on `main`). In normal use the published gallery comes from S3: `vercel.json` rewrites `/gallery-data/:path*` to the VPS `/gallery/data/runs/:path*` and `/gallery-media/:path*` to `/gallery/media/:path*`. The static site merges the built-in list with the S3 index (S3 wins on the same id) and loads `/v/<token>` first from `web/data/runs/<token>.json`, then from `/gallery-data/<token>.json`. If the gallery route or the NUC is unavailable, the built-in list and its viewers still load.

For a live run shared with friends, keep the studio running on the machine or VPS and send the `/v/<token>` link from the run header (or run behind a tunnel with `STUDIO_PUBLIC_URL`). The Vercel site cannot run FFmpeg jobs or accept director logins because serverless functions time out and the studio server is a long-lived stdlib HTTP server.

## Public studio on the VPS

- Public URL: <https://kinoproof.vercel.app/studio>. The browser only sees the Vercel host; the Vercel rewrite `/studio` and `/studio/:path*` proxies to `https://kinoproof-origin.185.228.82.238.nip.io` (Caddy on the VPS, HTTPS certificate by Caddy).
- The old URL `https://kinoproof.185.228.82.238.nip.io` permanently redirects to `https://kinoproof.vercel.app/studio`. The proxy uses a separate origin host so that this redirect cannot loop with the Vercel rewrite.
- Code: `/home/tovieit/sites/kinoproof` (git clone of `main`).
- Service: systemd user unit `~/.config/systemd/user/kinoproof-studio.service`, `Restart=always`, enabled at login (linger is on). It runs `python3 studio/server.py --host 127.0.0.1 --port 8910` with `EnvironmentFile=/home/tovieit/apps/kinoproof/studio.env` (mode 600). Log: `/home/tovieit/apps/kinoproof/studio.log`.
- Store: `/home/tovieit/apps/kinoproof/store` (runs, `quota.json`, `imported.json`).
- Caddy: `kinoproof-origin.185.228.82.238.nip.io` has `reverse_proxy 127.0.0.1:8910` with `flush_interval -1` for SSE; `kinoproof.185.228.82.238.nip.io` redirects to the Vercel `/studio` URL. A timestamped `Caddyfile.bak-kinoproof-*` backup is next to it. Reload with `caddy reload --config /home/tovieit/apps/caddy/Caddyfile`.
- Health: `GET /api/health` returns `{"ok": true, "mode": "runner", "provider": "live"}`; `GET /api/config` shows the limits.
- Update: `cd /home/tovieit/sites/kinoproof && git pull --ff-only`, then `systemctl --user restart kinoproof-studio`.
- `STUDIO_PUBLIC_URL=https://kinoproof.vercel.app/studio`; the base path `/studio` is derived from it (or set `STUDIO_BASE_PATH`). The studio then prefixes its HTML asset URLs, redirects, SSE/API URLs and cookie path (`Path=/studio`) with that prefix. The OAuth redirect URI is `https://kinoproof.vercel.app/studio/api/auth/callback`.
- Sign-in uses Pollinations OAuth with the App Key (`POLLINATIONS_APP_KEY=pk_...`, set in the mode-600 env file on the VPS); the consent page shows the app name. The redirect URI is `https://kinoproof.vercel.app/studio/api/auth/callback`.
- Gallery storage: `/home/tovieit/apps/kinoproof/gallery.env` (mode 600, loaded with a second `EnvironmentFile` in the systemd unit) holds `STUDIO_S3_ENDPOINT=http://127.0.0.1:19100`, `STUDIO_S3_BUCKET=kinoproof-gallery`, `STUDIO_S3_REGION`, `STUDIO_S3_ACCESS_KEY` and `STUDIO_S3_SECRET_KEY` (a MinIO user `kinoproof-gallery` with read/write/delete only in that bucket). On the NUC the user unit `kp-s3-tunnel.service` forwards MinIO `127.0.0.1:9100` to VPS `127.0.0.1:19100` over the existing reverse-tunnel key (its VPS authorized_keys line has `permitlisten="127.0.0.1:19100"`). No GitHub token is needed for publishing.

## Vercel subpath proxy

`vercel.json` rewrites `/studio` and `/studio/:path*` to the VPS origin host. Vercel passes the streamed SSE response, cookies, `Location` redirects, request bodies and headers through to the browser under `kinoproof.vercel.app`, so no Vercel function runs and no serverless time limit applies. The gallery (`/`, `/runs`, `/v/<token>`) stays static on Vercel and is not touched by the proxy. The response CSP sent by the VPS allows only `'self'` scripts, same-origin API/SSE connections, Google Fonts, and the gallery media hosts.

## Edit a cut into a new version

A finished run shows **Edit and re-render**. The studio loads the cut plan (`GET /api/runs/<id>/plan`, owner only) and shows the title, cost limit and per-shot caption, narration, seconds and image prompt. Saving posts to `POST /api/runs/<id>/edit`:

- The server validates every field (caption 80, narration 300, image prompt 8-1000, seconds 1-10, cost limit $0.05-0.50) and writes `plan.json` into a new run folder.
- The new run gets a new id and viewer token, `parent_id`, `root_id` and `version = parent + 1`. Version 1 stays untouched with its own media, events and link.
- The pipeline runs with `--plan plan.json` and the same cost limit (`--max-cost`), so a new version can never spend more than the hard limit. The daily quota counts the new version as a run.
- Viewer links of the same lineage show version chips (Version 1, Version 2, ...). Example runs that were published to `examples/` keep one token on the studio and on Vercel.

## Publish to the gallery (S3 on the NUC)

A finished run with a passed vision review shows **Publish to gallery** (`POST /api/runs/<id>/publish`, owner only). The server calls `studio/publish.py`, which uploads straight to the MinIO bucket through `studio/s3_store.py`:

1. Stages the public files of the run: `plan.json`, `events.jsonl`, `shots/`, `frames/`, `final.mp4`, `result.json`, logs, review JSON and a public `meta.json`. Keys and machine paths are scrubbed.
2. Uploads them to `gallery/media/<example_id>/...`, writes the viewer payload to `gallery/data/runs/<token>.json`, the run row to `gallery/runs/<example_id>.json` and rebuilds `gallery/data/runs/index.json` from all rows.
3. No git commit, push or GitHub token is involved. A Vercel rewrite serves the bucket through the VPS at `/gallery-data/*` and `/gallery-media/*` (Range 200/206 supported by the studio server).
4. Marks the run with `example_id` and `published_url`; a second click returns "already in the gallery". Publishing the same run again reuses the same id and token, so it never duplicates an entry. Each edited version is its own run and gets its own entry; older versions stay in the bucket and in the index.
5. If the storage is unreachable, the endpoint returns a clean `502 publish_failed` and the run stays unpublished; gallery routes return `503 gallery_unavailable` and the static site falls back to its built-in runs.

Existing runs were uploaded with `python studio/publish.py --backfill` (same viewer tokens); the built-in `examples/` and `web/data/runs/` remain as the static fallback and Dawn Crossing (`/v/WERB0r4EJobWlbFJVctS0PSjNx-DOu8w`) is in both.

## Limits, queue and retention

Environment variables on the VPS env file (defaults in brackets):

- `STUDIO_MAX_RUNS_PER_DAY` [6] and `STUDIO_DAILY_COST_USD` [1.00]: per Pollinations account (hashed user key), reset at 00:00 UTC. The run's own hard stop stays `--max-cost` ($0.05-$0.50, default $0.25).
- `STUDIO_MAX_QUEUE` [8]: bounded wait list. One active run per signed-in visitor; one worker.
- Rate limits: 240/min general API, 6 submissions per hour per IP (new runs and edits), 20 sign-in starts per minute per IP. Behind Caddy the client IP comes from `X-Forwarded-For`.
- Queue persistence: `meta.json` and `events.jsonl` are written per run. After a restart, queued runs are put back on the queue; a run that was mid-flight is marked failed with a clear `run.error` (no silent spend).
- Retention: `STUDIO_RETENTION_DAYS` [14] and `STUDIO_RETENTION_MAX_RUNS` [100] prune old, finished, unpublished studio runs (folders are deleted). Published examples are never pruned.

## Stub provider for tests

`STUDIO_FAKE_PROVIDER=1` (or `--fake-provider`) switches the worker to `studio/fake_pipeline.py`. It writes the same files and event types as the real director without any Pollinations call, so the whole HTTP chain (sign-in gate, queue, SSE, reconnect, edit version, publish) can be tested end-to-end offline. It is refused together with `--dev-login` on a public HTTPS URL; the production VPS service runs `provider: live`.

## Back-ups, monitoring and health

- Back-up: systemd user timer `kinoproof-backup.timer` (daily, 04:40 with a small random delay) runs `studio/backup.py --store /home/tovieit/apps/kinoproof/store --out /home/tovieit/backups/kinoproof --keep 7 --gallery` with `studio.env` and `gallery.env` included. It writes a mode-600 `kinoproof-<UTC>.tar.gz` (store plus the env files, systemd unit and Caddyfile) into a mode-700 folder and mirrors changed objects from the S3 `kinoproof-gallery` bucket into `backups/kinoproof/gallery/`. Old archives beyond the newest seven are pruned; the gallery mirror is incremental (unchanged sizes are skipped).
- Monitoring: systemd user timer `kinoproof-monitor.timer` (every 10 minutes) runs `studio/monitor.py --base-url http://127.0.0.1:8910 --base-url https://kinoproof.vercel.app/studio`, which checks `/api/health` and sends an invalid OAuth callback request to both the local and the public URL. The monitor expects a 302 to `/?auth=failed` with no session cookie and exits non-zero otherwise; output goes to `/home/tovieit/apps/kinoproof/monitor.log` and the journal (`systemctl --user status kinoproof-monitor.service`).
- Pulse heartbeat: `kinoproof-studio` is registered in the TovieOS Pulse hub allowlist (`/home/tovieit/sites/n8n-hub/data/pulse-allowlist.json`). The systemd user timer `pulse-beat@kinoproof-studio.timer` sends a beat every 20 s and the hub reports the service as `up`; a missing beat turns it `degraded` after 150 s and `down` after 300 s. The existing alert channel was verified with `WATCHDOG_PUSH_LEVEL=info /home/tovieit/bin/agent-watchdog.py --test` (the default `crit` level suppresses the info test): the local ntfy topic received `Watchdog test`.
- Failed runs and monitor failures are visible in `monitor.log` and `systemctl --user status kinoproof-monitor.service`.
- Manual check: `python3 studio/monitor.py --base-url http://127.0.0.1:8910 --base-url https://kinoproof.vercel.app/studio`.

## Tests

```bash
python -m unittest discover -s tests -p 'test_*.py'
```

24 tests. `tests/test_events.py` covers the pipeline event writer, redaction and the budget stop. `tests/test_studio.py` covers OAuth PKCE, session handling, queue limits, SSE framing, viewer read-only access, media Range requests, stop, the fake-provider run, edit versions, S3 publish with idempotency and version preservation, the gallery routes (index, viewer payload, media Range 200/206/416, path checks, 503 fallback and credential scrubbing), quota, rate limit, queue restart, retention and the `/studio` base path (asset URLs, cookie path, redirects, OAuth redirect URI). `tests/test_ops.py` covers the backup archive, rotation and gallery mirror, plus the health and OAuth-callback monitor.
