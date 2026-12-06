import signal
import time

from django.core.management import BaseCommand, CommandError
from django.db import OperationalError

from documents.services import cleanup_orphans, finish_deletions, purge_rejected_sources
from documents.worker import claim_next, recover_expired, run_attempt, worker_lock


class Command(BaseCommand):
    help = "Run one serial source-preparation and OCR worker for this private workspace."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one queued attempt, then exit.")

    def handle(self, *args, **options):
        stopping = False

        def stop(signum, frame):
            nonlocal stopping
            stopping = True

        previous = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            with worker_lock():
                try:
                    cleanup_orphans()
                except OSError:
                    self.stderr.write("Private orphan cleanup is incomplete; it will be retried on restart.")
                self.stdout.write("BiDoc serial worker ready.")
                last_export_cleanup = time.monotonic()
                while not stopping:
                    try:
                        if time.monotonic() - last_export_cleanup >= 60:
                            from documents.exports import recover_exports
                            try:
                                recover_exports()
                            except OSError:
                                self.stderr.write("Private export cleanup is incomplete; access remains restricted.")
                            last_export_cleanup = time.monotonic()
                        recover_expired()
                        purge_rejected_sources()
                        finish_deletions()
                        attempt = claim_next()
                        if attempt:
                            run_attempt(attempt, lambda: stopping)
                            finish_deletions()
                    except OperationalError:
                        self.stderr.write("Database busy; worker will retry. No result was reported as successful.")
                    if options["once"]:
                        break
                    time.sleep(0.3)
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)
