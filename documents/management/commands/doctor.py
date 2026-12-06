from pathlib import Path
import signal
import stat
import subprocess
import sys

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.management import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from config.runtime import local_secret, prepare_runtime
from documents.recognition.config import availability


def check_layout_dependencies():
    try:
        preflight=subprocess.run([sys.executable,'-m','documents.reconstruction.preflight'],cwd=settings.BASE_DIR,
            env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1'},
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=12)
    except subprocess.TimeoutExpired:
        raise CommandError('The layout startup check timed out. Try again when the computer is less busy.') from None
    except OSError:
        raise CommandError('The layout startup check could not start. Check the project Python environment.') from None
    if preflight.returncode in (-signal.SIGALRM,-signal.SIGXCPU):
        raise CommandError('The layout startup check timed out. Try again when the computer is less busy.')
    if preflight.returncode:
        raise CommandError('The layout dependency check failed. Verify the locked requirements and Ubuntu libxcb1, libgl1 and libglib2.0-0t64; see README.md.')


class Command(BaseCommand):
    help = "Check private storage, migrations, owner, decoding dependencies and static assets."

    def add_arguments(self, parser):
        parser.add_argument("--require-ocr", action="store_true")

    def handle(self, *args, **options):
        prepare_runtime(settings.BASE_DIR, str(settings.BIDOC_DATA_DIR))
        local_secret(settings.BIDOC_DATA_DIR)
        executor = MigrationExecutor(connection)
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
        if plan:
            raise CommandError("Database migrations are pending. Run: python manage.py setup_local")
        database = Path(settings.DATABASES["default"]["NAME"])
        if database.is_file() and stat.S_IMODE(database.stat().st_mode) & 0o077:
            raise CommandError("The private database has shared permissions. Set its mode to 600.")
        users = get_user_model().objects.all()
        if not users.filter(is_active=True).exists():
            self.stdout.write("No active accounts yet. Create your account at /signup/ after starting the app.")
        elif not any(user.has_usable_password() for user in users.filter(is_active=True)):
            raise CommandError("An account needs a usable password. Run: python manage.py changepassword USERNAME")
        try:
            static_ready = (
                (settings.STATIC_ROOT / "staticfiles.json").is_file()
                and all(staticfiles_storage.exists(staticfiles_storage.stored_name(name)) for name in ("bidoc.css", "documents.js", "icons.svg", "fonts/DejaVuSans.ttf"))
            )
        except (ValueError, OSError):
            static_ready = False
        if not static_ready:
            raise CommandError("Packaged static files are missing. Run: python manage.py setup_local")
        try:
            from PIL import Image
            import pypdfium2
        except (ImportError, OSError) as exc:
            raise CommandError("Image/PDF decoding dependencies are unavailable. Install requirements.txt in the project environment.") from exc
        check_layout_dependencies()
        self.stdout.write(self.style.SUCCESS("Startup checks passed: private storage, database, accounts, static files, image/PDF decoders."))
        problem = availability(settings.BIDOC_TESSERACT_LIBRARY, settings.BIDOC_TESSDATA_DIR)
        if problem and options["require_ocr"]:
            raise CommandError(problem)
        self.stdout.write(problem or "Local OCR, financial review, duplicates, reviewed CSV bundles and saved reconstruction/PDF output are available. Optional hosted assistance requires private configuration and a live check. Independent accuracy and release verification remain unfinished.")

