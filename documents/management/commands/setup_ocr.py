import hashlib
import os
from pathlib import Path
import tempfile
from urllib.error import URLError
from urllib.request import urlopen

from django.conf import settings
from django.core.management import BaseCommand, CommandError

from documents.recognition.config import MODEL_BYTES, MODEL_SHA256, MODEL_URL


class Command(BaseCommand):
    help = "Acquire or verify the pinned English Tesseract model. No document data is sent."

    def handle(self, *args, **options):
        root = Path(settings.BIDOC_TESSDATA_DIR)
        if not root.is_absolute() or any(part.is_symlink() for part in (root, *root.parents)):
            raise CommandError("Choose an absolute, nonsymlinked BIDOC_TESSDATA_DIR.")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = root / "eng.traineddata"
        if target.exists():
            with target.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if target.stat().st_size != MODEL_BYTES or digest != MODEL_SHA256:
                raise CommandError("Existing English model does not match the lock. Move it aside before running setup_ocr again.")
        else:
            fd, temporary = tempfile.mkstemp(prefix="eng-", dir=root)
            try:
                digest, count = hashlib.sha256(), 0
                with os.fdopen(fd, "wb") as output, urlopen(MODEL_URL, timeout=30) as response:
                    while chunk := response.read(64 * 1024):
                        count += len(chunk)
                        if count > MODEL_BYTES:
                            raise CommandError("Model download exceeds the locked size.")
                        digest.update(chunk)
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                if count != MODEL_BYTES or digest.hexdigest() != MODEL_SHA256:
                    raise CommandError("Model download failed hash verification; nothing was installed.")
                os.replace(temporary, target)
            except (OSError, URLError) as exc:
                raise CommandError("Could not download the English model. Check the connection and retry setup_ocr.") from exc
            finally:
                Path(temporary).unlink(missing_ok=True)
        self.stdout.write(self.style.SUCCESS("English OCR model verified (tessdata_fast 4.1.0, SHA-256 pinned)."))
        if not Path(settings.BIDOC_TESSERACT_LIBRARY).is_file():
            self.stdout.write("Install Ubuntu libtesseract5 before running local OCR.")
