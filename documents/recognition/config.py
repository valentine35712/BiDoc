"""Pinned English model and the deliberately small initial recognition profile."""
from pathlib import Path

MODEL_SHA256 = "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2"
MODEL_BYTES = 4_113_088
MODEL_URL = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/eng.traineddata"
ADAPTER_VERSION = "tesseract-capi/v2"


def recognition_config():
    return {"adapter": ADAPTER_VERSION, "language": "eng", "psm": 3, "oem": 1,
            "profile": "automatic-page/v1", "model_sha256": MODEL_SHA256,
            "coordinate_system": "normalised-raster-pixels", "assumed_dpi": 144}


def availability(library, tessdata):
    if not Path(library).is_absolute() or not Path(library).is_file():
        return "The Tesseract library is missing. Install Ubuntu libtesseract5."
    model = Path(tessdata) / "eng.traineddata"
    if not Path(tessdata).is_absolute() or not model.is_file():
        return "The English OCR model is missing. Run: python manage.py setup_ocr"
    if model.stat().st_size != MODEL_BYTES:
        return "The English OCR model has an unexpected size. Run setup_ocr to verify it."
    return None
