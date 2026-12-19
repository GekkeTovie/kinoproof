# Problems found on the Pollinations platform (quest #22497)

Run date: 2026-12-19. Key type: secret key with `profile usage` scope, quest credit only (paid balance 0). Every item was hit while building and running KinoProof.

## 1. `microsoft/mai-image-2.7` returns 503 "Generation cache is temporarily unavailable"

- **Where**: local pipeline, shot 2 of run 02 (`seed=32`, width 1344, height 768).
- **Reproduce**: `GET https://gen.pollinations.ai/image/<new-prompt>?model=microsoft/mai-image-2.7&width=1344&height=768&seed=32` with a fresh prompt and seed.
- **Observed**: HTTP 503 `{"success":false,"error":{"message":"Generation cache is temporarily unavailable","code":"SERVICE_UNAVAILABLE"}}` after about 27 s. The same model worked for the other shots and on retry.
- **Impact**: a call fails late; the pipeline needs a model fallback (`flux.1-schnell`) to finish.
- **Suggested fix**: retry the cache lookup once or twice server-side before returning 503, and document `SERVICE_UNAVAILABLE` as retryable in the image docs.

## 2. `mai-image-2.7` rejects 16:9 sizes under 768 px per side only at request time

- **Where**: first call with `width=1280&height=720`.
- **Observed**: HTTP 400 `'height' must be at least 768 pixels.` The model list does not show this limit in its pricing entry, and the image params table only mentions "model-specific constraints apply".
- **Impact**: the natural 720p request fails once and costs a round trip.
- **Suggested fix**: list `min_side` and size constraints per model in `/image/models` (or clamp instead of 400).

## 3. Hosted MCP limit: 16 tool calls per request is tight for a full video

- **Where**: `agent.ts` on the hosted code agent runtime (`BUILD_YOUR_OWN_AGENT.md`: "`mcp.tools(server)` ... limited to sixteen calls per request").
- **Observed by design review**: a 3-shot film needs: 1 balance, 1 computer write, 3 images, 1 narration, 1 title card, 1 render, 1 frame extract, 1 vision review, 1 probe, 1 usage, 1 end balance = 14 calls before any repair. One repair (1 image + 1 re-render) hits 16; a second repair or per-shot frame checks exceed the limit.
- **Suggested fix**: raise the per-request MCP call cap for code agents (for example 32), and document the cap in the code-agent guide with a worked example.

## 4. MCP `runFfmpeg` has no custom font and no multi-frame output for review

- **Where**: hosted `ffmpeg` MCP server.
- **Observed**: `runFfmpeg` accepts public HTTPS sources only, saves them as `input0...`, and has no way to pass a drawn caption or title font. A hosted agent cannot use `drawtext` with a bundled font file, so captions cannot be burned in and the agent must draw a title card with `visuals renderTable`. Output is one resource link, so each review frame needs its own `runFfmpeg` call (one call per frame against the 16-call budget).
- **Suggested fix**: add an optional `font` or `overlay_text` argument to `runFfmpeg`, and accept several timestamps with `-ss` / `-frames:v 1` in one call that returns several PNG links.

## 5. `computer` bash cannot run FFmpeg or keep generated files from `ffmpeg` MCP

- **Where**: hosted `computer` MCP server.
- **Observed**: only `bash` (no Node, no Python, no ffmpeg) and `javascript`. The shell has no `ffmpeg`, so the agent writes the cut plan there but must send every render through the `ffmpeg` MCP server. Outputs from `runFfmpeg` are media links, not files in `/workspace`, so the agent cannot re-render from a workspace copy.
- **Suggested fix**: state the available binaries in the tool description, or expose a workspace mount between `computer` and `ffmpeg`.

## 6. Hosted agent registration needs a key with `account:keys`, but the locally stored studio key only has `profile usage`

- **Where**: `polli agents create --config code-agent.json` / `POST /account/agents`.
- **Observed**: the locally stored key from the previous studio session has scope `profile usage`; creating an agent is an account key operation. The guide says "A linked GitHub username is required" and "API keys need the `account:keys` permission", but the key minted by the studio login does not include it, so the creator must mint a new key with that scope in the dashboard first.
- **Suggested fix**: mention the required permission in the code-agent section of `BUILD_YOUR_OWN_AGENT.md` next to the `agents create` command, and point to the exact dashboard toggle.

## 7. Paid-only video models are hidden from `GET /v1/models?type=video` with a zero paid balance

- **Where**: model discovery for the optional generated-clip path.
- **Observed**: `GET /v1/models?type=video` returned 0 models for this key (paid balance 0). The clip model (`alibaba/wan-2.2-fast`) is listed in `/image/models` and in the polli skill, but a `listModels type=video` call in a hosted agent returns nothing, so the agent cannot discover a clip model by type and must hardcode it.
- **Suggested fix**: include paid-only models in the list with `paid_only: true` instead of filtering them out, so agents can show the paid path and its price.

## 8. Vision review of rendered frames needs an explicit rule about editor overlays

- **Where**: review prompt design with `openai/gpt-5.4-mini` as the vision model.
- **Observed**: the vision model flagged the title and caption band drawn by FFmpeg `drawtext` as "baked-in text artifacts" in the artwork until the prompt explicitly said the title and caption band are drawn by the editor on purpose. It also labeled a subject problem as `kind: caption`.
- **Suggested fix**: not a platform bug; noted for other quest entries that reuse a vision check: separate "text drawn by the compositor" from "text inside the generated artwork" in the review prompt, and do not trust the reviewer's `kind` field alone.

## 9. Hosted agent tokens lack `account:usage`, and the 16-call cap leaves no room for repair after a failed review

- **Where**: real hosted run of `community/GekkeTovie/kinoproof` (2026-12-19).
- **Observed**: the agent has 11 calls left for render control; `getUsage` failed because hosted agent tokens have no `account:usage` permission, so cost reporting relies on `getBalance` before and after. A run that extracted a review frame, called the vision model (`generateText`, returned `pass:false`) and had to stop used 11 calls; repairing the shot and re-rendering needs 2 more and re-reviewing 2 more, so a repair round cannot fit in the 16-call budget together with the mandatory checks.
- **Also observed**: with instructions that did not say REQUIRED, the agent skipped the frame extraction and vision call and still wrote "vision verdict: passed". After making both steps REQUIRED, the next run called them, but it passed the title-card image instead of a film frame to the reviewer and delivered the MP4 with the failing verdict noted openly.
- **Suggested fix**: raise the MCP call cap to at least 24 for code agents, grant hosted agents read-only `account:usage` (or document that only `getBalance` works), and allow `runFfmpeg` to return a frame image for review in the same call as the render.
