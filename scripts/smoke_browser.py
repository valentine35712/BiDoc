#!/usr/bin/env python3
"""Optional Playwright/Chrome QA, using disposable accounts and source data only."""
import os
import csv
import hashlib
from io import StringIO
import json
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from smoke_foundation import BASE, check, command, running_server


def main():
    with TemporaryDirectory(prefix="bidoc-browser-qa-") as temporary:
        env = {**os.environ, "BIDOC_DATA_DIR": str(Path(temporary) / "private")}
        command(env, "setup_local", "--verbosity", "0")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        artifacts = Path(os.environ.get("BIDOC_QA_ARTIFACT_DIR", str(BASE / "output" / "qa" / "ocr-ui-2026-11-18")))
        artifacts.mkdir(parents=True, exist_ok=True)
        with running_server(env, port):
            result = subprocess.run([os.environ.get("BIDOC_NODE", "node"), str(BASE / "scripts" / "smoke_browser.mjs"),
                f"http://127.0.0.1:{port}", str(artifacts)], cwd=BASE, env=env,
                capture_output=True, text=True, timeout=150)
            print(result.stdout, end="")
            if result.returncode:
                print(result.stderr, end="")
            check(result.returncode == 0, "Browser workflow checks failed.")
            with ZipFile(artifacts / "reviewed-bundle.zip") as archive:
                check(set(archive.namelist()) == {"records.csv", "line_items.csv", "manifest.json", "IMPORT.txt"}, "Unexpected bundle members.")
                records = list(csv.DictReader(StringIO(archive.read("records.csv").decode())))
                rows = list(csv.DictReader(StringIO(archive.read("line_items.csv").decode())))
                manifest = json.loads(archive.read("manifest.json"))
                check(len(records) == 1 and records[0]["total"] == "18.80" and len(rows) == 2, "Captured CSV data differs from saved review.")
                check(len(manifest["excluded"]) > 0 and manifest["records"][0]["review"]["approved"], "Review/exclusion manifest is missing.")
                check(manifest["records"][0]["acknowledgments"], "The acknowledged discrepancy was not retained.")
                for name in ("records.csv", "line_items.csv"):
                    check(manifest["csv"][name]["sha256"] == hashlib.sha256(archive.read(name)).hexdigest(), "CSV manifest hash mismatch.")
            print("PASS: downloaded CSV values, row/revision linkage, approval/exclusions, discrepancy acknowledgment and manifest hashes.")


if __name__ == "__main__":
    main()
