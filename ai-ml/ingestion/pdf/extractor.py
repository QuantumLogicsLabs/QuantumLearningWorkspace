import os
import pymupdf
from ingestion.pdf.cleaner import clean_pdf_text
from ingestion.common.schema import build_result
from ingestion.common.exceptions import PDFProcessingError

def extract_pdf_text(file_path: str) -> str:
    """
    Advanced extraction using IBM's Docling. 
    Handles OCR, tables, and layout automatically.
    """
    if not os.path.exists(file_path):
        raise PDFProcessingError(f"File not found: {file_path}")

    try:
        document = pymupdf.open(file_path)
        page_blocks = []
        needs_ocr = False
        try:
            for page_number, page in enumerate(document, start=1):
                page_text = page.get_text("text").strip()
                if len(page_text) < 40:
                    needs_ocr = True
                page_blocks.append((page_number, page_text))
        finally:
            document.close()

        if needs_ocr:
            try:
                import pytesseract
                from PIL import Image
                import io
            except ImportError as error:
                raise PDFProcessingError(
                    "Scanned-PDF OCR requires Pillow and pytesseract."
                ) from error

            document = pymupdf.open(file_path)
            ocr_blocks = []
            try:
                for page_number, page in enumerate(document, start=1):
                    existing = next(
                        (text for number, text in page_blocks if number == page_number),
                        "",
                    )
                    if len(existing.strip()) >= 40:
                        ocr_blocks.append((page_number, existing))
                        continue
                    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                    image = Image.open(io.BytesIO(pixmap.tobytes("png")))
                    try:
                        page_text = pytesseract.image_to_string(image).strip()
                    except pytesseract.TesseractNotFoundError as error:
                        raise PDFProcessingError(
                            "OCR requires the Tesseract executable. Install Tesseract and add it to PATH."
                        ) from error
                    ocr_blocks.append((page_number, page_text))
            finally:
                document.close()
            page_blocks = ocr_blocks

        extracted_text = "\n\n".join(
            f"[PAGE {page_number}]\n{page_text}"
            for page_number, page_text in page_blocks
            if page_text
        )
        if not extracted_text.strip():
            raise PDFProcessingError("Extraction resulted in empty text.")
        return extracted_text

    except Exception as e:
        if isinstance(e, PDFProcessingError):
            raise
        raise PDFProcessingError(f"PDF OCR/extraction failed: {str(e)}")

def ingest_pdf(file_path: str, original_filename: str) -> dict:
    """Standard pipeline logic."""
    raw_text = extract_pdf_text(file_path)
    cleaned_text = clean_pdf_text(raw_text)
    title = os.path.splitext(original_filename)[0]

    return build_result(
        source_type="pdf",
        title=title,
        text=cleaned_text,
        source=file_path,
    )