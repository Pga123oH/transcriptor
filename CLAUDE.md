# CLAUDE.md

Guidance for Claude (and humans) working on this repository.

## What this is

**Audio Transcriber**: a single-page, fully client-side web app. You give it a long voice note (up to ~2 hours) and it returns a full transcript, using the user's own OpenRouter API key. Mainly used on a phone browser, sometimes on desktop. Personal use only.

Live site: https://pga123oh.github.io/transcriptor/ (GitHub Pages).

There is **no backend**. Audio is processed in the browser with ffmpeg.wasm and sent directly to OpenRouter. Nothing is uploaded to GitHub or anywhere else.

## Files

| Path | Purpose |
|---|---|
| `index.html` | The whole UI: API key, file picker, language/model, settings, progress, transcript |
| `app.js` | All logic (ES module, no build step) |
| `style.css` | Mobile-first styles, light/dark via `prefers-color-scheme` |
| `vendor/ffmpeg/`, `vendor/util/` | `@ffmpeg/ffmpeg@0.12.15` / `@ffmpeg/util@0.12.2` ESM files, copied verbatim from npm |
| `vendor/core/` | `@ffmpeg/core@0.12.10` **single-threaded** ESM build (`ffmpeg-core.js` + 31 MB `.wasm`) |
| `.github/workflows/pages.yml` | Deploys the static files to GitHub Pages on push |
| `.nojekyll` | Stops Pages from running Jekyll |
| `README.md` | User-facing docs, including the research behind the chunk length |

There is no `package.json`, bundler or framework, and that's intentional: the site is plain files served as-is. Don't edit the files in `vendor/`. To upgrade, re-copy them from the npm packages' `dist/esm/` folders.

## Pipeline (app.js)

1. **Load ffmpeg** (`getFFmpeg`). This uses the single-threaded core because GitHub Pages can't send the COOP/COEP headers that the multi-threaded core (SharedArrayBuffer) needs. Don't switch to `@ffmpeg/core-mt`.
2. **Attach input** (`attachInput`). It mounts the File via WORKERFS (no copy into wasm memory) and falls back to `writeFile`.
3. **Duration**: it runs `ffmpeg -i` via `execWithLog` (isolated per-call log sink, serialized via `withFFmpeg`) and parses `Duration:` from the log. If the header has no duration, it converts the whole file to CBR mp3 once, probes that mp3, and cuts chunks with `-c copy` (no second re-encode).
4. **Plan chunks** (`planChunks`):
   - Default length is 5 min.
   - Each chunk after the first starts `OVERLAP_SEC` (5 s) early.
   - A final piece shorter than 30 s is merged into the previous chunk.
   - `nominal` is the timestamp shown in the transcript; `start`/`end` are the actual cut points.
5. **Encode each chunk** to mono, 16 kHz, 32/48 kbps CBR MP3 (`prepareAudio`, iterating a snapshot of planned chunks so concurrent `splitChunk` splices never re-visit a chunk). That's about 1.2 MB per 5 minutes. Chunks are produced one by one, and transcription starts as soon as chunk 1 is ready. Completed chunks free `c.audio = null`.
6. **Transcribe** (`workerLoop` → `transcribeChunk` → `callOpenRouter`). There are two kinds of model:
   - **Chat models with audio input** (Gemini, `callChat`): POST `/api/v1/chat/completions` with a prompt part plus `{type:"input_audio", input_audio:{data:<base64>, format:"mp3"}}`.
   - **Speech-to-text models** (Nemotron, Scribe, Whisper, Deepgram, Voxtral, GPT transcribe…, `callTranscription`): POST `/api/v1/audio/transcriptions` with `{model, input_audio:{data, format:"mp3"}, language?:"id", prompt?}` and validates `typeof (json.text ?? json.transcript) === "string"`. Speaker labels are ignored. `language` is an ISO-639-1 code from `LANG_CODES` (omitted for unknown/mixed). Optional `prompt` (vocabulary hint) is sent for OpenRouter-supported families (`/^openai\/|whisper|alibaba|qwen|assemblyai/i`, excluding `diarize` models).
   - `isSttModel(id)` picks the route. It checks `sttIds`, which starts as `KNOWN_STT` and is refreshed from OpenRouter's live `?output_modalities=transcription` list at startup, then falls back to a name regex.
   - Both routes share `postJSON` (including retrying network/timeout errors during `res.text()` body reads) and return `usage.cost` when the API sends it.
   - Runs 2 chunks in parallel by default (setting: 1 or 2).
   - Retries up to 3 times with exponential backoff on 408/429/5xx/network errors/empty replies. It honours `Retry-After` (capped at 2 min).
   - 400/401/402/404/413 fail immediately with a hint.
7. **Loop guard**:
   - Gemini sometimes repeats one phrase until it hits the output limit. `findLoop` detects back-to-back repeated n-grams (1–40 words, zero-allocation inner loop).
   - If a loop is found, or the output was truncated, and the chunk is longer than 60 s (up to `MAX_SPLIT_DEPTH = 4`), `splitChunk` copies `c.audio.slice()` (so `writeFile`'s buffer transfer never detaches `c.audio`), cuts it in half with overlap, and both halves are redone.
   - At ≤60 s (or max split depth), `collapseLoops` keeps one copy and adds a note.
   - `max_tokens` is capped per chunk.
   - Don't set `temperature: 0`, because it makes Gemini loop more.
8. **Stitch** (`buildTranscript` + `trimOverlap`). Words that repeat from the 5 s overlap are removed by matching the tail of the previous chunk against the head of the next (bounded to a 2,500-char window on each side). A `[hh:mm:ss]` marker goes at each chunk (optional).

## Features to keep working

- **Comparison tab** (`runComparison`):
  - Cuts one snippet with ffmpeg (default 2 min; start time and 1/2/3 min are settable) and sends the shared Base64 payload to every ticked model, 3 at a time (speaker labels are disabled in Comparison so chat models aren't skewed against STT).
  - Shows one card per model with time, word count, cost, loop warning, Copy, and "Use this model" (copies the model ID to the Transcribe tab).
  - Has an audio player for the snippet.
  - **Speed telemetry**: `postJSON` times each request. `waitMs` is send → response headers (upload + processing), `readMs` is the body download, and `uploadBytes` is the payload size. `transcribeChunk` adds `totalMs` (including retries), `attempts` and `retryWaitMs` as `r.telemetry`. Each card shows these, plus realtime factor, provider, and output/thinking tokens. A "Speed ranking" table sorts the models by total time, and "Copy report" / "Download .md" / "Download .txt" give a Markdown report (`buildReport`): file name, snippet, hint (if set), a sanitized table and every transcript. The latest report is saved to `transcriptor:lastReport` after each successful model finishes (without clobbering a prior good report if every model fails), and a "Last benchmark" line in the Comparison card can download or copy it after a reload. Downloads go through `saveFile`. "One model at a time" runs the requests one after another for fairer timing.
  - The main Transcribe run shows elapsed time while it runs, and a summary at the end: total time, realtime factor, and average seconds per chunk. Each chunk chip's tooltip shows its own time.
  - Ticked models and models added by hand are saved in `transcriptor:compareModels`. The defaults are in `COMPARE_DEFAULT`.
  - The model catalog (`catalog`) feeds both the Model dropdown/datalist and this checklist.
- **Multi-file stitching** (`pickedFiles`, `renderFileList`, `stitchFiles`): the file input accepts several files. Each new batch is natural-sorted by name (so WhatsApp `PTT-…-WA0002` comes before `WA0010`), then appended to the list, which can be reordered (↑/↓) or trimmed (✕). Once a run has used the list, the next pick starts a new one. With 2+ files, `stitchFiles` encodes each to mono 16 kHz CBR MP3 (`-write_xing 0`), joins them with the concat demuxer (`-c copy`) into `/full.mp3`, and the normal chunk pipeline runs on that as if already encoded. `job.fileStarts` records where each file begins, and `buildTranscript` adds a "Files (start time in this transcript)" header. The Comparison tab falls back to the first picked file.
- **Test model (1/5)** only processes the first `ceil(n/5)` chunks (10 → 2, 11 → 3).
- **Retry failed chunks** re-sends only failed chunks. Their audio is kept in memory (completed chunks free theirs), so ffmpeg doesn't run again.
- **Cancel** aborts fetches and terminates ffmpeg whenever an exec is active (prepare, split, or Comparison), reloading next time.
- **Persistence (localStorage)**: all access goes through the `store` helper, which never throws.
  - `transcriptor:apiKey` holds the API key.
  - `transcriptor:settings` holds the settings, with a `v` field (currently `v: 3`, migrating retired `google/gemini-2.5-flash`/`2.5-pro` to `google/gemini-3.5-flash-lite`). Bump it and migrate in `loadSettings` when defaults change.
  - `transcriptor:last` holds the last transcript (written only when the text actually changes), restored after a reload.
- **Mobile**:
  - A screen wake lock is held while running (re-acquired on `visibilitychange` for both Transcribe and Comparison).
  - `beforeunload` warns while a job or comparison is running.
  - Memory errors are turned into a "use a desktop browser" message (`friendlyError`).
- **Model list**: suggestions are fetched from `https://openrouter.ai/api/v1/models` and `?output_modalities=transcription`, refreshing `catalog` (pruning stale hardcoded models while preserving user-added models). The main tab shows them in a grouped dropdown (`#modelSelect`: transcription models, then chat models). Its "Other (type a model ID)…" option shows the `#model` text input. `#model` always holds the chosen ID; call `syncModelSelect()` after setting it in code.

## Constraints and decisions

- **Static only**, and it must work on GitHub Pages: no server code, no custom headers, no build step.
- **The API key** stays in localStorage and is only sent to openrouter.ai. Never log it, and never send it or the audio anywhere else. Note: all repos hosted under the same GitHub Pages account (`https://pga123oh.github.io/*`) share one origin and therefore the same `localStorage`.
- **Chunk length**:
  - Gemini allows ~9.5 h of audio per request, and inline requests were 20 MB (later 100 MB).
  - `gpt-4o-transcribe` caps a file at 25 minutes.
  - The real limit is **output tokens** (some models stop at ~8k) and looping on long or noisy audio. Keep the default at 5 minutes. See README for sources.
- **Prompt** (`buildPrompt`): strict verbatim transcription in the chosen language, with no summarising or translating, and only the transcript in the output. There's an optional speaker-label line and topic/vocabulary hint. Default language: Indonesian. Default model: `google/gemini-3.5-flash-lite` (editable).
- **UI**: single page, mobile-first, 44 px touch targets, a 16 px side gutter, and no horizontal scroll at 390 px wide.

## Running and testing locally

```sh
python3 -m http.server 8765   # then open http://localhost:8765/
```

It must be served over HTTP, not `file://`, because module workers and wasm need it.

Run the committed Playwright test suite (fakes all `https://openrouter.ai/**` endpoints with `page.route` and generates WAV fixtures with Python's built-in `wave` module):

```sh
python3 -m unittest discover -s tests -v
```

`window.__transcriber` exposes `trimOverlap`, `planChunks`, `findLoop`, `collapseLoops`, `parseDuration`, `parseMmSs`, and `isSttModel` for unit checks in `page.evaluate`.

Reference numbers: a 2 h, 59 MB m4a splits into 24 chunks in about 35 s in desktop headless Chromium, at about 1.6 MB base64 per request.

## Deployment

A push to `main` or `claude/audio-transcriber-app-2f9fwr` runs `.github/workflows/pages.yml`, which copies `index.html app.js style.css vendor .nojekyll` into `_site` and deploys it. **If you add a new top-level file the page needs, add it to the `cp` line in the workflow.** The repo is public, and Pages source is set to "GitHub Actions". GitHub Pages may cache the old version for ~10 minutes after a deploy.
