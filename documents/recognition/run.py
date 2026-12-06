"""Standalone child entry point. No settings, ORM, credentials or network calls."""
import json
import os
from pathlib import Path
import resource
import signal
import sys
import time


def main():
    raster, workspace, specification = map(Path, sys.argv[1:4])
    task = json.loads(specification.read_text(encoding="ascii"))
    limits = task["limits"]
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.setitimer(signal.ITIMER_REAL, max(0.001, task["deadline"] - time.time()))
    resource.setrlimit(resource.RLIMIT_AS, (1024 ** 3, 1024 ** 3))
    resource.setrlimit(resource.RLIMIT_CPU, (limits["seconds"], limits["seconds"]))
    file_limit = max(limits["json_bytes"], limits.get("graphics_bytes", 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    from documents.recognition.evidence import RecognitionError
    from documents.recognition.tesseract import file_hash, recognise
    from documents.recognition.layout import build_pdf_layout, layout_plain_text
    from documents.extraction import extract

    result = {"status": "FAILED", "error": "OCR_FAILED"}
    try:
        text, tsv, evidence = recognise(raster, task["library"], task["tessdata"], task["raster"], limits)
        evidence["extraction"] = extract(evidence)
        contents = {"text.txt": text.encode("utf-8"), "words.tsv": tsv.encode("utf-8"),
                    "recognition.json": json.dumps(evidence, ensure_ascii=False, sort_keys=True).encode("utf-8")}
        graphics = workspace / "graphics.png"
        if task.get("source"):
            layout = build_pdf_layout(Path(task["source_path"]), raster, task["raster"], task["source"], limits, graphics)
            contents["layout.json"] = json.dumps(layout, ensure_ascii=False, sort_keys=True).encode("utf-8")
            if layout["state"] == "NATIVE":
                contents["layout.txt"] = layout_plain_text(layout).encode("utf-8")
                if len(contents["layout.txt"]) > limits["text_bytes"]:
                    raise RecognitionError("OCR_OUTPUT_LIMIT")
            if len(contents["layout.json"]) > limits["json_bytes"]:
                raise RecognitionError("OCR_OUTPUT_LIMIT")
        if len(contents["recognition.json"]) > limits["json_bytes"]:
            raise RecognitionError("OCR_OUTPUT_LIMIT")
        artifacts = {}
        for filename, content in contents.items():
            target = workspace / filename
            with target.open("xb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            artifacts[filename] = {"bytes": len(content), "sha256": file_hash(target)}
        if graphics.exists():
            count = graphics.stat().st_size
            if count > limits["graphics_bytes"]:
                raise RecognitionError("OCR_OUTPUT_LIMIT")
            artifacts["graphics.png"] = {"bytes": count, "sha256": file_hash(graphics)}
        result = {"status": "RECOGNISED", "artifacts": artifacts, "provenance": evidence["provenance"]}
    except RecognitionError as exc:
        result = {"status": "FAILED", "error": exc.code}
    except MemoryError:
        result = {"status": "FAILED", "error": "RESOURCE_LIMIT"}
    except (OSError, ValueError):
        result = {"status": "FAILED", "error": "OCR_FAILED"}
    (workspace / "result.json").write_text(json.dumps(result), encoding="ascii")


if __name__ == "__main__":
    main()
