# KinoProof

[![Made with pollinations.ai](https://raw.githubusercontent.com/pollinations/pollinations/main/packages/ui/src/brand/badge-made-with.svg)](https://pollinations.ai/?ref=badge)

A proof-gated video director that turns one prompt into one finished MP4.

**Plan → generate → edit in code → look at frames (vision) → repair → deliver.**

Built for Pollinations quest [#22497](https://github.com/pollinations/pollinations/issues/22497) (Video Director) by [GekkeTovie](https://github.com/GekkeTovie).

## What it does

1. **Plan** — a text model writes a cut list: title, shared style, per-shot narration, image prompt, caption and duration (`plan.json`).
2. **Generate** — Pollinations generates each shot image (`microsoft/mai-image-2.7`) and each narration line (`openai/tts-1`, voice `nova`). Both use quest credit.
3. **Edit in code** — FFmpeg composites every shot: Ken Burns zoom, title and caption bands drawn with `drawtext`, fades, narration delay and EBU R128 loudness normalisation (-16 LUFS), then the concat demuxer joins the shots into H.264/AAC 1280x720 at 30 fps. Every command line is written to `render/log.txt`.
4. **Look** — one frame per shot is extracted from the rendered file and sent to a vision model (`openai/gpt-5.4-mini`) with strict JSON output: subject match, text inside the artwork, blank or broken frames, caption legibility, continuity.
5. **Repair** — a failed check regenerates the flagged shot with the reviewer's revised prompt, re-renders and reviews again. The log keeps the problem, the old prompt and the new prompt. The loop stops at `--max-repairs` and delivers with open warnings written down.
6. **Deliver** — `ffprobe` confirms the container, codecs, resolution and audio; the MP4 is uploaded to media.pollinations.ai; the real cost comes from the account balance and usage records (`result.json`).

**Optional paid path**: `--clip-shot s2` replaces one shot with a generated video clip (`alibaba/wan-2.2-fast`, about $0.01 per second, fixed 5 s). Video clips and music are paid-only; `--estimate-clip` prints the price without buying. With zero paid credit the pipeline logs that the clip is skipped.

## Install the skill bundle

```bash
npx skills add GekkeTovie/kinoproof
```

This installs `kinoproof` and the unchanged upstream skills below into your coding agent.

## Run the local pipeline

Requirements: Python 3.10+, FFmpeg and ffprobe 6.1+ on `PATH`, and `POLLINATIONS_API_KEY` in the environment. No Python packages are needed (standard library only).

```bash
export POLLINATIONS_API_KEY=...            # never commit or log it
python skills/kinoproof/scripts/kinoproof.py \
  --prompt "A 15-second narrated mini-documentary that explains how a lighthouse guides ships through fog at night." \
  --out my-run --shots 3 --seed 71
```

Useful flags: `--plan plan.json` (reuse an edited plan), `--shots`, `--title`, `--voice`, `--image-model`, `--max-repairs 2`, `--max-cost 0.50` (hard cost stop), `--skip-upload`, `--estimate-clip`, `--clip-shot s2`.

## KinoProof Studio (live GUI and public viewer)

**Live public studio:** <https://kinoproof.vercel.app/studio> · **Live read-only gallery and viewer:** <https://kinoproof.vercel.app>

KinoProof Studio is a director's room in the browser. Write a brief, pick shots, voice, seed, repairs and a hard cost limit, then watch the run: a live storyboard whose cards fill in as images arrive, the Plan → Generate → Edit → Look → Repair → Deliver phase bar with timings, the vision review with pass/fail checks and the repair prompt changes, the director log, the cost meter, and the final cut with ffprobe specs. Every run gets a public read-only viewer link that works without an account. A finished cut can be edited on the cut sheet (title, captions, narration, seconds, image prompt) and re-rendered as a new version while the old version stays; an approved run can be published to the S3-backed gallery on the NUC in one click, without a GitHub token. The public studio enforces one active run per visitor, a bounded persistent queue, per-account daily run and cost quota, IP rate limits, hard `--max-cost` stops, stop button and retention pruning. The studio is stdlib-only Python plus an SSE event stream (`events.jsonl` per run) and a small static frontend; sign-in uses Pollinations OAuth 2.1 + PKCE, so no API key is ever typed into or sent by the browser.

```bash
python studio/server.py --port 8787   # requires FFmpeg on PATH, or FFMPEG_BIN/FFPROBE_BIN
```

See [`docs/studio.md`](docs/studio.md) for the OAuth flow, event contract, SSE choice, security model and Vercel setup. The long FFmpeg director runs locally or on a VPS; the Vercel site hosts the read-only gallery, replays and viewer pages, loaded from `web/` with `vercel.json`.

## Use the hosted Pollinations code agent

`agent.ts` is a self-contained code agent for Pollinations. It uses the hosted MCP servers `pollinations`, `ffmpeg`, `visuals` and `computer`:

- **pollinations**: `generateImage` (shots), `generateAudio` (narration), `generateText` (vision review) and `getBalance` (cost; hosted agent tokens cannot use `getUsage`).
- **ffmpeg**: `runFfmpeg` (title card + shots + narration into one MP4, then review frames) and `probeMedia` (delivery check).
- **visuals**: `renderTable` (title card PNG).
- **computer**: `bash` (stores the cut plan in `/workspace/kinoproof/cutplan.json`).

Register it (keep it private; the Pollinations team makes approved entries public):

```bash
npx @pollinations/cli agents create --config code-agent.json
curl https://gen.pollinations.ai/v1/chat/completions \
  -H "Authorization: Bearer $POLLINATIONS_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"community/GekkeTovie/kinoproof","messages":[{"role":"user","content":"A 12-second clip about a fox crossing a snowy forest at dawn"}]}'
```

A clean prompt-only hosted run is logged in [`docs/hosted-run-2026-12-20-paper-boat.md`](docs/hosted-run-2026-12-20-paper-boat.md). To try KinoProof without the hosted agent, sign in at the live studio with Pollinations; the run is charged to your own account and capped by the studio limits.

## Proof: three finished videos

All three videos were generated end to end with quest credit (paid credit: 0). The first two ran on the local pipeline on 2026-12-19; Dawn Crossing was run live from KinoProof Studio and published to the gallery. Each folder holds the prompt, `plan.json`, generated media, `render/log.txt`, review frames, every review verdict, `director.log`, `final.mp4` and `result.json`.

| Run | Prompt | Video | Length | Cost (credits) | Repairs |
| --- | --- | --- | --- | --- | --- |
| [run-01-lighthouse](examples/run-01-lighthouse) | A 15-second narrated mini-documentary that explains how a lighthouse guides ships through fog at night. | [final.mp4](examples/run-01-lighthouse/final.mp4) · media link in `result.json` | 23.0 s | $0.0606 | 2: reviewer found shot 3 missed the chart-matching and foghorn beat; shot 3 was regenerated twice and passed review round 3 |
| [run-02-sunset](examples/run-02-sunset) | A 15-second narrated explainer for curious kids: why the sky turns orange and red at sunset. | [final.mp4](examples/run-02-sunset/final.mp4) · media link in `result.json` | 19.5 s | $0.0018 final pass (plus $0.0875 for the earlier attempt) | 0 in the final run; an earlier attempt hit a 503 from `mai-image-2.7`, fell back to `flux.1-schnell`, and the reviewer flagged shot 1; the repair-loop gap it exposed was fixed and the run repeated |
| [run-03-dawn-crossing](examples/run-03-dawn-crossing) | A 12-second narrated clip about a paper boat crossing a rain puddle at dawn. | [final.mp4](examples/run-03-dawn-crossing/final.mp4) · [viewer](https://kinoproof.vercel.app/v/WERB0r4EJobWlbFJVctS0PSjNx-DOu8w) | 12.65 s | $0.0831 | 0; run live from KinoProof Studio, vision review passed round 1, published to the gallery |

### Showcase: Why Sunsets Glow (run-02-sunset)

[![Contact sheet of Why Sunsets Glow](https://raw.githubusercontent.com/GekkeTovie/kinoproof/main/examples/run-02-sunset/frames/contact-sheet.jpg)](examples/run-02-sunset/final.mp4)

[Watch final.mp4](examples/run-02-sunset/final.mp4) · [Public viewer](https://kinoproof.vercel.app/v/a_AaKnuFuvpXmS1-l0fIeZc0) · [Gallery](https://kinoproof.vercel.app/runs)

### Showcase: Dawn Crossing (run-03-dawn-crossing)

[![Contact sheet of Dawn Crossing](https://raw.githubusercontent.com/GekkeTovie/kinoproof/main/examples/run-03-dawn-crossing/frames/contact-sheet.jpg)](examples/run-03-dawn-crossing/final.mp4)

[Watch final.mp4](examples/run-03-dawn-crossing/final.mp4) · [Public viewer](https://kinoproof.vercel.app/v/WERB0r4EJobWlbFJVctS0PSjNx-DOu8w) · [Gallery](https://kinoproof.vercel.app/runs)

The media.pollinations.ai links in `result.json` are unlisted and expire after 30 days; the MP4 files in this repository are the permanent copies. Total quest credit spent while building and running all three videos, including the earlier failed attempts: about $0.24 (daily usage history on the account).

## Upstream skills (unchanged, credited)

| Skill(s) | Source | Licence |
| --- | --- | --- |
| `polli` | [Pollinations agent skills](https://gen.pollinations.ai/.well-known/agent-skills/polli/SKILL.md) (pollinations/pollinations) | MIT |
| `ffmpeg-skill` | [kajisho5/ffmpeg-skill](https://github.com/kajisho5/ffmpeg-skill) | MIT |
| `hyperframes`, `hyperframes-cli`, `media-use` | [heygen-com/hyperframes](https://github.com/heygen-com/hyperframes) | Apache-2.0 |
| `manim-composer`, `manimce-best-practices`, `manimgl-best-practices` | [adithya-s-k/manim_skill](https://github.com/adithya-s-k/manim_skill) | MIT |

Skill files are copied verbatim into `skills/`. For FFmpeg skill and HyperFrames the non-skill repository content (website, demos, tests, evals) is left out; no skill file is changed. Licence texts and credits are in [`third_party_licenses/`](third_party_licenses). Remotion is not used or bundled.

## Design notes

- **Not a wrapper around an existing video app.** The composer is code: motions, overlays, loudness and joins are explicit FFmpeg filter graphs generated per shot and logged.
- **Proof gate.** A video only passes when a vision model confirms the rendered frames, not the source images. Repairs happen on the rendered artifact.
- **Cost visibility.** Balance before and after, plus per-request usage rows, are stored in `result.json`.
- **Secrets.** The key comes from `POLLINATIONS_API_KEY` only. Logs, examples and commits contain no key.

## Problems found on the Pollinations platform

See [`docs/problems-report.md`](docs/problems-report.md) and the linked issue on pollinations/pollinations.

## Licence

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 GekkeTovie.
