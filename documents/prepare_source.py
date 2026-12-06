"""Bounded decoder entry point. Deliberately imports no Django/application secrets."""
import json
import math
import os
from pathlib import Path
import resource
import signal
import sys
import time


def main():
    source, output = Path(sys.argv[1]), Path(sys.argv[2])
    seconds, max_pixels, max_output = map(int, sys.argv[3:6])
    # Default SIGALRM terminates even during native decoding, after worker death too.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    deadline = float(sys.argv[6]) if len(sys.argv) > 6 else time.time() + seconds
    signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline - time.time()))
    resource.setrlimit(resource.RLIMIT_AS, (1024 ** 3, 1024 ** 3))
    resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (max_output, max_output))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    # Only the two supported image decoders are used, after streaming byte limits.
    import hashlib
    import warnings
    from PIL import Image, ImageOps
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    class Rejected(Exception):
        pass

    Image.MAX_IMAGE_PIXELS = max_pixels
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    result = {"status": "FAILED", "error": "DECODE_FAILED"}
    try:
        if source.suffix.lower() == ".pdf":
            try:
                pdf = pdfium.PdfDocument(source)
            except pdfium.PdfiumError as exc:
                if exc.err_code == raw.FPDF_ERR_PASSWORD:
                    raise Rejected("ENCRYPTED_PDF")
                raise Rejected("CORRUPT_SOURCE")
            with pdf:
                if raw.FPDF_GetSecurityHandlerRevision(pdf) != -1:
                    raise Rejected("ENCRYPTED_PDF")
                if len(pdf) != 1:
                    raise Rejected("PAGE_LIMIT")
                page = pdf[0]
                try:
                    width, height = page.get_size()
                    if (not all(math.isfinite(x) and x > 0 for x in (width, height))
                            or math.ceil(width * 2) * math.ceil(height * 2) > max_pixels):
                        raise Rejected("PIXEL_LIMIT")
                    bitmap = page.render(scale=2, fill_color=(255, 255, 255, 255))
                    try:
                        image = bitmap.to_pil().convert("RGB")
                    finally:
                        bitmap.close()
                finally:
                    page.close()
        else:
            with Image.open(source, formats=["PNG", "JPEG"]) as original:
                expected = "PNG" if source.suffix.lower() == ".png" else "JPEG"
                if original.format != expected:
                    raise Rejected("CORRUPT_SOURCE")
                if getattr(original, "n_frames", 1) != 1:
                    raise Rejected("PAGE_LIMIT")
                if original.width * original.height > max_pixels:
                    raise Rejected("PIXEL_LIMIT")
                original.load()
                upright = ImageOps.exif_transpose(original)
                rgba = upright.convert("RGBA")
                background = Image.new("RGBA", rgba.size, "white")
                image = Image.alpha_composite(background, rgba).convert("RGB")
        if image.width * image.height > max_pixels:
            raise Rejected("PIXEL_LIMIT")
        # New pixel buffer strips EXIF/XMP/ICC/comments from the served preview.
        clean = Image.frombytes("RGB", image.size, image.tobytes())
        target = output / "page.png"
        clean.save(target, format="PNG")
        if target.stat().st_size > max_output:
            raise Rejected("OUTPUT_LIMIT")
        with target.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        result = {"status": "READY", "sha256": digest, "bytes": target.stat().st_size,
                  "width": clean.width, "height": clean.height,
                  "pillow": Image.__version__, "pdfium": str(pdfium.PDFIUM_INFO),
                  "pypdfium2": str(pdfium.PYPDFIUM_INFO)}
    except Rejected as exc:
        result = {"status": "REJECTED", "error": str(exc)}
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        result = {"status": "REJECTED", "error": "PIXEL_LIMIT"}
    except (OSError, ValueError, SyntaxError):
        result = {"status": "REJECTED", "error": "CORRUPT_SOURCE"}
    except MemoryError:
        result = {"status": "FAILED", "error": "RESOURCE_LIMIT"}
    if result["status"] != "READY":
        (output / "page.png").unlink(missing_ok=True)
    (output / "result.json").write_text(json.dumps(result), encoding="ascii")


if __name__ == "__main__":
    main()
