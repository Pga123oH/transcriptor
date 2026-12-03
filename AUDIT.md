# AUDIT.md — how the code works, and where to look hard

This file is for a reviewer (human, Claude, GPT, …) auditing this repo. It explains the code path by path, lists every **workaround, heuristic and known weakness** on purpose, and says what was and was not tested. `CLAUDE.md` is the short project guide; this is the long one.

State as of Dec 2026 (post-audit fixes on `fix/audit-pipeline-and-perf`). All line numbers are approximate; search by function name.

---

## 1. What the app is

A single static page (`index.html` + `app.js` + `style.css`, no build step, no backend) hosted on GitHub Pages. The user picks a long audio file (up to ~2 h); the browser cuts it into chunks with ffmpeg.wasm and sends each chunk to **OpenRouter** with the user's own API key, then stitches the text back together. A second tab ("Comparison") sends one short snippet to several models and benchmarks them.

Trust boundaries:

| Data | Where it goes |
|---|---|
| Audio file | Stays in the browser (ffmpeg.wasm), chunks are sent only to `openrouter.ai` |
| API key | `localStorage` (`transcriptor:apiKey`), sent only as `Authorization: Bearer` to `openrouter.ai` |
| Transcript / benchmark report | `localStorage` + user downloads; never uploaded anywhere |
| Model list | Fetched (unauthenticated) from `openrouter.ai/api/v1/models` |

---

## 2. Code map (`app.js`)

| Area | Functions | Notes |
|---|---|---|
| Constants & model catalog | `DEFAULT_MODEL`, `KNOWN_STT`, `KNOWN_CHAT_AUDIO`, `COMPARE_DEFAULT`, `isSttModel`, `LANG_CODES` | Hard-coded fallbacks; pruned and refreshed from live list at startup |
| Storage | `store`, `readSettings`, `saveSettings`, `loadSettings` | `store` swallows all localStorage errors; settings carry `v` for migrations |
| ffmpeg | `getFFmpeg`, `killFFmpeg`, `withFFmpeg`, `execWithLog`, `attachInput`, `run`, `parseDuration`, `safeDelete` | Single shared ffmpeg instance with serialized execs and isolated logs |
| Chunking | `planChunks`, `prepareAudio`, `chunkSeconds`, `splitChunk` | |
| API | `postJSON`, `parseRetryAfter`, `callOpenRouter`, `callChat`, `callTranscription`, `transcribeChunk`, `buildPrompt`, `cleanModelText`, `combineSignals`, `HttpError` | |
| Quality guards | `findLoop`, `collapseLoops`, `trimOverlap`, `buildTranscript` | Heuristics, see §5 |
| Job control | `start`, `workerLoop`, `cancel`, `render`, `persist`, wake lock helpers | |
| Comparison tab | `runComparison`, `cmpCard`, `renderRanking`, `buildReport`, `saveLastReport`, … | |
| UI glue | `refreshModelUI`, `fillModelSelect`, `syncModelSelect`, `showTab`, `saveFile` | |

`window.__transcriber` exposes `trimOverlap`, `planChunks`, `findLoop`, `collapseLoops`, `parseDuration`, `parseMmSs`, and `isSttModel` for tests.

---

## 3. Main pipeline, step by step

1. **`start()`** reads settings, creates `job = {chunks, settings, abort, …}`, starts a wake lock and an elapsed-time timer, then runs `prepareAudio` (producer) and `workerLoop × concurrency` (consumers) **at the same time**.
2. **`getFFmpeg()`** loads `vendor/core/ffmpeg-core.{js,wasm}` (single-threaded build, ~31 MB) once per page, deduplicating concurrent calls.
3. **`attachInput()`** mounts the `File` with `WORKERFS` (checking the boolean return value; no copy into wasm memory). If mounting fails it **falls back to `writeFile`**, which copies the whole file into wasm memory.
4. **Duration:** runs `ffmpeg -i <file>` via `execWithLog` and regex-parses `Duration:` from the isolated log (`parseDuration`). If missing, converts the whole file to CBR MP3 once, probes that MP3 (falling back to file-size estimate only if still missing), and cuts chunks with `-c copy`.
5. **`planChunks()`**: default 5-min chunks; chunk *i>0* starts `OVERLAP_SEC` (5 s) early; a tail < 30 s is merged into the previous chunk. `nominal` = timestamp shown, `start/end` = real cut points. Test mode keeps only `ceil(n/5)` chunks.
6. For each planned chunk (iterating a snapshot so `splitChunk` splices never re-visit a chunk), ffmpeg cuts + encodes to **mono 16 kHz CBR MP3** (32/48 kbps) (or `-c copy` if already encoded), reads the bytes into `chunk.audio`, marks it `ready`, and wakes the workers. Completed chunks free `chunk.audio = null`.
7. **`workerLoop()`** picks the next `ready` chunk → `transcribeChunk()`:
   - retries up to 3× with exponential backoff (+ capped `Retry-After`) on 408/429/5xx/network/body-read timeout/empty;
   - 400/401/402/404/413 fail at once with a hint.
8. **Routing (`callOpenRouter`)**:
   - `isSttModel(id)` true → **`callTranscription`**: `POST /api/v1/audio/transcriptions` with `{model, input_audio:{data,format:"mp3"}, language?, prompt?}`; validates `typeof (json.text ?? json.transcript) === "string"` and retries if malformed.
   - else → **`callChat`**: `POST /api/v1/chat/completions` with the text prompt from `buildPrompt` + an `input_audio` part; `max_tokens = 4000 + 1500 × minutes`; reads `choices[0].message.content`, detects truncation from `finish_reason`.
9. **Loop guard**: if `findLoop` fires or output was truncated and the chunk is > 60 s (up to `MAX_SPLIT_DEPTH = 4`), `splitChunk` copies `c.audio.slice()`, cuts the MP3 in half (with overlap, `-c copy`), replaces it in `job.chunks` with two `ready` pieces, and wakes the workers. At ≤ 60 s, `collapseLoops` keeps one copy and inserts a note.
10. **`buildTranscript()`** joins done chunks in order with `[hh:mm:ss]` markers, calling `trimOverlap(prev, next)` to drop words duplicated by the 5 s overlap. Failed chunks appear as `[Chunk n failed: …]`.
11. **`persist()`** saves the transcript to `localStorage` only when the text actually changes; it is restored on reload (but retry is impossible then — audio is gone).

Comparison tab (`runComparison`): cut one snippet (`-ss start -t len`), then send the same bytes to each ticked model with up to 3 in flight (or 1 with "one at a time"), collecting telemetry from `postJSON` (`waitMs`, `readMs`, `uploadBytes`) and `transcribeChunk` (`totalMs`, `attempts`, `retryWaitMs`).

---

## 4. Workarounds (deliberate, but worth checking)

| # | Workaround | Why | Risk to audit |
|---|---|---|---|
| W1 | **Single-threaded ffmpeg core** | GitHub Pages can't send COOP/COEP headers needed for `SharedArrayBuffer` | Slower; don't "upgrade" to `core-mt` |
| W2 | **Vendored ffmpeg files** in `vendor/` | Loading `@ffmpeg/ffmpeg` from a CDN breaks its module worker (cross-origin) | Pinned versions; never patched — re-copy from npm to upgrade |
| W3 | **WORKERFS → `writeFile` fallback** | Some browsers/files fail to mount | Fallback copies the full file into wasm memory → OOM on phones for big files |
| W4 | **Duration from ffmpeg log regex** | Simple probe without creating temp files (though `vendor/ffmpeg` also ships `ffprobe`) | Uses `execWithLog` (isolated per-call log sink, fixing the old 400-line ring-buffer slice bug); if header has no duration, converts once to `/full.mp3`, probes it, and cuts chunks with `-c copy` |
| W5 | **Worker wake-up = single `job.wake` slot + 500 ms timeout** | Simple producer/consumer without a queue class | Two workers overwrite `job.wake`; the 500 ms poll covers it but is busy-ish waiting |
| W6 | **One shared ffmpeg instance** serialized by `withFFmpeg` / `execWithLog` | Avoid loading 31 MB twice | `getFFmpeg` deduplicates concurrent loads; `execWithLog` isolates logs per command; `prepareAudio` iterates a snapshot of planned chunks so `splitChunk` splicing `job.chunks` never re-visits a chunk |
| W7 | **Cancel = `ffmpeg.terminate()`** | ffmpeg.wasm `exec` can't be interrupted | Both `cancel()` and `cmpCancel` terminate whenever `ffmpegBusy > 0` (prepare, split, or Comparison); ffmpeg reloads (~31 MB from cache) on next run |
| W8 | **`toBase64` native `Uint8Array.prototype.toBase64()` + 32 KB fallback, cached per chunk** | Avoid call-stack limits and repeated encoding across retries / Comparison models | ~33 % JSON size overhead on chat & STT (STT could optionally use `multipart/form-data` up to 25 MB); completed chunks free `c.audio = null` |
| W9 | **No `temperature` override; `max_tokens` cap** | `temperature: 0` made Gemini loop more; cap limits runaway loops' cost | Reasoning/"thinking" tokens count toward `max_tokens` on some models and can truncate output |
| W10 | **`prompt` (hint) sent to `/^openai\/|whisper|alibaba|qwen|assemblyai/i` excluding `diarize`** | Matches OpenRouter's documented STT `prompt` forwarding (and excludes `gpt-4o-transcribe-diarize`, which rejects `prompt`) | Regex allow-list; providers outside it ignore `prompt` or use `keyterms` |
| W11 | **`isSttModel` falls back to a name regex** (`transcribe|whisper|scribe|deepgram|nova-\d|parakeet|chirp|asr|stt`) | Live model list might not load | A chat model with one of those words in its id would be misrouted |
| W12 | **`cleanModelText` strips code fences and a one-line preface** ("Here is the transcript:", "Berikut…:") | Chat models add chatter | Could, rarely, strip a real first line that matches the pattern |
| W13 | **Settings migration via `v`** (v<2 drops old `chunkMin`/`concurrency`; v<3 migrates retired `google/gemini-2.5-flash`/`2.5-pro` to `google/gemini-3.5-flash-lite`) | Defaults changed after loop fix and Dec 2026 Gemini 2.5 retirement | Must bump `v` again whenever defaults change |

---

## 5. Heuristics that can be wrong

- **`findLoop(text)`** — flags a phrase of 1–40 words repeated back-to-back ≥ 4–10 times covering ≥ 25 words (zero-allocation inner loop). **Still misses near-repeats** (e.g. Nemotron's "Tadi, otot… atap ya" with varying fillers in the real benchmark). False positives are possible on genuinely repetitive speech (chants, counting).
- **`trimOverlap(prev, next)`** — scans a bounded 2,500-char tail/head window and finds the longest run (≥ 3 normalized words, up to 40) where the tail of `prev` equals the head of `next`, allowing up to 3–4 cut-off words on each side; drops that from `next`. If the two chunks transcribe the overlap differently, nothing is trimmed (a few duplicated words). A coincidental 3-word match could trim real text (unlikely but possible).
- **Truncation** is detected only from `finish_reason`/`native_finish_reason` containing `length|max_tokens`; providers that don't report it slip through.
- **Speaker labels** are per-chunk; "Speaker 1" in chunk 3 is not guaranteed to be "Speaker 1" in chunk 4. Disabled in Comparison so chat models aren't skewed against STT models.
- **Telemetry**: `waitMs` = send → response headers = upload + queue + processing (can't be separated with `fetch`). With 3 parallel requests the uploads share bandwidth, so use "One model at a time" for fair numbers. `realtime = snippetSeconds / totalMs` where snippet length is estimated from MP3 size at 32 kbps.
- **Cost** is shown only when OpenRouter returns `usage.cost`.

---

## 6. Security notes

- API key is stored **in plain text in `localStorage`**. Any XSS on the origin would expose it. Mitigations inside this repo: no third-party scripts, model names/IDs/transcripts are inserted with `textContent`/`new Option` (the few `innerHTML` writes use static strings only). Auditors should re-check every `innerHTML` (`grep -n innerHTML app.js`).
- **GitHub Pages shared-origin caveat:** all repositories published under `https://pga123oh.github.io/*` share the **same browser origin and `localStorage`**. An XSS vulnerability or untrusted third-party script in *any* sibling repo on `pga123oh.github.io` could read `localStorage["transcriptor:apiKey"]`.
- The site is public (GitHub Pages), but nothing secret is in the repo; the key only exists in each visitor's browser.
- `<meta name="referrer" content="no-referrer">` is set.

---

## 7. What has been tested, and how

- **Committed Playwright test suite** in `tests/test_transcriptor.py` (`python3 -m unittest discover -s tests -v`). Serves the folder locally, intercepts `https://openrouter.ai/**` with `page.route`, and generates WAV fixtures with Python's built-in `wave` module (no system ffmpeg needed). Covers:
  1. Unit cases for `planChunks`, `findLoop`/`collapseLoops` (including 18-word sentence loops), `trimOverlap` (including >2,500-char chunks), `parseMmSs`, `parseDuration`.
  2. Settings `v: 3` migration off retired `google/gemini-2.5-flash` and live model list pruning.
  3. 16-word loop auto-split while `prepareAudio` is still encoding (verifying zero duplicate chunks and reload persistence).
  4. STT malformed HTTP 200 retry, `prompt` forwarding allowlist (excluding `diarize`), and 401 → "Retry failed chunks".
  5. Repeated multi-run duration parsing (isolated per-exec logs) and headerless WAV fallback (`-c copy`).
  6. Comparison telemetry, no speaker-label leak, Markdown table newline/pipe sanitization, "Use this model", and Cancel during Comparison.
- **Not tested against the live OpenRouter API in automated tests.** The user previously ran real comparisons with Gemini 2.5 Flash, Scribe v2, Scribe v2 Medical and Nemotron 3.5. **Still untested against live API:** Gemini 3.5 Flash Lite default, GPT Transcribe, Whisper, Voxtral, Deepgram, MAI, and the `prompt` hint.
- Not tested on real iOS Safari / low-memory Android.

---

## 8. Known open issues / TODO

- `findLoop` near-repeat detection (see §5).
- Restored transcript after reload can't retry failed chunks (audio not persisted).
- `vendor/util/` is shipped in `_site/` by `pages.yml` but is unused by `app.js` (4.9 KB).
- STT endpoint could use `multipart/form-data` (up to 25 MB) instead of Base64 JSON to save ~33% upload size.
- Deployment runs from branch `claude/audio-transcriber-app-2f9fwr` (no `main` yet).

---

## 9. How to audit quickly

```sh
python3 -m unittest discover -s tests -v          # run the Playwright suite
python3 -m http.server 8765                       # serve the folder manually
grep -n "innerHTML\|localStorage\|fetch(" app.js  # security-relevant spots
```

Start with §4 and §5; most real-world issues will be in the heuristics (near-repeat loops, overlap trimming) and mobile memory limits (W3, W8).
