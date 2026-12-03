import os
import random
import re
import threading
import time
from pathlib import Path
import requests
from docx import Document
from pptx import Presentation
from deep_translator import GoogleTranslator
from deep_translator.exceptions import RequestError, TooManyRequests
try:
    from pdf2docx import Converter
    HAS_PDF2DOCX = True
except ImportError:
    HAS_PDF2DOCX = False

# Process-wide rate limiter to stay well below Google Translate's 5 req/sec limit
_RATE_LIMIT_LOCK = threading.Lock()
_LAST_REQUEST_TIME = 0.0
_MIN_REQUEST_INTERVAL = 0.30  # ~3.3 requests/sec max across all concurrent jobs

_MAX_CHARS_PER_REQUEST = 4000
_MAX_BATCH_ITEMS = 20
_BATCH_SEP = "\n[[[__SEG__]]]\n"
_BATCH_SEP_RE = re.compile(r"\s*\[\[\[__SEG__\]\]\]\s*")

async def convert_pdf_to_docx(pdf_path: Path, progress_callback=None) -> Path:
    """Convert PDF to .docx using pdf2docx."""
    if not HAS_PDF2DOCX:
        raise ImportError("pdf2docx library is not installed for PDF translation.")
    
    if progress_callback:
        await progress_callback(0, 4, "[1/4] Opening document...")
    
    docx_path = pdf_path.with_suffix(".docx")
    cv = Converter(str(pdf_path))
    
    if progress_callback:
        await progress_callback(1, 4, "[2/4] Analyzing document...")
        await progress_callback(2, 4, "[3/4] Parsing pages...")
    
    # Run heavy CPU-bound task in a separate thread to avoid blocking the event loop
    import anyio
    await anyio.to_thread.run_sync(cv.convert, str(docx_path))
    
    if progress_callback:
        await progress_callback(3, 4, "[4/4] Creating pages...")
        await progress_callback(4, 4, "✓ PDF conversion complete.")
        
    cv.close()
    return docx_path

def _wait_for_rate_limit():
    """Enforce a process-wide minimum interval between Google Translate requests."""
    global _LAST_REQUEST_TIME
    with _RATE_LIMIT_LOCK:
        now = time.monotonic()
        elapsed = now - _LAST_REQUEST_TIME
        if elapsed < _MIN_REQUEST_INTERVAL:
            time.sleep(_MIN_REQUEST_INTERVAL - elapsed)
        _LAST_REQUEST_TIME = time.monotonic()


def _needs_translation(text: str) -> bool:
    """Return True if text contains at least one alphabetic character."""
    return bool(text and text.strip() and any(ch.isalpha() for ch in text))


def _split_long_text(text: str, max_chars: int = _MAX_CHARS_PER_REQUEST) -> list[str]:
    """Split text exceeding max_chars along newline or whitespace boundaries."""
    if len(text) <= max_chars:
        return [text]

    chunks = []
    remaining = text
    while len(remaining) > max_chars:
        split_at = remaining.rfind("\n", 0, max_chars)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_chars)
        if split_at <= 0:
            split_at = max_chars
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)
    return [c for c in chunks if c]


_GTX_URL = "https://translate.googleapis.com/translate_a/single"
_HTTP_SESSION = requests.Session()


def _translate_via_gtx(text: str, target_lang: str, source_lang: str) -> str:
    """Translate text using Google's client=gtx JSON endpoint."""
    resp = _HTTP_SESSION.post(
        _GTX_URL,
        params={
            "client": "gtx",
            "sl": source_lang,
            "tl": target_lang,
            "dt": "t",
        },
        data={"q": text},
        timeout=20,
    )
    if resp.status_code == 429:
        raise TooManyRequests()
    resp.raise_for_status()
    payload = resp.json()
    if not payload or not isinstance(payload, list) or not payload[0]:
        raise RequestError()
    return "".join(seg[0] for seg in payload[0] if seg and seg[0])


def _translate_raw(text: str, target_lang: str = "en", source_lang: str = "auto", max_retries: int = 5) -> str:
    """Translate a single payload with rate limiting and exponential backoff on rate-limit errors."""
    for attempt in range(max_retries + 1):
        _wait_for_rate_limit()
        try:
            translated = _translate_via_gtx(text, target_lang=target_lang, source_lang=source_lang)
            return translated if translated else text
        except TooManyRequests as e:
            if attempt >= max_retries:
                print(f"Translation error: {text[:30]}... -> {e}")
                return text
            delay = min(30.0, (2 ** attempt) + random.uniform(0.3, 1.0))
            time.sleep(delay)
        except (RequestError, requests.RequestException, ValueError) as e:
            # Try deep_translator fallback once if gtx had a non-429 issue
            try:
                _wait_for_rate_limit()
                translated = GoogleTranslator(source=source_lang, target=target_lang).translate(text)
                return translated if translated is not None else text
            except TooManyRequests:
                if attempt >= max_retries:
                    print(f"Translation error: {text[:30]}... -> {e}")
                    return text
                delay = min(30.0, (2 ** attempt) + random.uniform(0.3, 1.0))
                time.sleep(delay)
            except Exception as fallback_err:
                if attempt >= max_retries:
                    print(f"Translation error: {text[:30]}... -> {fallback_err}")
                    return text
                delay = min(30.0, (2 ** attempt) + random.uniform(0.3, 1.0))
                time.sleep(delay)
        except Exception as e:
            print(f"Translation error: {text[:30]}... -> {e}")
            return text
    return text


def translate_text(text, target_lang="en", source_lang="auto"):
    """Translate text to target language with rate limiting, retries, and chunking."""
    if not _needs_translation(text):
        return text or ""

    chunks = _split_long_text(text.strip())
    if len(chunks) == 1:
        return _translate_raw(chunks[0], target_lang=target_lang, source_lang=source_lang)

    translated_chunks = [
        _translate_raw(chunk, target_lang=target_lang, source_lang=source_lang)
        for chunk in chunks
    ]
    return " ".join(translated_chunks)


def _build_batches(texts: list[str]) -> list[list[str]]:
    """Group short texts into batches within character and item limits."""
    batches: list[list[str]] = []
    current_batch: list[str] = []
    current_len = 0

    for text in texts:
        added_len = len(text) + (len(_BATCH_SEP) if current_batch else 0)
        if current_batch and (
            current_len + added_len > _MAX_CHARS_PER_REQUEST
            or len(current_batch) >= _MAX_BATCH_ITEMS
        ):
            batches.append(current_batch)
            current_batch = [text]
            current_len = len(text)
        else:
            current_batch.append(text)
            current_len += added_len

    if current_batch:
        batches.append(current_batch)
    return batches


def _translate_batch_sync(batch: list[str], target_lang: str, source_lang: str = "auto") -> dict[str, str]:
    """Translate a batch of unique texts in one request, falling back to per-item on separator mismatch."""
    if len(batch) == 1:
        return {batch[0]: translate_text(batch[0], target_lang=target_lang, source_lang=source_lang)}

    joined = _BATCH_SEP.join(batch)
    translated_joined = _translate_raw(joined, target_lang=target_lang, source_lang=source_lang)
    parts = _BATCH_SEP_RE.split(translated_joined)

    if len(parts) == len(batch) and all(p.strip() for p in parts):
        return {orig: trans.strip() for orig, trans in zip(batch, parts)}

    # Fallback if Google Translate altered or dropped a separator
    return {
        orig: translate_text(orig, target_lang=target_lang, source_lang=source_lang)
        for orig in batch
    }


def _apply_translation_to_paragraph(paragraph, translated: str):
    """Apply translated text to a docx/pptx paragraph while preserving run formatting."""
    if not paragraph.runs:
        if hasattr(paragraph, "add_run"):
            try:
                paragraph.add_run(translated)
            except TypeError:
                paragraph.add_run().text = translated
        return

    for run in paragraph.runs:
        run.text = ""
    paragraph.runs[0].text = translated


def translate_paragraph(paragraph, target_lang="en"):
    """Translate a single paragraph while preserving formatting."""
    text = paragraph.text.strip()
    if not _needs_translation(text):
        return

    translated = translate_text(text, target_lang=target_lang)
    if translated is None:
        translated = text
    _apply_translation_to_paragraph(paragraph, translated)


async def _translate_paragraphs_batched(paragraphs, total_tasks: int, target_lang: str, progress_callback=None, item_label: str = "items"):
    """Collect, deduplicate, batch-translate, and apply translations to paragraphs."""
    import anyio

    items = []
    unique_texts = []
    seen = set()

    for paragraph in paragraphs:
        text = paragraph.text.strip()
        if _needs_translation(text):
            items.append((paragraph, text))
            if text not in seen:
                seen.add(text)
                unique_texts.append(text)

    if not items:
        if progress_callback:
            await progress_callback(total_tasks, total_tasks, "No translatable text found.")
        return

    long_texts = [t for t in unique_texts if len(t) > _MAX_CHARS_PER_REQUEST]
    short_texts = [t for t in unique_texts if len(t) <= _MAX_CHARS_PER_REQUEST]
    batches = _build_batches(short_texts)

    translations: dict[str, str] = {}
    # Count occurrences per unique text for accurate progress reporting
    counts: dict[str, int] = {}
    for _, text in items:
        counts[text] = counts.get(text, 0) + 1

    completed = total_tasks - len(items)

    for text in long_texts:
        translations[text] = await anyio.to_thread.run_sync(translate_text, text, target_lang)
        completed += counts[text]
        if progress_callback:
            await progress_callback(completed, total_tasks, f"Translating {item_label} {completed}/{total_tasks}...")

    for batch in batches:
        batch_result = await anyio.to_thread.run_sync(_translate_batch_sync, batch, target_lang)
        translations.update(batch_result)
        completed += sum(counts[t] for t in batch)
        if progress_callback:
            await progress_callback(completed, total_tasks, f"Translating {item_label} {completed}/{total_tasks}...")

    for paragraph, text in items:
        translated = translations.get(text, text)
        _apply_translation_to_paragraph(paragraph, translated)

async def translate_full_presentation_async(input_path: Path, output_path: Path, target_lang="en", progress_callback=None):
    if progress_callback:
        await progress_callback(0, 1, f"Initializing presentation translation to: {target_lang}")

    try:
        prs = Presentation(str(input_path))
    except Exception as e:
        raise Exception(f"Cannot open presentation: {e}")

    # Collect all paragraphs
    paragraphs = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                paragraphs.extend(shape.text_frame.paragraphs)
            if shape.has_table:
                for row in shape.table.rows:
                    for cell in row.cells:
                        paragraphs.extend(cell.text_frame.paragraphs)

    total_tasks = len(paragraphs)
    if progress_callback:
        await progress_callback(0, total_tasks, f"Analyzing presentation: {total_tasks} items found.")

    await _translate_paragraphs_batched(
        paragraphs,
        total_tasks=total_tasks,
        target_lang=target_lang,
        progress_callback=progress_callback,
        item_label="slide items",
    )

    prs.save(str(output_path))
    return output_path

async def translate_full_document_async(input_path: Path, output_path: Path, target_lang="en", progress_callback=None):
    if progress_callback:
        await progress_callback(0, 1, f"Initializing translation to: {target_lang}")
    
    if not input_path.exists():
        raise FileNotFoundError(f"File not found: {input_path}")

    # For .pptx and .pptm files
    if input_path.suffix.lower() in [".pptx", ".pptm"]:
        return await translate_full_presentation_async(input_path, output_path, target_lang, progress_callback)

    # For .pdf files
    is_pdf = False
    temp_docx = None
    if input_path.suffix.lower() == ".pdf":
        is_pdf = True
        temp_docx = await convert_pdf_to_docx(input_path, progress_callback=progress_callback)
        input_path = temp_docx

    try:
        doc = Document(str(input_path))
    except Exception as e:
        raise Exception(f"Cannot open document: {e}")

    paragraphs = list(doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs.extend(cell.paragraphs)

    total_tasks = len(paragraphs)
    if progress_callback:
        await progress_callback(0, total_tasks, f"Analyzing document: {total_tasks} items found.")

    await _translate_paragraphs_batched(
        paragraphs,
        total_tasks=total_tasks,
        target_lang=target_lang,
        progress_callback=progress_callback,
        item_label="document items",
    )

    doc.save(str(output_path))
    
    # Cleanup temporary docx
    if is_pdf and temp_docx and temp_docx.exists():
        try:
            temp_docx.unlink()
        except:
            pass

    return output_path
