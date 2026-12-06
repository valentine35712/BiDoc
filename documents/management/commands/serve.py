import os
import signal
import socket
import subprocess
import sys
import time

from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command
from django.core.wsgi import get_wsgi_application

from waitress import create_server


class Command(BaseCommand):
    help = "Supervise the loopback web server and one serial processing worker."

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=8000)
        parser.add_argument("--web-only", action="store_true", help="Internal web process; run serve normally to include the worker.")

    def handle(self, *args, **options):
        port = options["port"]
        if not 1 <= port <= 65535:
            raise CommandError("Port must be between 1 and 65535.")
        call_command("doctor", stdout=self.stdout)
        if not options["web_only"]:
            return self.supervise(port)
        try:
            server = create_server(
                get_wsgi_application(), host="127.0.0.1", port=port, threads=4,
                ident="BiDoc", expose_tracebacks=False, channel_timeout=30,
                max_request_body_size=12 * 1024 * 1024,
                clear_untrusted_proxy_headers=True,
            )
        except OSError as exc:
            raise CommandError("Cannot bind the local port. Stop the other server or choose --port.") from exc
        self.stdout.write(self.style.SUCCESS(f"BiDoc: http://127.0.0.1:{port}/ (Ctrl+C to stop)"))
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        finally:
            server.close()

    def supervise(self, port):
        # Diagnose the common bind error before starting a worker.
        try:
            with socket.socket() as check:
                check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                check.bind(("127.0.0.1", port))
        except OSError as exc:
            raise CommandError("Cannot bind the local port. Stop the other server or choose --port.") from exc
        stopping = False

        def stop(signum, frame):
            nonlocal stopping
            stopping = True

        previous = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
        children = []
        failure = False
        env = {**os.environ, "BIDOC_DATA_DIR": str(settings.BIDOC_DATA_DIR), "PYTHONUNBUFFERED": "1"}
        try:
            for arguments in (["worker"], ["serve", "--web-only", "--port", str(port)]):
                children.append(subprocess.Popen([sys.executable, str(settings.BASE_DIR / "manage.py"), *arguments],
                                                 cwd=settings.BASE_DIR, env=env, start_new_session=True))
            self.stdout.write(self.style.SUCCESS(f"BiDoc web + worker: http://127.0.0.1:{port}/ (Ctrl+C to stop)"))
            while not stopping:
                if any(child.poll() is not None for child in children):
                    failure = True
                    break
                time.sleep(0.2)
        finally:
            for child in children:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGTERM)
            for child in children:
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=3)
            for s, handler in previous.items():
                signal.signal(s, handler)
        if failure:
            raise CommandError("A supervised process exited. Both services have stopped; inspect startup diagnostics and restart.")

