"""
FastAPI-сервис для удаления цены договора из PDF.
Поиск работает по текстовому слою документа и координатам PyMuPDF.
"""

import json
import re
import tempfile
from pathlib import Path

import fitz
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import Response


app = FastAPI(title="PDF Contract Price Redactor")

AMOUNT_RE = re.compile(
    r"(?:(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[,.]\d{2})?\s*(?:руб\.?|рублей|р\.|₽))",
    re.IGNORECASE,
)

MARKER_RE = re.compile(
    r"(цена\s+договора|стоимость\s+договора|сумма\s+договора|общая\s+стоимость|цена|стоимость)",
    re.IGNORECASE,
)


def normalize(text: str) -> str:
    """Нормализует пробелы, чтобы поиск по PDF был устойчивее."""
    return re.sub(r"\s+", " ", (text or "").replace("\u00a0", " ")).strip()


def rect_for_text(page: fitz.Page, text: str) -> list[fitz.Rect]:
    """Ищет координаты текста с обычными и неразрывными пробелами."""
    variants = [text, text.replace(" ", "\u00a0"), text.replace("\u00a0", " ")]
    rects: list[fitz.Rect] = []
    for value in variants:
        if value:
            rects.extend(page.search_for(value))
    return rects


def line_candidates(page: fitz.Page) -> list[tuple[str, fitz.Rect]]:
    """Собирает строки PDF вместе с их координатами."""
    result: list[tuple[str, fitz.Rect]] = []
    data = page.get_text("dict")

    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            spans = [span for span in line.get("spans", []) if span.get("text")]
            if not spans:
                continue

            text = normalize("".join(span.get("text", "") for span in spans))
            if not text:
                continue

            bbox = fitz.Rect(spans[0]["bbox"])
            for span in spans[1:]:
                bbox |= fitz.Rect(span["bbox"])

            result.append((text, bbox))

    return result


def add_black_redaction(page: fitz.Page, rect: fitz.Rect) -> fitz.Rect:
    """Добавляет чёрную область редактирования с небольшим запасом."""
    pad = 1.5
    safe = fitz.Rect(rect.x0 - pad, rect.y0 - pad, rect.x1 + pad, rect.y1 + pad)
    page.add_redact_annot(safe, fill=(0, 0, 0))
    return safe


def redact_pdf(input_path: Path, output_path: Path) -> dict:
    """Находит суммы рядом с маркерами цены и сохраняет очищенный PDF."""
    redactions = []
    doc = fitz.open(input_path)

    try:
        for page_index, page in enumerate(doc):
            page_rects: list[fitz.Rect] = []
            lines = line_candidates(page)

            for line_text, line_bbox in lines:
                if not MARKER_RE.search(line_text):
                    continue

                for match in AMOUNT_RE.finditer(line_text):
                    amount_text = match.group(0)
                    rects = rect_for_text(page, amount_text)
                    page_rects.extend(rects or [line_bbox])

            if not page_rects:
                for idx, (line_text, _line_bbox) in enumerate(lines):
                    if not MARKER_RE.search(line_text):
                        continue

                    for near_text, near_bbox in lines[idx : idx + 3]:
                        for match in AMOUNT_RE.finditer(near_text):
                            amount_text = match.group(0)
                            rects = rect_for_text(page, amount_text)
                            page_rects.extend(rects or [near_bbox])

            unique: list[fitz.Rect] = []
            for rect in page_rects:
                duplicate = any(
                    abs(rect.x0 - old.x0) < 1
                    and abs(rect.y0 - old.y0) < 1
                    and abs(rect.x1 - old.x1) < 1
                    and abs(rect.y1 - old.y1) < 1
                    for old in unique
                )
                if not duplicate:
                    unique.append(rect)

            for rect in unique:
                safe = add_black_redaction(page, rect)
                redactions.append(
                    {
                        "page": page_index + 1,
                        "x0": round(safe.x0, 2),
                        "y0": round(safe.y0, 2),
                        "x1": round(safe.x1, 2),
                        "y1": round(safe.y1, 2),
                    }
                )

            if unique:
                page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

        if not redactions:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "PRICE_NOT_FOUND",
                    "message": "Could not find a contract price in the PDF text layer. For scanned PDFs, add OCR or vision detection before redaction.",
                },
            )

        doc.save(output_path, garbage=4, deflate=True)
        return {"redactionCount": len(redactions), "redactions": redactions}
    finally:
        doc.close()


@app.get("/health")
def health() -> dict:
    """Возвращает простой признак, что API запущен."""
    return {"ok": True}


@app.post("/redact")
async def redact(file: UploadFile = File(...)) -> Response:
    """Принимает PDF, редактирует его и возвращает обработанный файл."""
    filename = file.filename or "contract.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail={"code": "NOT_PDF", "message": "Only PDF files are supported."})

    with tempfile.TemporaryDirectory(prefix="pdf-redactor-") as tmp:
        tmp_path = Path(tmp)
        input_path = tmp_path / "input.pdf"
        output_path = tmp_path / "output.pdf"

        input_path.write_bytes(await file.read())
        info = redact_pdf(input_path, output_path)
        data = output_path.read_bytes()

    headers = {
        "Content-Disposition": 'attachment; filename="reducted.pdf"',
        "X-Redaction-Info": json.dumps(info, ensure_ascii=True),
    }

    return Response(content=data, media_type="application/pdf", headers=headers)
