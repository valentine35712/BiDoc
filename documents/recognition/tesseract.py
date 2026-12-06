"""Small Tesseract 5 C-API adapter. Called only inside a resource-limited child."""
import ctypes
import hashlib
from pathlib import Path

from documents.recognition.config import ADAPTER_VERSION, MODEL_BYTES, MODEL_SHA256
from documents.recognition.evidence import HEADER, RecognitionError, validate_outputs


def file_hash(path):
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def recognise(raster, library, tessdata, expected_raster, limits):
    from PIL import Image

    model = Path(tessdata) / "eng.traineddata"
    try:
        if model.stat().st_size != MODEL_BYTES or file_hash(model) != MODEL_SHA256:
            raise RecognitionError("OCR_MODEL_INTEGRITY")
    except OSError:
        raise RecognitionError("OCR_MODEL_MISSING") from None
    try:
        engine_hash = file_hash(library)
        engine = ctypes.CDLL(str(library))
    except OSError:
        raise RecognitionError("OCR_ENGINE_MISSING") from None
    if file_hash(raster) != expected_raster["sha256"]:
        raise RecognitionError("SOURCE_INTEGRITY")

    def bind(name, result, arguments):
        function = getattr(engine, name)
        function.restype, function.argtypes = result, arguments
        return function

    pointer, integer, string = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p
    try:
        version = bind("TessVersion", string, [])().decode("ascii")
        if not version.startswith("5."):
            raise RecognitionError("OCR_ENGINE_MISSING")
        create = bind("TessBaseAPICreate", pointer, [])
        delete = bind("TessBaseAPIDelete", None, [pointer])
        initialise = bind("TessBaseAPIInit2", integer, [pointer, string, string, integer])
        segmentation = bind("TessBaseAPISetPageSegMode", None, [pointer, integer])
        set_image = bind("TessBaseAPISetImage", None, [pointer, pointer, integer, integer, integer, integer])
        set_resolution = bind("TessBaseAPISetSourceResolution", None, [pointer, integer])
        recognise_page = bind("TessBaseAPIRecognize", integer, [pointer, pointer])
        text_output = bind("TessBaseAPIGetUTF8Text", pointer, [pointer])
        tsv_output = bind("TessBaseAPIGetTsvText", pointer, [pointer, integer])
        free_text = bind("TessDeleteText", None, [pointer])
    except (AttributeError, UnicodeError):
        raise RecognitionError("OCR_ENGINE_MISSING") from None
    libc = ctypes.CDLL(None)
    libc.strnlen.restype, libc.strnlen.argtypes = ctypes.c_size_t, [pointer, ctypes.c_size_t]

    def read_output(address, maximum):
        if not address:
            raise RecognitionError("OCR_INVALID_OUTPUT")
        try:
            count = libc.strnlen(address, maximum + 1)
            if count > maximum:
                raise RecognitionError("OCR_OUTPUT_LIMIT")
            return ctypes.string_at(address, count).decode("utf-8", errors="strict")
        except UnicodeError:
            raise RecognitionError("OCR_INVALID_OUTPUT") from None
        finally:
            free_text(address)

    Image.MAX_IMAGE_PIXELS = limits["max_pixels"]
    with Image.open(raster, formats=["PNG"]) as image:
        width, height = image.size
        if (width, height) != (expected_raster["width"], expected_raster["height"]) or width * height > limits["max_pixels"]:
            raise RecognitionError("SOURCE_INTEGRITY")
        pixels = image.convert("L").tobytes()
    pixel_buffer = ctypes.create_string_buffer(pixels)
    handle = create()
    if not handle:
        raise RecognitionError("RESOURCE_LIMIT")
    try:
        if initialise(handle, str(tessdata).encode(), b"eng", 1):
            raise RecognitionError("OCR_MODEL_INTEGRITY")
        segmentation(handle, 3)  # Automatic page segmentation without orientation detection.
        set_image(handle, pixel_buffer, width, height, 1, width)
        set_resolution(handle, 144)
        if recognise_page(handle, None):
            raise RecognitionError("OCR_FAILED")
        text = read_output(text_output(handle), limits["text_bytes"])
        # The C API returns TSV rows; its CLI renderer adds this standard header.
        tsv = HEADER + "\n" + read_output(tsv_output(handle, 0), limits["tsv_bytes"])
        if len(tsv.encode("utf-8")) > limits["tsv_bytes"]:
            raise RecognitionError("OCR_OUTPUT_LIMIT")
        tokens = validate_outputs(text, tsv, width, height, limits["max_words"])
    finally:
        delete(handle)
    provenance = {"adapter": ADAPTER_VERSION, "engine": "Tesseract", "engine_version": version,
                  "library_sha256": engine_hash, "model_sha256": MODEL_SHA256,
                  "language": "eng", "psm": 3, "oem": 1, "assumed_dpi": 144,
                  "profile": "automatic-page/v1", "threads": 1}
    return text, tsv, {"schema_version": 1, "raster": expected_raster,
                       "tokens": tokens, "provenance": provenance, "empty": not bool(tokens)}
