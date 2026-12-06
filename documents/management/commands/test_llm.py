"""Explicit operator-only paid/quota-consuming diagnostic, never run at startup."""
from datetime import datetime, timezone
import os
import signal
import subprocess
import sys
import time
import uuid

from django.conf import settings
from django.core.management import BaseCommand, CommandError

from documents.llm.config import ProviderError, canonical, digest, load_configuration, read_private, strict_json, write_private
from documents.llm.schema import PROMPT_VERSION, SCHEMA_SHA256, input_text, request_body, validate_candidates
from documents.llm.transport import parse_message
from documents.storage import make_directory
from documents.worker import ERRORS


def fictional_evidence():
    lines = ["INVOICE", "Fictional Sample Traders", "Invoice number: TEST-001", "Date: 2026-11-19", "Currency: USD", "Total USD 10.00"]
    tokens = []
    for row, text in enumerate(lines, 1):
        x = 20
        for column, word in enumerate(text.split(), 1):
            width = len(word)*8
            tokens.append({"id": f"word-{len(tokens)+1:06d}", "text": word, "page": 1, "box": [x, row*30, width, 14],
                           "block": 1, "paragraph": 1, "line": row, "word": column, "confidence": "100"})
            x += width+8
    return {"raster": {"id": "00000000-0000-0000-0000-000000000001", "attempt_id": "00000000-0000-0000-0000-000000000002",
                       "sha256": "0"*64, "width": 800, "height": 1000, "page": 1}, "tokens": tokens}


class Command(BaseCommand):
    help = "Send one fictional OCR sample to the configured provider and validate actual source-linked candidates. May incur charges."

    def add_arguments(self, parser):
        parser.add_argument("--confirm-provider-charge", action="store_true", help="Authorise one fictional-text call that may consume provider quota/money.")

    def handle(self, *args, **options):
        if not options["confirm_provider_charge"]:
            raise CommandError("This command makes one hosted request that may be billed. Explicitly pass --confirm-provider-charge to authorise the fictional sample.")
        try:
            profile = load_configuration(settings.BIDOC_DATA_DIR)
        except ProviderError:
            raise CommandError("Configure hosted assistance for an account first. No request was made.") from None
        self.stdout.write(f"Authorised fictional sample: {profile.public()['destination']} · {profile.public()['model']}. One call; no automatic retries.")
        relative = f"llm/diagnostics/{uuid.uuid4()}"
        workspace = make_directory(relative)
        evidence = fictional_evidence()
        body = request_body(input_text(evidence))
        write_private(workspace, "request.json", body)
        task = {"data_dir": str(settings.BIDOC_DATA_DIR), "account_id": profile.account_id,
                "configuration_fingerprint": profile.fingerprint, "schema_sha256": SCHEMA_SHA256, "prompt_version": PROMPT_VERSION,
                "request_path": relative+"/request.json", "request_sha256": digest(body), "deadline": time.time()+40}
        write_private(workspace, "task.json", canonical(task))
        child = subprocess.Popen([sys.executable, "-m", "documents.llm.run", str(workspace/"task.json"), str(workspace)],
            cwd=settings.BASE_DIR, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        outcome, usage, validated = "LLM_PROVIDER", {}, False
        try:
            child.wait(timeout=40)
            result = strict_json(read_private(workspace, "result.json", 8192))
            outcome = result.get("error") or "SUCCEEDED"
            if outcome == "SUCCEEDED":
                raw = read_private(workspace, "response.json", 32768)
                parsed, metadata, failure = parse_message(raw)
                usage = metadata.get("usage", {})
                if failure:
                    outcome = failure
                else:
                    record, _ = validate_candidates(parsed, evidence)
                    validated = all(record["fields"][name]["state"] == "PRESENT" for name in ("supplier", "currency", "total"))
                    if not validated:
                        outcome = "LLM_INVALID_OUTPUT"
        except (ProviderError, OSError, KeyError, TypeError, ValueError):
            outcome = "LLM_INVALID_OUTPUT"
        except subprocess.TimeoutExpired:
            outcome = "LLM_TIMEOUT"
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=3)
        diagnostic = {"configuration_fingerprint": profile.fingerprint, "tested_at": datetime.now(timezone.utc).isoformat(),
                      "outcome": outcome, "usage": usage, "contract_validated": validated, "fictional_only": True, "protocol": profile.public()["protocol"]}
        write_private(settings.BIDOC_DATA_DIR, "llm/diagnostic.json", canonical(diagnostic))
        if outcome != "SUCCEEDED":
            raise CommandError(ERRORS.get(outcome, "Hosted diagnostic failed; private artifacts were retained."))
        self.stdout.write("Fictional live extraction contract passed. Usage: "+str(usage)+". Monetary cost is unknown; no document was created or approved.")
