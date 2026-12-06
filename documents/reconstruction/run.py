"""Deadline-bounded local layout create/replay child, without settings or ORM."""
import hashlib
import os
from pathlib import Path
import resource
import signal
import shutil
import sys
import time

from documents.reconstruction.schema import FONT_FILE, MAX_JSON_BYTES, LayoutError, canonical, parse, sha256, validate


def file_hash(path):
    with path.open("rb") as handle:return hashlib.file_digest(handle,"sha256").hexdigest()


def main():
    task_path,workspace=map(Path,sys.argv[1:])
    if task_path.stat().st_size>32768:raise LayoutError()
    task=parse(task_path.read_bytes())
    os.umask(0o077)
    signal.signal(signal.SIGALRM,signal.SIG_DFL)
    signal.setitimer(signal.ITIMER_REAL,max(.001,task["deadline"]-time.time()))
    resource.setrlimit(resource.RLIMIT_AS,(1024**3,1024**3))
    resource.setrlimit(resource.RLIMIT_CPU,(60,60))
    resource.setrlimit(resource.RLIMIT_FSIZE,(80*1024**2,80*1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE,(64,64));resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    result={"status":"FAILED","error":"RECON_FAILED"}
    try:
        for name,item in task["inputs"].items():
            path=Path(item["path"])
            if path.is_symlink() or path.stat().st_size!=item["bytes"] or file_hash(path)!=item["sha256"]:raise LayoutError("SOURCE_INTEGRITY")
        if task["mode"]=="create":
            from documents.recognition.layout import validate_layout
            from documents.reconstruction.analyze import analyze
            evidence=parse(Path(task["inputs"]["evidence"]["path"]).read_bytes())
            native=None
            if "native" in task["inputs"]:
                native=validate_layout(parse(Path(task["inputs"]["native"]["path"]).read_bytes()),task["identities"]["raster"],task["identities"]["source"])
                if native["state"]!="NATIVE":native=None
            data=analyze(Path(task["inputs"]["raster"]["path"]),Path(task["inputs"]["source"]["path"]),evidence,native,
                Path(task["inputs"]["graphics"]["path"]) if native else None,Path(task["inputs"]["font"]["path"]),workspace,task["identities"])
        elif task["mode"]=="rebuild":
            data=validate(parse(Path(task["inputs"]["layout.json"]["path"]).read_bytes()))
            for patch in data["patches"]:
                shutil.copyfile(task["inputs"][patch["file"]]["path"],workspace/patch["file"])
            shutil.copyfile(task["inputs"][FONT_FILE]["path"],workspace/FONT_FILE)
        else:raise LayoutError()
        (workspace/"layout.json").write_bytes(canonical(data))
        files=["layout.json",FONT_FILE]+[patch["file"] for patch in data["patches"]]
        verification={"visible_characters":0,"expected_characters":sum(len("".join(run["text"].split())) for run in data["runs"])}
        if data["status"]!="UNSUPPORTED":
            from documents.reconstruction.renderer import render_pdf
            from documents.reconstruction.render import render_preview
            import pypdfium2 as pdfium
            render_pdf(data,workspace,workspace/"reconstructed.pdf")
            render_preview(workspace/"reconstructed.pdf",workspace/"preview.png",data["raster"]["width"],data["raster"]["height"])
            with pdfium.PdfDocument(workspace/"reconstructed.pdf") as pdf:
                page=pdf[0];textpage=page.get_textpage()
                try:
                    text=textpage.get_text_range();verification["visible_characters"]=len("".join(text.split()))
                    if verification["visible_characters"] < verification["expected_characters"]:raise LayoutError("RECON_INVALID")
                finally:textpage.close();page.close()
            files.extend(("reconstructed.pdf","preview.png"))
        manifest={"profile":data["profile"],"status":data["status"],"machine_reconstruction":True,"human_reviewed":False,
                  "source":data["source"],"raster":data["raster"],"recognition":data["recognition"],"versions":data["versions"],
                  "layout_sha256":file_hash(workspace/"layout.json"),"font":data["font"],"patches":data["patches"],"reasons":data["reasons"],
                  "verification":verification,"files":{name:{"sha256":file_hash(workspace/name),"bytes":(workspace/name).stat().st_size} for name in sorted(files)}}
        (workspace/"manifest.json").write_bytes(canonical(manifest));files.append("manifest.json")
        if sum((workspace/name).stat().st_size for name in files)>80*1024**2:raise LayoutError("RECON_LIMIT")
        artifacts={name:{"bytes":(workspace/name).stat().st_size,"sha256":file_hash(workspace/name)} for name in sorted(files)}
        replay=None
        if task["mode"]=="rebuild":
            replay={"layout_equal":artifacts["layout.json"]["sha256"]==task["expected"]["layout.json"],
                    "pdf_equal":artifacts.get("reconstructed.pdf",{}).get("sha256")==task["expected"].get("reconstructed.pdf"),
                    "preview_equal":artifacts.get("preview.png",{}).get("sha256")==task["expected"].get("preview.png")}
        result={"status":"RECONSTRUCTED","artifacts":artifacts,"verification":verification,"replay":replay}
    except LayoutError as exc:result={"status":"FAILED","error":exc.code}
    except MemoryError:result={"status":"FAILED","error":"RESOURCE_LIMIT"}
    except Exception:result={"status":"FAILED","error":"RECON_FAILED"}
    (workspace/"result.json").write_bytes(canonical(result))


if __name__=="__main__":main()
