#!/usr/bin/env python3
"""Verify deletion with fabricated uploads in a fresh, disposable workspace only."""
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory

from smoke_foundation import BASE, check, command, running_server


def main():
    artifacts = Path(os.environ["BIDOC_QA_ARTIFACT_DIR"])
    artifacts.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="bidoc-delete-qa-") as temporary:
        env = {**os.environ, "BIDOC_DATA_DIR": str(Path(temporary) / "private")}
        command(env, "setup_local", "--verbosity", "0")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        with running_server(env, port):
            result = subprocess.run([
                os.environ.get("BIDOC_NODE", "node"), str(BASE / "scripts/smoke_delete_browser.mjs"),
                f"http://127.0.0.1:{port}", str(artifacts),
            ], cwd=BASE, env=env, capture_output=True, text=True, timeout=150)
            print(result.stdout, end="")
            if result.returncode:
                print(result.stderr, end="")
            check(result.returncode == 0, "Disposable deletion browser checks failed.")
        remaining = command(env, "shell", "-c", "from documents.models import Document; import json; print(json.dumps(list(Document.objects.values_list('original_filename', flat=True))))")
        check(json.loads(remaining.strip().splitlines()[-1]) == ["keep-this-receipt.pdf"], "Deletion affected the wrong document or failed to clear the selected one.")
        audit = command(env, "verify_storage", "--json")
        (artifacts / "storage-audit.json").write_text(audit)
        print("PASS: selected fixture purged, unrelated fixture retained, stopped storage audit passed; disposable workspace removed.")


if __name__ == "__main__":
    main()
