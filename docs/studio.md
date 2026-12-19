# KinoProof Studio

KinoProof Studio is a browser front end for the pipeline in `skills/kinoproof/scripts/kinoproof.py`. It shows a run while it happens: the call sheet, the live storyboard, the six production phases, the vision review, the repair prompt changes, the director log, the cost meter and the final cut. Every run also has a public read-only viewer link that needs no account.

- Live read-only gallery and viewer (Vercel): <https://kinoproof.vercel.app>
- Source: <https://github.com/GekkeTovie/kinoproof>

## What runs where

| Part | Where | Notes |
| --- | --- | --- |
| Static frontend, example gallery, public viewer for the example runs | Vercel (`web/` + `vercel.json`) | `vercel deploy --prod` works without a build step. `/runs`, `/studio` and `/v/<token>` rewrite to `index.html`. |
| Live director (start, stop, queue, SSE, real pipeline runs) | Local machine or a VPS with Python 3.10+ and FFmpeg | A run takes 20 s to several minutes of FFmpeg and paid API calls. That does not fit the Vercel function time limit, so the director is a separate long-lived process. |
| Live viewer during a run | Same studio server (`/v/<token>`) | Read-only, no account, same SSE stream as the director view. |
| Gallery of a live run | `studio_runs/<id>/` | Saved on the studio machine; copy it into `examples/` and rerun `python studio/build_static.py` to publish it on the static site. |

No Pollinations key exists on the Vercel site. The static site only contains public example data, fonts, the UI and the example media URLs (raw.githubusercontent.com).

## Start the studio locally

```bash
# FFmpeg/ffprobe must be on PATH, or set FFMPEG_BIN and FFPROBE_BIN.
python studio/server.py --port 8787
```

Open <http://127.0.0.1:8787> and sign in with Pollinations. Optional flags:

- `--store <dir>`: where run folders are kept (default `studio_runs/`, gitignored).
- `--public-url https://studio.example.com`: public base URL, used for the OAuth redirect URI.
- `--no-examples`: do not import the two example runs into the gallery.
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

For a permanent public studio, create an App Key at Pollinations with redirect URI `https://<your-host>/api/auth/callback` and set `POLLINATIONS_APP_KEY=pk_...`.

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

Run that after changing the examples, then commit `web/data/runs/` and deploy (`vercel deploy --prod` or the Git integration on `main`). The static site detects that `/api/health` is absent and runs in read-only mode: the home page explains that the full director runs from the repository, the runs gallery and `/v/<token>` work, and media loads from `raw.githubusercontent.com`.

For a live run shared with friends, keep the studio running on the machine or VPS and send the `/v/<token>` link from the run header (or run behind a tunnel with `STUDIO_PUBLIC_URL`). The Vercel site cannot run FFmpeg jobs or accept director logins because serverless functions time out and the studio server is a long-lived stdlib HTTP server.

## Tests

```bash
python -m unittest discover -s tests -p 'test_*.py'
```

`tests/test_events.py` covers the pipeline event writer, redaction and the budget stop. `tests/test_studio.py` covers OAuth PKCE, session handling, queue limits, SSE framing, viewer read-only access, media Range requests and stop.
