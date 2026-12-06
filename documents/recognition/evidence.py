"""Strict TSV parsing; boxes belong to one exact raster, never another OCR run."""
from decimal import Decimal, InvalidOperation

HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


class RecognitionError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def parse_tsv(tsv, width, height, max_words=20_000):
    rows = tsv.splitlines()
    if not rows or rows[0] != HEADER:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    tokens, page_seen = [], False
    for row in rows[1:]:
        if not row:
            continue
        columns = row.split("\t", 11)
        if len(columns) != 12:
            raise RecognitionError("OCR_INVALID_OUTPUT")
        try:
            level, page, block, paragraph, line, word, x, y, w, h = map(int, columns[:10])
            confidence = Decimal(columns[10])
        except (ValueError, InvalidOperation):
            raise RecognitionError("OCR_INVALID_OUTPUT") from None
        if (not 1 <= level <= 5 or page != 1 or min(block, paragraph, line, word, x, y, w, h) < 0
                or x + w > width or y + h > height or not confidence.is_finite()
                or not -1 <= confidence <= 100):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        if level == 1:
            if page_seen or (x, y, w, h) != (0, 0, width, height):
                raise RecognitionError("OCR_INVALID_OUTPUT")
            page_seen = True
        if level != 5:
            continue
        text = columns[11]
        if not w or not h or min(block, paragraph, line, word) < 1:
            raise RecognitionError("OCR_INVALID_OUTPUT")
        if not text.strip():
            # Tesseract can emit whitespace word boxes for rules. Raw TSV retains
            # these regions; they are not recognised textual words.
            continue
        if len(tokens) >= max_words or len(text) > 4096:
            raise RecognitionError("OCR_OUTPUT_LIMIT")
        # Word-edge padding is not glyph ink. Keep the raw TSV unchanged while
        # deriving the same word text/fit as the engine's plain transcript.
        text = text.strip()
        tokens.append({"id": f"word-{len(tokens) + 1:06d}", "text": text, "page": 1,
                       "box": [x, y, w, h], "block": block, "paragraph": paragraph,
                       "line": line, "word": word, "confidence": str(confidence)})
    if not page_seen:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    return tokens


def validate_outputs(text, tsv, width, height, max_words=20_000):
    tokens = parse_tsv(tsv, width, height, max_words)
    # Both outputs must describe the same recognised words. The parser removes
    # only token-edge padding; internal splits, characters and order must match.
    if text.split() != [token["text"] for token in tokens]:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    return tokens


def initial_draft(recognition):
    fields = {name: {"raw": "", "value": None, "state": "MISSING", "origin": "NOT_EXTRACTED",
                     "evidence": [], "reason": "Structured field extraction is not yet available."}
              for name in ("supplier", "document_number", "document_date", "currency", "subtotal", "tax", "total")}
    return {"schema_version": 1, "document_kind": "UNKNOWN", "fields": fields,
            "tax_presentation": "UNKNOWN", "rows": [], "row_status": "UNSUPPORTED",
            "row_reason": "Line-item extraction is not yet available.", "recognition": recognition}
