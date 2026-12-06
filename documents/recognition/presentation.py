"""Source-positioned OCR text, derived from verified immutable word geometry."""
from functools import lru_cache
from pathlib import Path
import re

from PIL import ImageFont

from documents.recognition.evidence import RecognitionError

FONT_PATH = Path(__file__).resolve().parents[2] / "static" / "fonts" / "DejaVuSans.ttf"
FONT_SIZE = 1000
TOKEN_ID = re.compile(r"word-[0-9]{6}\Z")


@lru_cache(maxsize=1)
def layout_font():
    return ImageFont.truetype(str(FONT_PATH), size=FONT_SIZE)


def positioned_words(evidence, raster, max_words=20_000):
    """Fit each word into its saved box without reflow, regrouping or new OCR.

    The same local font is used for measurement and browser rendering. Font
    identity approximates the original; source coordinates and text stay intact.
    All numbers used in SVG attributes are derived from validated integers.
    """
    page = evidence.get("raster", {})
    if (page.get("id") != str(raster.id) or page.get("sha256") != raster.sha256
            or page.get("width") != raster.width or page.get("height") != raster.height
            or not raster.width or not raster.height):
        raise RecognitionError("SOURCE_INTEGRITY")
    tokens = evidence.get("tokens")
    if not isinstance(tokens, list) or len(tokens) > max_words:
        raise RecognitionError("OCR_INVALID_OUTPUT")
    font, runs, seen, metrics = layout_font(), [], set(), {}
    for token in tokens:
        if not isinstance(token, dict):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        identity, text, box = token.get("id"), token.get("text"), token.get("box")
        if (not isinstance(identity, str) or not TOKEN_ID.fullmatch(identity) or identity in seen
                or not isinstance(text, str) or not text.strip() or len(text) > 4096
                or not isinstance(box, list) or len(box) != 4 or any(type(value) is not int for value in box)):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        x, y, width, height = box
        if (min(x, y) < 0 or min(width, height) <= 0 or x + width > raster.width or y + height > raster.height
                or any(ord(character) < 32 for character in text)):
            raise RecognitionError("OCR_INVALID_OUTPUT")
        seen.add(identity)
        if text not in metrics:
            metrics[text] = font.getbbox(text, anchor="ls")
        left, top, right, bottom = metrics[text]
        if right <= left or bottom <= top:
            raise RecognitionError("OCR_INVALID_OUTPUT")
        scale_x, scale_y = width / (right - left), height / (bottom - top)
        runs.append({"id": identity, "text": text, "box": box,
                     "x": x, "y": y, "width": width, "height": height,
                     "text_x": -left, "text_y": -top,
                     "transform": f"translate({x} {y}) scale({scale_x:.9f} {scale_y:.9f})"})
    return runs


def native_layout_words(layout):
    """Use validated PDF quadrilaterals, including their reading direction."""
    font, words = layout_font(), []
    for run in layout["runs"]:
        left, top, right, bottom = font.getbbox(run["text"], anchor="ls")
        if right <= left or bottom <= top:
            raise RecognitionError("OCR_INVALID_OUTPUT")
        tl, tr, br, bl = run["quad"]
        matrix = [(tr[0]-tl[0])/(right-left), (tr[1]-tl[1])/(right-left),
                  (bl[0]-tl[0])/(bottom-top), (bl[1]-tl[1])/(bottom-top), *tl]
        words.append({**run, "quad_values": ",".join(str(v) for point in run["quad"] for v in point),
                      "text_x": -left, "text_y": -top,
                      "transform": "matrix(" + " ".join(f"{v:.9f}" for v in matrix) + ")"})
    return words
