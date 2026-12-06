"""Independently bounded trusted client child; no Django setup/database access."""
import os
from pathlib import Path
import resource
import signal
import sys
import time

from documents.llm.config import (CALL_SECONDS, REQUEST_BYTES, ProviderError, canonical, digest, load_configuration,
                                  read_private, strict_json, write_private)
from documents.llm.schema import SCHEMA_SHA256, PROMPT_VERSION
from documents.llm.transport import alarm, exchange, parse_message


def main(arguments=None):
    task_path, output_path = map(Path, arguments or sys.argv[1:])
    resource.setrlimit(resource.RLIMIT_AS, (512*1024**2, 512*1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (40, 40))
    resource.setrlimit(resource.RLIMIT_FSIZE, (256*1024, 256*1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    signal.signal(signal.SIGALRM, alarm)
    signal.setitimer(signal.ITIMER_REAL, CALL_SECONDS+5)
    result = {"status": "FAILED", "error": "LLM_CONFIG", "metadata": {}}
    raw = b""
    try:
        task = strict_json(read_private(task_path.parent, task_path.name, 8192))
        root = Path(task["data_dir"])
        profile = load_configuration(root, task["account_id"])
        if profile.fingerprint != task["configuration_fingerprint"] or task["schema_sha256"] != SCHEMA_SHA256 or task["prompt_version"] != PROMPT_VERSION:
            raise ProviderError("LLM_CONFIG_CHANGED")
        body = read_private(root, task["request_path"], REQUEST_BYTES)
        if digest(body) != task["request_sha256"]:
            raise ProviderError("LLM_INPUT_CHANGED")
        key_raw = read_private(root, profile.values["key_reference"], 4096)
        if digest(key_raw) != profile.values["key_sha256"]:
            raise ProviderError("LLM_CONFIG_CHANGED")
        key = key_raw.decode("ascii")
        if any(ord(c) < 33 or ord(c) > 126 for c in key) or key_raw in body:
            raise ProviderError("LLM_CONFIG")
        if load_configuration(root, task["account_id"]).fingerprint != profile.fingerprint:
            raise ProviderError("LLM_CONFIG_CHANGED")
        raw, metadata, error = exchange(body, key, min(task["deadline"], time.time()+CALL_SECONDS))
        result["metadata"] = metadata
        if not error:
            _, parsed, error = parse_message(raw)
            result["metadata"].update(parsed)
        result.update(status="FAILED" if error else "SUCCEEDED", error=error or "")
    except ProviderError as exc:
        result["error"] = exc.code
        result["metadata"].update(exc.metadata)
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, TimeoutError):
        result["error"] = "LLM_PROTOCOL"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    if raw:
        write_private(output_path, "response.json", raw)
        result["response"] = {"bytes": len(raw), "sha256": digest(raw)}
    write_private(output_path, "result.json", canonical(result))


if __name__ == "__main__":
    main()
