import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from deep_translator.exceptions import TooManyRequests

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services import translation


def _run_coro_no_sockets(coro):
    """Drive an async coroutine that only awaits synchronous helpers (avoids Windows sandbox socketpair)."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise RuntimeError("Coroutine yielded unexpectedly")


async def _sync_run_in_thread(fn, *args):
    return fn(*args)


class FakeTranslator:
    calls = []
    fail_times = 0
    drop_separator = False

    def __init__(self, source="auto", target="en"):
        self.source = source
        self.target = target

    def translate(self, text):
        FakeTranslator.calls.append(text)
        if FakeTranslator.fail_times > 0:
            FakeTranslator.fail_times -= 1
            raise TooManyRequests()

        if FakeTranslator.drop_separator and translation._BATCH_SEP in text:
            return "MANGLED_OUTPUT_NO_SEP"

        parts = text.split(translation._BATCH_SEP)
        return translation._BATCH_SEP.join(f"EN({p})" for p in parts)


def _fake_gtx(text, target_lang="en", source_lang="auto"):
    return FakeTranslator(source=source_lang, target=target_lang).translate(text)


class TranslationServiceTests(unittest.TestCase):
    def setUp(self):
        FakeTranslator.calls = []
        FakeTranslator.fail_times = 0
        FakeTranslator.drop_separator = False

    def test_retries_on_too_many_requests(self):
        FakeTranslator.fail_times = 2
        with patch.object(translation, "_translate_via_gtx", side_effect=_fake_gtx), \
             patch.object(translation.time, "sleep", return_value=None):
            result = translation.translate_text("Xin chào", target_lang="en")
        self.assertEqual(result, "EN(Xin chào)")
        self.assertEqual(len(FakeTranslator.calls), 3)

    def test_skips_non_alphabetic_text(self):
        with patch.object(translation, "_translate_via_gtx", side_effect=_fake_gtx):
            self.assertEqual(translation.translate_text("123.45"), "123.45")
            self.assertEqual(translation.translate_text("   "), "   ")
        self.assertEqual(FakeTranslator.calls, [])

    def test_batch_fallback_when_separator_dropped(self):
        FakeTranslator.drop_separator = True
        with patch.object(translation, "_translate_via_gtx", side_effect=_fake_gtx), \
             patch.object(translation.time, "sleep", return_value=None):
            res = translation._translate_batch_sync(["Một", "Hai"], target_lang="en")
        self.assertEqual(res, {"Một": "EN(Một)", "Hai": "EN(Hai)"})
        # 1 failed batch call + 2 individual fallback calls
        self.assertEqual(len(FakeTranslator.calls), 3)

    def test_long_text_is_chunked(self):
        long_text = ("Câu dài. " * 600).strip()
        self.assertGreater(len(long_text), translation._MAX_CHARS_PER_REQUEST)
        with patch.object(translation, "_translate_via_gtx", side_effect=_fake_gtx), \
             patch.object(translation.time, "sleep", return_value=None):
            res = translation.translate_text(long_text, target_lang="en")
        self.assertGreater(len(FakeTranslator.calls), 1)
        self.assertTrue(res.startswith("EN("))

    def test_docx_batched_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = Path(tmpdir) / "in.docx"
            out_path = Path(tmpdir) / "out.docx"

            doc = Document()
            doc.add_paragraph("A. Các thị trường từng ngành")
            doc.add_paragraph("B. Nền kinh tế")
            doc.add_paragraph("A. Các thị trường từng ngành")  # duplicate
            doc.add_paragraph("100%")  # non-alphabetic, skipped
            table = doc.add_table(rows=1, cols=1)
            table.cell(0, 0).text = "C. Tất cả các điều trên"
            doc.save(in_path)

            progress_events = []

            async def cb(done, total, msg=None):
                progress_events.append((done, total, msg))

            with patch.object(translation, "_translate_via_gtx", side_effect=_fake_gtx), \
                 patch.object(translation.time, "sleep", return_value=None), \
                 patch("anyio.to_thread.run_sync", side_effect=_sync_run_in_thread):
                _run_coro_no_sockets(
                    translation.translate_full_document_async(in_path, out_path, "en", cb)
                )

            # 3 unique translatable strings -> batched into 1 request!
            self.assertEqual(len(FakeTranslator.calls), 1)
            self.assertTrue(out_path.exists())

            out_doc = Document(out_path)
            self.assertEqual(out_doc.paragraphs[0].text, "EN(A. Các thị trường từng ngành)")
            self.assertEqual(out_doc.paragraphs[1].text, "EN(B. Nền kinh tế)")
            self.assertEqual(out_doc.paragraphs[2].text, "EN(A. Các thị trường từng ngành)")
            self.assertEqual(out_doc.paragraphs[3].text, "100%")
            self.assertEqual(out_doc.tables[0].cell(0, 0).text, "EN(C. Tất cả các điều trên)")
            self.assertEqual(progress_events[-1][0], progress_events[-1][1])


if __name__ == "__main__":
    unittest.main()
