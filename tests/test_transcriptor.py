"""End-to-end Playwright + unit test suite for Audio Transcriber.

Run from the repository root:
    python3 -m unittest discover -s tests -v

Requires Python 3.10+ and `playwright` (Chromium). All OpenRouter requests are
intercepted and faked via `page.route`; audio fixtures are generated in-memory
using Python's built-in `wave` module (no system ffmpeg required).
"""

import http.server
import json
import math
import os
import socketserver
import struct
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path

from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent


def make_wav(path: Path, seconds: float, freq: float = 440.0, headerless: bool = False) -> Path:
    """Write a mono 16 kHz 16-bit PCM WAV sine wave.

    If headerless=True, patch the RIFF and data chunk sizes to 0xFFFFFFFF so
    ffmpeg reports Duration: N/A and exercises the full-file fallback path.
    """
    sr = 16000
    nframes = int(sr * seconds)
    # Build one 1-second cycle and repeat it for speed.
    one_sec = bytearray()
    for i in range(sr):
        val = int(12000 * math.sin(2 * math.pi * freq * i / sr))
        one_sec += struct.pack("<h", val)
    full_secs, rem = divmod(nframes, sr)
    pcm = bytes(one_sec) * full_secs + bytes(one_sec[: rem * 2])

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)

    if headerless:
        raw = bytearray(path.read_bytes())
        raw[4:8] = b"\xff\xff\xff\xff"   # RIFF chunk size = unknown
        raw[40:44] = b"\xff\xff\xff\xff"  # data chunk size = unknown
        path.write_bytes(raw)

    return path


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(REPO_ROOT), **kwargs)

    def log_message(self, format, *args):
        pass


class TranscriptorTestSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmpdir.name)
        cls.wav_short = make_wav(cls.tmp / "short_12s.wav", 12)
        cls.wav_long = make_wav(cls.tmp / "long_420s.wav", 420)
        cls.wav_75s = make_wav(cls.tmp / "mid_75s.wav", 75)
        cls.wav_headerless = make_wav(cls.tmp / "headerless_15s.wav", 15, headerless=True)
        cls.wav_part_a = make_wav(cls.tmp / "PTT-20261201-WA0002.wav", 75, freq=330.0)
        cls.wav_part_b = make_wav(cls.tmp / "PTT-20261201-WA0010.wav", 75, freq=550.0)

        cls.server = socketserver.TCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.server.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/"
        cls._thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls._thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls._tmpdir.cleanup()

    def _new_page(self, models_chat=None, models_stt=None):
        ctx = self.browser.new_context(viewport={"width": 390, "height": 844})
        page = ctx.new_page()
        page_errors = []
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page._test_errors = page_errors

        chat_data = models_chat if models_chat is not None else [
            {"id": "google/gemini-3.5-flash-lite", "name": "Gemini 3.5 Flash Lite", "architecture": {"input_modalities": ["text", "audio"]}},
            {"id": "google/gemini-3.8-flash", "name": "Gemini 3.8 Flash", "architecture": {"input_modalities": ["text", "audio"]}},
        ]
        stt_data = models_stt if models_stt is not None else [
            {"id": "openai/gpt-transcribe", "name": "OpenAI GPT Transcribe"},
            {"id": "openai/gpt-4o-transcribe-diarize", "name": "OpenAI GPT-4o Transcribe Diarize"},
            {"id": "elevenlabs/scribe-v2", "name": "ElevenLabs Scribe v2"},
        ]

        def handle_models(route):
            url = route.request.url
            if "output_modalities=transcription" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps({"data": stt_data}))
            else:
                route.fulfill(status=200, content_type="application/json", body=json.dumps({"data": chat_data}))

        page.route("https://openrouter.ai/api/v1/models**", handle_models)
        return ctx, page

    def test_01_unit_helpers_and_loop_detection(self):
        ctx, page = self._new_page()
        try:
            page.goto(self.base_url)
            res = page.evaluate("""() => {
                const T = window.__transcriber;
                // planChunks edge cases
                const pShort = T.planChunks(45, 300);
                const pMerge = T.planChunks(320, 300); // 20s tail < 30s -> merged into 1 chunk
                const pExact30 = T.planChunks(330, 300); // 30s tail >= 30s -> 2 chunks

                // findLoop: short natural repeat ignored
                const noLoop = T.findLoop("sampai sampai sampai kita lanjut ke topik berikutnya ya");
                // findLoop: 1-word 12x loop (not enough words: 12 < 25) vs 26x loop
                const short1Word = T.findLoop(Array(12).fill("ya").join(" "));
                const long1Word = T.findLoop(Array(26).fill("ya").join(" "));
                // findLoop: 18-word sentence repeated 4x (previously missed by n <= 12 cap)
                const sent18 = "jadi pada bagian palatum molle ini kita bisa melihat muskulus levator veli palatini yang mengangkat langit langit";
                const longSentenceText = "Pembukaan kuliah hari ini. " + Array(4).fill(sent18).join(" ") + " Sekian.";
                const longSentenceLoop = T.findLoop(longSentenceText);
                const collapsed = T.collapseLoops(longSentenceText);

                // trimOverlap: punctuation differences + long text (>2500 chars)
                const padPrev = "kata ".repeat(700) + "ini adalah akhir kalimat pertama yang tumpang tindih.";
                const padNext = "kalimat pertama yang tumpang tindih, lalu ini kelanjutannya " + "lanjut ".repeat(700);
                const trimmed = T.trimOverlap(padPrev, padNext);

                // parseMmSs strict validation
                const mmOk = [T.parseMmSs("0:00"), T.parseMmSs("12:30"), T.parseMmSs("1:02:03")];
                const mmBad = [T.parseMmSs(""), T.parseMmSs("12:"), T.parseMmSs(":30"), T.parseMmSs("abc"), T.parseMmSs("1:2:3:4")];

                // parseDuration
                const dur = T.parseDuration(["Input #0, wav", "  Duration: 01:02:03.50, bitrate: 256 kb/s"]);

                return { pShort, pMerge, pExact30, noLoop, short1Word, long1Word, longSentenceLoop, collapsed, trimmed, mmOk, mmBad, dur };
            }""")

            self.assertEqual(len(res["pShort"]), 1)
            self.assertEqual(len(res["pMerge"]), 1)
            self.assertEqual(len(res["pExact30"]), 2)
            self.assertEqual(res["pExact30"][1]["start"], 295)
            self.assertEqual(res["pExact30"][1]["nominal"], 300)

            self.assertIsNone(res["noLoop"])
            self.assertIsNone(res["short1Word"])
            self.assertIsNotNone(res["long1Word"])
            self.assertEqual(res["long1Word"]["reps"], 26)

            self.assertIsNotNone(res["longSentenceLoop"], "18-word repeated sentence should be detected")
            self.assertEqual(res["longSentenceLoop"]["reps"], 4)
            self.assertIn("[model repeated this 4× — removed", res["collapsed"])
            self.assertTrue(res["collapsed"].endswith("Sekian."))

            self.assertTrue(res["trimmed"].startswith("lalu ini kelanjutannya"))
            self.assertEqual(res["mmOk"], [0, 750, 3723])
            self.assertEqual(res["mmBad"], [None, None, None, None, None])
            self.assertAlmostEqual(res["dur"], 3723.5, places=2)
            self.assertEqual(page._test_errors, [])
        finally:
            ctx.close()

    def test_02_settings_v3_migration_and_live_model_pruning(self):
        ctx, page = self._new_page()
        try:
            page.add_init_script("""
                localStorage.setItem("transcriptor:settings", JSON.stringify({
                    v: 2, model: "google/gemini-2.5-flash", language: "Indonesian", chunkMin: 5, concurrency: 2
                }));
            """)
            page.goto(self.base_url)
            page.wait_for_function("() => document.querySelectorAll('#modelSelect option').length >= 5")

            model_val = page.locator("#model").input_value()
            select_val = page.locator("#modelSelect").input_value()
            options = page.locator("#modelSelect option").evaluate_all("els => els.map(e => e.value)")
            label_for = page.locator("label[for='modelSelect']").count()

            self.assertEqual(model_val, "google/gemini-3.5-flash-lite")
            self.assertEqual(select_val, "google/gemini-3.5-flash-lite")
            self.assertNotIn("google/gemini-2.5-flash", options)
            self.assertIn("google/gemini-3.8-flash", options)
            self.assertEqual(label_for, 1)
            self.assertEqual(page._test_errors, [])
        finally:
            ctx.close()

    def test_03_loop_split_while_preparing_does_not_duplicate_chunks(self):
        """Regression test for prepareAudio live-array splice bug + 16-word loop auto-split."""
        ctx, page = self._new_page()
        chat_calls = []

        sent16 = "muskulus palatoglossus berada pada arkus palatoglossus dan membentuk batas anterior dari fossa tonsilaris pada rongga mulut"
        loop_reply = "Awal bagian nol. " + " ".join([sent16] * 5)

        def handle_chat(route):
            body = json.loads(route.request.post_data)
            idx = len(chat_calls)
            chat_calls.append({"model": body["model"], "b64_len": len(body["messages"][0]["content"][1]["input_audio"]["data"])})
            if idx == 0:
                content = loop_reply
            else:
                words = [f"unik{idx}_{w}" for w in range(1, 10)]
                content = " ".join(words)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": {"completion_tokens": 20, "cost": 0.001}}),
            )

        page.route("https://openrouter.ai/api/v1/chat/completions", handle_chat)
        try:
            page.goto(self.base_url)
            page.locator("#apiKey").fill("sk-or-test-key")
            page.locator("details summary").click()
            page.locator("#chunkMin").fill("2")  # 420s -> 4 chunks (0:00, 2:00, 4:00, 6:00); chunk 0 is 120s (>60s)
            page.locator("#file").set_input_files(str(self.wav_long))
            page.locator("#start").click()

            page.wait_for_function("() => document.querySelector('#statusText').textContent.startsWith('Done —')", timeout=60000)

            # 4 initial chunks -> chunk 0 loops and splits into 2 -> 5 final chunks.
            # Total API calls must be exactly 6 (1 looping + 2 split halves + 3 remaining chunks).
            chips = page.locator("#chunkList li").all_text_contents()
            self.assertEqual(len(chips), 5, f"Expected 5 final chunks after splitting chunk 0, got {chips}")
            self.assertEqual(len(chat_calls), 6, f"Expected exactly 6 API calls (no duplicate chunk processing), got {len(chat_calls)}")
            for call in chat_calls:
                self.assertGreater(call["b64_len"], 1000)

            # Reload persistence check
            saved_text = page.locator("#transcript").text_content()
            for k in range(1, 6):
                self.assertIn(f"unik{k}_1", saved_text)
            page.reload()
            page.wait_for_selector("#restoredNote")
            self.assertEqual(page.locator("#transcript").text_content(), saved_text)
            self.assertEqual(page._test_errors, [])
        finally:
            ctx.close()

    def test_04_stt_invalid_200_retry_prompt_filter_and_401_retry_button(self):
        ctx, page = self._new_page()
        stt_requests = []
        mode = {"phase": "bad200_503_then_ok"}

        def handle_stt(route):
            body = json.loads(route.request.post_data)
            stt_requests.append(body)
            if mode["phase"] == "bad200_503_then_ok":
                if len(stt_requests) == 1:
                    # Corrupted/HTML HTTP 200 must be retried, NOT treated as empty success!
                    route.fulfill(status=200, content_type="text/html", body="<html>gateway glitch</html>")
                    return
                if len(stt_requests) == 2:
                    # Transient 503 with Retry-After must also be retried
                    route.fulfill(
                        status=503,
                        headers={"retry-after": "1"},
                        content_type="application/json",
                        body=json.dumps({"error": {"message": "Upstream overloaded"}}),
                    )
                    return
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"text": "Halo dari STT berhasil", "usage": {"cost": 0.0005, "output_tokens": 4}}),
                )
            elif mode["phase"] == "fail_401":
                route.fulfill(status=401, content_type="application/json", body=json.dumps({"error": {"message": "Invalid key"}}))
            elif mode["phase"] == "ok_after_retry":
                route.fulfill(status=200, content_type="application/json", body=json.dumps({"text": "Pulih setelah retry"}))

        page.route("https://openrouter.ai/api/v1/audio/transcriptions", handle_stt)
        try:
            page.goto(self.base_url)
            page.wait_for_function("() => [...document.querySelectorAll('#modelSelect option')].some(o => o.value === 'openai/gpt-transcribe')")
            page.locator("#apiKey").fill("sk-or-test-key")
            page.locator("#modelSelect").select_option("openai/gpt-transcribe")
            page.locator("#hint").fill("palatum molle, tuba auditiva")
            page.locator("#file").set_input_files(str(self.wav_short))
            page.locator("#start").click()

            page.wait_for_function("() => document.querySelector('#statusText').textContent.startsWith('Done —')", timeout=45000)
            self.assertEqual(len(stt_requests), 3, "Corrupted 200 + 503 on STT must trigger 2 retries")
            self.assertEqual(stt_requests[0].get("prompt"), "palatum molle, tuba auditiva")
            self.assertEqual(stt_requests[0].get("language"), "id")
            self.assertIn("Halo dari STT berhasil", page.locator("#transcript").text_content())

            # Now test gpt-4o-transcribe-diarize: must NOT send `prompt`, and test 401 -> Retry button
            stt_requests.clear()
            mode["phase"] = "fail_401"
            page.locator("#modelSelect").select_option("openai/gpt-4o-transcribe-diarize")
            page.locator("#start").click()
            page.wait_for_function("() => document.querySelector('#statusText').textContent.includes('failed chunk')", timeout=45000)
            self.assertFalse(page.locator("#retry").is_hidden())
            self.assertNotIn("prompt", stt_requests[0], "Diarization models must not receive top-level prompt")

            mode["phase"] = "ok_after_retry"
            page.locator("#retry").click()
            page.wait_for_function("() => document.querySelector('#statusText').textContent.startsWith('Done —')", timeout=30000)
            self.assertIn("Pulih setelah retry", page.locator("#transcript").text_content())
            self.assertGreater(len(stt_requests[-1]["input_audio"]["data"]), 1000)
            self.assertEqual(page._test_errors, [])
        finally:
            ctx.close()

    def test_05_multi_run_duration_and_headerless_fallback(self):
        """Verifies isolated per-exec logs (no 400-line slice bug) and headerless fallback with -c copy."""
        ctx, page = self._new_page()
        statuses = []
        calls = {"n": 0}

        def handle_chat(route):
            calls["n"] += 1
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"choices": [{"message": {"content": f"hasil transkrip {calls['n']}"}, "finish_reason": "stop"}]}),
            )

        page.route("https://openrouter.ai/api/v1/chat/completions", handle_chat)
        try:
            page.goto(self.base_url)
            page.locator("#apiKey").fill("sk-or-test-key")
            page.locator("details summary").click()
            page.locator("#chunkMin").fill("1")

            # Run 1 & Run 2 on normal 75s WAV (tests repeated runs in same ffmpeg session)
            for expected_call in (1, 2):
                page.locator("#file").set_input_files(str(self.wav_75s))
                page.locator("#start").click()
                page.wait_for_function(
                    f"() => !document.querySelector('#start').disabled && document.querySelector('#transcript').textContent.includes('hasil transkrip {expected_call}')",
                    timeout=45000,
                )
                statuses.append(page.locator("#statusText").text_content())

            self.assertTrue(all("Done — 1 chunk" in s for s in statuses), f"Expected 1 chunk (75s with 15s tail merged): {statuses}")

            # Run 3 on headerless WAV (forces full-file convert + -c copy path)
            page.locator("#file").set_input_files(str(self.wav_headerless))
            page.locator("#start").click()
            page.wait_for_function(
                "() => !document.querySelector('#start').disabled && document.querySelector('#transcript').textContent.includes('hasil transkrip 3')",
                timeout=45000,
            )
            self.assertIn("hasil transkrip 3", page.locator("#transcript").text_content())
            self.assertEqual(page._test_errors, [])
        finally:
            ctx.close()

    def test_06_comparison_telemetry_no_speaker_leak_sanitized_report_and_cancel(self):
        ctx, page = self._new_page()
        seen_prompts = []
        seen_b64 = []
        slow_mode = {"delay": False}

        def handle_chat(route):
            if slow_mode["delay"]:
                time.sleep(3)
            body = json.loads(route.request.post_data)
            seen_prompts.append(body["messages"][0]["content"][0]["text"])
            seen_b64.append(body["messages"][0]["content"][1]["input_audio"]["data"])
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "choices": [{"message": {"content": "Halo dunia dari model chat"}, "finish_reason": "stop"}],
                    "usage": {"completion_tokens": 12, "cost": 0.0002},
                    "provider": "Google AI Studio",
                }),
            )

        def handle_stt(route):
            if slow_mode["delay"]:
                time.sleep(3)
            body = json.loads(route.request.post_data)
            seen_b64.append(body["input_audio"]["data"])
            route.fulfill(
                status=400,
                content_type="application/json",
                body=json.dumps({"error": {"message": "Bad | model\nmultiline error"}}),
            )

        page.route("https://openrouter.ai/api/v1/chat/completions", handle_chat)
        page.route("https://openrouter.ai/api/v1/audio/transcriptions", handle_stt)
        try:
            page.goto(self.base_url)
            page.wait_for_function("() => document.querySelectorAll('#cmpModels input').length >= 3")
            page.locator("#apiKey").fill("sk-or-test-key")
            # Turn on speakers on Transcribe tab to verify Comparison does NOT leak it into prompts
            page.locator("details summary").click()
            page.locator("#speakers").check()
            page.locator("#hint").fill("anatomi")
            page.locator("#file").set_input_files(str(self.wav_short))

            # Switch to Comparison tab and select exactly 2 models (1 chat + 1 STT)
            page.locator("#tabCompareBtn").click()
            page.evaluate("""() => {
                for (const label of document.querySelectorAll('#cmpModels label')) {
                    const id = label.querySelector('.mid').textContent;
                    const cb = label.querySelector('input');
                    const want = id === 'google/gemini-3.5-flash-lite' || id === 'openai/gpt-transcribe';
                    if (cb.checked !== want) cb.click();
                }
            }""")
            page.locator("#cmpRun").click()
            page.wait_for_function("() => document.querySelector('#cmpStatus').textContent.includes('2 of 2 models done')", timeout=45000)

            # Verify no speaker instruction leaked into Comparison prompt
            self.assertEqual(len(seen_prompts), 1)
            self.assertNotIn("Speaker 1", seen_prompts[0])
            self.assertIn("anatomi", seen_prompts[0])
            # Both models received the exact same base64 snippet
            self.assertEqual(len(seen_b64), 2)
            self.assertEqual(seen_b64[0], seen_b64[1])

            # Verify saved Markdown report has valid single-line table rows (no raw newlines breaking table)
            report = page.evaluate("() => JSON.parse(localStorage.getItem('transcriptor:lastReport')).text")
            self.assertIn("Hint: anatomi", report)
            table_lines = [ln for ln in report.splitlines() if ln.startswith("|")]
            self.assertEqual(len(table_lines), 4, f"Expected header + separator + 2 rows, got:\n{report}")
            self.assertIn("Bad / model multiline error", report)

            # Verify "Use this model" switches tab and sets model
            page.locator(".cmp-card [data-act='use']").first.click()
            self.assertEqual(page.locator("#tabMainBtn").get_attribute("aria-selected"), "true")

            # Verify cancelling a slow Comparison re-enables buttons cleanly and does not clobber saved report
            page.locator("#tabCompareBtn").click()
            slow_mode["delay"] = True
            page.locator("#cmpRun").click()
            page.wait_for_selector("#cmpCancel:not([hidden])")
            page.locator("#cmpCancel").click()
            page.wait_for_function("() => document.querySelector('#cmpStatus').textContent === 'Cancelled'", timeout=15000)
            self.assertFalse(page.locator("#cmpRun").is_disabled())
            self.assertFalse(page.locator("#start").is_disabled())
            self.assertEqual(page._test_errors, [])
        finally:
            ctx.close()



    def test_07_multi_file_stitching_order_and_file_header(self):
        """Several files are joined (natural-sorted, reorderable) into one timeline; header lists file starts."""
        ctx, page = self._new_page()
        sizes = []

        def handle_chat(route):
            body = json.loads(route.request.post_data)
            sizes.append(len(body["messages"][0]["content"][1]["input_audio"]["data"]))
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"choices": [{"message": {"content": f"bagian {len(sizes)}"}, "finish_reason": "stop"}]}))

        page.route("https://openrouter.ai/api/v1/chat/completions", handle_chat)
        try:
            page.goto(self.base_url)
            page.locator("#apiKey").fill("sk-or-test-key")
            page.locator("details summary").click()
            page.locator("#chunkMin").fill("1")
            # picked out of order: natural sort must put WA0002 before WA0010
            page.locator("#file").set_input_files([str(self.wav_part_b), str(self.wav_part_a)])
            names = page.locator("#fileList .fname").all_text_contents()
            self.assertEqual(names, ["1. PTT-20261201-WA0002.wav", "2. PTT-20261201-WA0010.wav"])
            self.assertIn("2 files", page.locator("#fileInfo").text_content())
            # move the second file up -> order flips
            page.locator("#fileList li").nth(1).get_by_role("button", name="Move up").click()
            names = page.locator("#fileList .fname").all_text_contents()
            self.assertEqual(names, ["1. PTT-20261201-WA0010.wav", "2. PTT-20261201-WA0002.wav"])

            page.locator("#start").click()
            page.wait_for_function("() => !document.querySelector('#start').disabled && !document.querySelector('#resultCard').hidden", timeout=90000)
            status = page.locator("#statusText").text_content()
            transcript = page.locator("#transcript").text_content()
            # 75 s + 75 s = 150 s at 1-min chunks -> 3 chunks
            self.assertIn("Done — 3 chunks", status)
            self.assertEqual(len(sizes), 3)
            self.assertIn("1. PTT-20261201-WA0010.wav — 00:00:00", transcript)
            self.assertIn("2. PTT-20261201-WA0002.wav — 00:01:15", transcript)
            self.assertTrue(transcript.index("Files (start time") < transcript.index("bagian 1"))

            # after a run, a new pick starts a fresh list (single file -> list hidden, no header)
            page.locator("#file").set_input_files(str(self.wav_short))
            self.assertTrue(page.locator("#fileList").is_hidden())
            page.locator("#start").click()
            page.wait_for_function("() => !document.querySelector('#start').disabled && document.querySelector('#transcript').textContent.includes('bagian 4')", timeout=60000)
            self.assertNotIn("Files (start time", page.locator("#transcript").text_content())
            self.assertEqual(page._test_errors, [])
        finally:
            ctx.close()

if __name__ == "__main__":
    unittest.main()
