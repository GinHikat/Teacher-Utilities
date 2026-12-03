import os, sys
from pathlib import Path
from docx import Document
from pptx import Presentation
from tqdm import tqdm
try:
    import win32com.client
    HAS_WORD = True
except ImportError:
    HAS_WORD = False

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
backend_dir = os.path.join(repo_root, "App", "backend")
for p in (repo_root, backend_dir):
    if p not in sys.path:
        sys.path.append(p)

from services.translation import (
    _apply_translation_to_paragraph,
    _build_batches,
    _MAX_CHARS_PER_REQUEST,
    _needs_translation,
    _translate_batch_sync,
    translate_text as _service_translate_text,
)


def translate_text(text, target_lang="en"):
    """Translate text to target language."""
    return _service_translate_text(text, target_lang=target_lang, source_lang="vi")

def convert_doc_to_docx(input_path: Path) -> Path:
    """Convert .doc file to .docx using Microsoft Word."""
    if not HAS_WORD:
        raise RuntimeError("Microsoft Word automation is only supported on Windows hosts.")
    word = win32com.client.Dispatch("Word.Application")
    word.Visible = False

    doc = word.Documents.Open(str(input_path))
    output_path = input_path.with_suffix(".docx")

    doc.SaveAs(str(output_path), FileFormat=16)  # 16 = docx
    doc.Close()
    word.Quit()

    return output_path

def translate_paragraph(paragraph):
    """Translate a single paragraph while preserving formatting."""
    text = paragraph.text.strip()
    if not _needs_translation(text):
        return

    translated = translate_text(text)
    if translated is None:
        translated = text
    _apply_translation_to_paragraph(paragraph, translated)


def _translate_paragraphs_batched_sync(paragraphs, target_lang="en"):
    """Collect, deduplicate, and batch-translate paragraphs synchronously."""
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
        return

    translations = {}
    for text in [t for t in unique_texts if len(t) > _MAX_CHARS_PER_REQUEST]:
        translations[text] = translate_text(text, target_lang=target_lang)

    for batch in _build_batches([t for t in unique_texts if len(t) <= _MAX_CHARS_PER_REQUEST]):
        translations.update(_translate_batch_sync(batch, target_lang=target_lang, source_lang="vi"))

    for paragraph, text in items:
        _apply_translation_to_paragraph(paragraph, translations.get(text, text))


def translate_full_presentation(input_path: Path, output_path: Path):
    """Translate an entire PowerPoint presentation."""
    if not input_path.exists():
        print(f"File not found: {input_path}")
        return

    print(f"\nOpening presentation: {input_path}")

    try:
        prs = Presentation(str(input_path))
    except Exception as e:
        print(f"Cannot open presentation: {e}")
        return

    print(f"Translating {len(prs.slides)} slides...")
    paragraphs = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                paragraphs.extend(shape.text_frame.paragraphs)
            if shape.has_table:
                for row in shape.table.rows:
                    for cell in row.cells:
                        paragraphs.extend(cell.text_frame.paragraphs)

    _translate_paragraphs_batched_sync(paragraphs)

    prs.save(str(output_path))
    print(f"Saved translated file: {output_path}")


def translate_full_document(input_path: Path, output_path: Path):
    """Translate an entire Word document."""
    if not input_path.exists():
        print(f"File not found: {input_path}")
        return

    print(f"\nOpening document: {input_path}")

    try:
        doc = Document(str(input_path))
    except Exception as e:
        print(f"Cannot open document: {e}")
        return

    print(f"Translating {len(doc.paragraphs)} paragraphs and {len(doc.tables)} tables...")
    paragraphs = list(doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs.extend(cell.paragraphs)

    _translate_paragraphs_batched_sync(paragraphs)

    doc.save(str(output_path))
    print(f"Saved translated file: {output_path}")

def main():

    input_folder = Path(
        os.path.join(os.path.dirname(__file__), "..", "files")
    )

    target_folder = input_folder / "trans"
    target_folder.mkdir(exist_ok=True)

    # Find already translated files
    translated_files = {
        p.stem.replace("_trans", "") 
        for p in target_folder.glob("*_trans.*")
    }

    # Collect input documents
    files = [
        f for f in input_folder.iterdir()
        if f.is_file() and f.suffix.lower() in [".doc", ".docx", ".pptx", ".pptm"]
    ]

    for file in tqdm(files, desc="Processing files"):

        if file.stem in translated_files:
            continue

        input_path = file

        # Convert .doc to .docx if needed
        if file.suffix.lower() == ".doc":
            print(f"Converting {file.name} -> docx")
            input_path = convert_doc_to_docx(file)

        if input_path.suffix.lower() == ".docx":
            output_file = target_folder / f"{input_path.stem}_trans.docx"
            translate_full_document(input_path, output_file)
        elif input_path.suffix.lower() in [".pptx", ".pptm"]:
            suffix = input_path.suffix.lower()
            output_file = target_folder / f"{input_path.stem}_trans{suffix}"
            translate_full_presentation(input_path, output_file)


if __name__ == "__main__":
    main()