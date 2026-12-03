# AUDIT.md — how the code works, and where to look hard

This file is for a reviewer (human, Claude, GPT, …) auditing this repo. It explains the code path by path, lists every **workaround, heuristic and known weakness** on purpose, and says what was and was not tested. `CLAUDE.md` is the short project guide; this is the long one.

State as of commit `8154e25` (Dec 2026). All line numbers are approximate; search by function name.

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
| Constants & model catalog | `KNOWN_STT`, `KNOWN_CHAT_AUDIO`, `COMPARE_DEFAULT`, `isSttModel`, `LANG_CODES` | Hard-coded fallbacks; live list merged at startup |
| Storage | `store`, `readSettings`, `saveSettings`, `loadSettings` | `store` swallows all localStorage errors; settings carry `v` for migrations |
| ffmpeg | `getFFmpeg`, `killFFmpeg`, `attachInput`, `run`, `parseDuration`, `safeDelete` | Single shared ffmpeg instance |
| Chunking | `planChunks`, `prepareAudio`, `chunkSeconds`, `splitChunk` | |
| API | `postJSON`, `callOpenRouter`, `callChat`, `callTranscription`, `transcribeChunk`, `buildPrompt`, `cleanModelText`, `combineSignals`, `HttpError` | |
| Quality guards | `findLoop`, `collapseLoops`, `trimOverlap`, `buildTranscript` | Heuristics, see §5 |
| Job control | `start`, `workerLoop`, `cancel`, `render`, `persist`, wake lock helpers | |
| Comparison tab | `runComparison`, `cmpCard`, `renderRanking`, `buildReport`, `saveLastReport`, … | |
| UI glue | `refreshModelUI`, `fillModelSelect`, `syncModelSelect`, `showTab`, `saveFile` | |

`window.__transcriber` exposes `trimOverlap`, `planChunks`, `findLoop`, `collapseLoops` for tests.

---

## 3. Main pipeline, step by step

1. **`start()`** reads settings, creates `job = {chunks, settings, abort, …}`, starts a wake lock and an elapsed-time timer, then runs `prepareAudio` (producer) and `workerLoop × concurrency` (consumers) **at the same time**.
2. **`getFFmpeg()`** loads `vendor/core/ffmpeg-core.{js,wasm}` (single-threaded build, ~31 MB) once per page.
3. **`attachInput()`** mounts the `File` with `WORKERFS` (no copy into wasm memory). If mounting fails it **falls back to `writeFile`**, which copies the whole file into wasm memory.
4. **Duration:** runs `ffmpeg -i <file>` (which "fails" on purpose, no output) and regex-parses `Duration:` from the log (`parseDuration`). If missing, converts the whole file to CBR MP3 first and computes `duration = bytes*8/bitrate`.
5. **`planChunks()`**: default 5-min chunks; chunk *i>0* starts `OVERLAP_SEC` (5 s) early; a tail < 30 s is merged into the previous chunk. `nominal` = timestamp shown, `start/end` = real cut points. Test mode keeps only `ceil(n/5)` chunks.
6. For each chunk, ffmpeg cuts + re-encodes to **mono 16 kHz CBR MP3** (32/48 kbps), reads the bytes into `chunk.audio` (kept in memory for retries), marks it `ready`, and wakes the workers.
7. **`workerLoop()`** picks the next `ready` chunk → `transcribeChunk()`:
   - retries up to 3× with exponential backoff (+ `Retry-After`) on 408/429/5xx/network/empty;
   - 400/401/402/404/413 fail at once with a hint.
8. **Routing (`callOpenRouter`)**:
   - `isSttModel(id)` true → **`callTranscription`**: `POST /api/v1/audio/transcriptions` with `{model, input_audio:{data,format:"mp3"}, language?, prompt?}`; reads `json.text`.
   - else → **`callChat`**: `POST /api/v1/chat/completions` with the text prompt from `buildPrompt` + an `input_audio` part; `max_tokens = 4000 + 1500 × minutes`; reads `choices[0].message.content`, detects truncation from `finish_reason`.
9. **Loop guard**: if `findLoop` fires or output was truncated and the chunk is > 60 s, `splitChunk` cuts the chunk's own MP3 in half (with overlap, `-c copy`), replaces it in `job.chunks` with two `ready` pieces, and the workers pick them up. At ≤ 60 s, `collapseLoops` keeps one copy and inserts a note.
10. **`buildTranscript()`** joins done chunks in order with `[hh:mm:ss]` markers, calling `trimOverlap(prev, next)` to drop words duplicated by the 5 s overlap. Failed chunks appear as `[Chunk n failed: …]`.
11. **`persist()`** saves the transcript to `localStorage` after every change; it is restored on reload (but retry is impossible then — audio is gone).

Comparison tab (`runComparison`): cut one snippet (`-ss start -t len`), then send the same bytes to each ticked model with up to 3 in flight (or 1 with "one at a time"), collecting telemetry from `postJSON` (`waitMs`, `readMs`, `uploadBytes`) and `transcribeChunk` (`totalMs`, `attempts`, `retryWaitMs`).

---

## 4. Workarounds (deliberate, but worth checking)

| # | Workaround | Why | Risk to audit |
|---|---|---|---|
| W1 | **Single-threaded ffmpeg core** | GitHub Pages can't send COOP/COEP headers needed for `SharedArrayBuffer` | Slower; don't "upgrade" to `core-mt` |
| W2 | **Vendored ffmpeg files** in `vendor/` | Loading `@ffmpeg/ffmpeg` from a CDN breaks its module worker (cross-origin) | Pinned versions; never patched — re-copy from npm to upgrade |
| W3 | **WORKERFS → `writeFile` fallback** | Some browsers/files fail to mount | Fallback copies the full file into wasm memory → OOM on phones for big files |
| W4 | **Duration from ffmpeg log regex** | ffmpeg.wasm has no simple probe API here | If the log format changes or the header lies, chunk plan is wrong; fallback estimates from CBR size |
| W5 | **Worker wake-up = single `job.wake` slot + 500 ms timeout** | Simple producer/consumer without a queue class | Two workers overwrite `job.wake`; the 500 ms poll covers it but is busy-ish waiting |
| W6 | **One shared ffmpeg instance** used by `prepareAudio` and `splitChunk` (and Comparison) concurrently | Avoid loading 31 MB twice | Calls are serialized by the worker, but `run()` slices the shared log by index, so an error message can show another command's log tail |
| W7 | **Cancel = `ffmpeg.terminate()`** | ffmpeg.wasm `exec` can't be interrupted | ffmpeg reloads (~31 MB from cache) on next run |
| W8 | **`toBase64` via `String.fromCharCode` in 32 KB slices** | Avoid call-stack limits | ~33 % size overhead + a full string copy per request |
| W9 | **No `temperature` override; `max_tokens` cap** | `temperature: 0` made Gemini loop more; cap limits runaway loops' cost | Reasoning/"thinking" tokens count toward `max_tokens` on some models and can truncate output |
| W10 | **`prompt` (hint) sent only to `/^openai\/|whisper|voxtral/`** | Other STT providers may reject unknown fields | Regex allow-list; not verified that OpenRouter forwards `prompt` |
| W11 | **`isSttModel` falls back to a name regex** (`transcribe|whisper|scribe|deepgram|nova-\d|parakeet|chirp|asr|stt`) | Live model list might not load | A chat model with one of those words in its id would be misrouted |
| W12 | **`cleanModelText` strips code fences and a one-line preface** ("Here is the transcript:", "Berikut…:") | Chat models add chatter | Could, rarely, strip a real first line that matches the pattern |
| W13 | **Settings migration via `v`** (v<2 drops saved `chunkMin`/`concurrency`) | Defaults changed after the loop fix | Must bump `v` again whenever defaults change |

---

## 5. Heuristics that can be wrong

- **`findLoop(text)`** — flags a phrase of 1–12 words repeated back-to-back ≥ 5–10 times covering ≥ 25 words. **Misses near-repeats** (e.g. Nemotron's "Tadi, otot… atap ya" with varying fillers in the real benchmark). False positives are possible on genuinely repetitive speech (chants, counting).
- **`trimOverlap(prev, next)`** — finds the longest run (≥ 3 normalized words, up to 40) where the tail of `prev` equals the head of `next`, allowing up to 3 cut-off words on each side; drops that from `next`. If the two chunks transcribe the overlap differently, nothing is trimmed (a few duplicated words). A coincidental 3-word match could trim real text (unlikely but possible).
- **Truncation** is detected only from `finish_reason`/`native_finish_reason` containing `length|max_tokens`; providers that don't report it slip through.
- **Speaker labels** are per-chunk; "Speaker 1" in chunk 3 is not guaranteed to be "Speaker 1" in chunk 4.
- **Telemetry**: `waitMs` = send → response headers = upload + queue + processing (can't be separated with `fetch`). With 3 parallel requests the uploads share bandwidth, so use "One model at a time" for fair numbers. `realtime = snippetSeconds / totalMs` where snippet length is estimated from MP3 size at 32 kbps.
- **Cost** is shown only when OpenRouter returns `usage.cost`.

---

## 6. Security notes

- API key is stored **in plain text in `localStorage`**. Any XSS on the origin would expose it. Mitigations in place: no third-party scripts, model names/IDs/transcripts are inserted with `textContent`/`new Option` (the few `innerHTML` writes use static strings only). Auditors should re-check every `innerHTML` (`grep -n innerHTML app.js`).
- The site is public (GitHub Pages), but nothing secret is in the repo; the key only exists in each visitor's browser.
- `<meta name="referrer" content="no-referrer">` is set.

---

## 7. What has been tested, and how

- **No committed test suite.** All checks were throwaway Playwright scripts (Chromium headless) that served the folder with `python3 -m http.server`, intercepted `https://openrouter.ai/**` with `page.route`, and returned fake responses: normal text, 503 then success (retry), 401 (failed chunk + "Retry failed chunks"), looping text (auto-split), STT `{text, usage}`, varying delays (telemetry), downloads (`.md/.txt`), reload persistence.
- Audio for tests was generated with system ffmpeg (sine/noise, m4a and opus, up to a 2-hour 59 MB file → 24 chunks in ~35 s).
- **Not tested by the author against the real OpenRouter API** (the dev sandbox couldn't reach openrouter.ai). The user ran real comparisons successfully with Gemini 2.5 Flash, Scribe v2, Scribe v2 Medical and Nemotron 3.5. **Untested for real:** GPT Transcribe, Whisper, Voxtral, Deepgram, MAI, and the `prompt` hint.
- Not tested on real iOS Safari / low-memory Android.

Suggested audit tests (good candidates to commit as a real suite):
1. `trimOverlap` / `findLoop` unit cases (repetitive speech, near-repeats, punctuation differences).
2. `planChunks` edge cases (duration < chunk, tail exactly 30 s, test mode).
3. Abort during ffmpeg, abort during fetch, abort during retry backoff.
4. `splitChunk` failure path (ffmpeg error mid-split) — chunk should end `failed`, not stuck.
5. 413/400 from STT endpoint with and without `prompt`.

---

## 8. Known open issues / TODO

- ⚠️ **Default model is `google/gemini-2.5-flash`, which Google retired on 1 Dec 2026** (Gemini API). Calls may fail or be redirected. The default (`readSettings`, `index.html`, `KNOWN_CHAT_AUDIO`, `COMPARE_DEFAULT`) should be moved to a current model (e.g. Gemini 3.x Flash) after a benchmark, with a settings `v` bump.
- Exact OpenRouter model IDs in `KNOWN_STT` came from search results, not the live API; the live list at startup is the source of truth.
- `findLoop` near-repeat detection (see §5).
- Restored transcript after reload can't retry failed chunks (audio not persisted).
- `README.md`/`CLAUDE.md` don't yet mention the topic/vocabulary hint.
- Deployment runs from branch `claude/audio-transcriber-app-2f9fwr` (no `main` yet).

---

## 9. How to audit quickly

```sh
python3 -m http.server 8765          # serve the folder
# open http://localhost:8765/ ; or drive it with Playwright and route openrouter.ai to fakes
grep -n "innerHTML\|localStorage\|fetch(" app.js   # security-relevant spots
```

Start with §4 and §5; most real-world bugs will be in the heuristics (loop detection, overlap trimming) and in mobile memory limits (W3, W8), not in the HTTP plumbing.
