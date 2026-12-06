"""Separate, fenced layout jobs. Financial revisions and approval are not rewritten."""
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from documents.duplicates import touch_collection
from documents.models import Asset,Document,LayoutReplay,LayoutSnapshot,ProcessingAttempt
from documents.recognition.evidence import validate_outputs
from documents.recognition.layout import validate_layout
from documents.recognition.presentation import FONT_PATH
from documents.recognition.workflow import raster_identity,source_identity
from documents.reconstruction.schema import FONT_FILE,LayoutError,canonical,parse,sha256,validate,validate_scan_evidence
from documents.review import current_document,editable,verify_assets
from documents.services import WorkflowError
from documents.storage import controlled_path,make_directory,open_verified
from documents.worker import ERRORS,still_claimed,stop_child

OUTPUTS={"layout.json":("REC_JSON","application/json"),"reconstructed.pdf":("REC_PDF","application/pdf"),
         "preview.png":("REC_PNG","image/png"),"manifest.json":("REC_MAN","application/json"),FONT_FILE:("REC_FONT","font/ttf")}


def descriptor(asset):
    with open_verified(asset):pass
    return {"asset_id":str(asset.id),"relative_path":asset.relative_path,"bytes":asset.byte_count,"sha256":asset.sha256}


def resolve_input(attempt,name,item):
    """Materialise claim-local paths; persisted jobs survive directory relocation."""
    if name=="font" and attempt.kind=="LAYOUT_RECONSTRUCTION":
        raw=FONT_PATH.read_bytes()
        if len(raw)!=item["bytes"] or sha256(raw)!=item["sha256"]:raise LayoutError("RECON_RENDERER_CHANGED")
        return {"path":str(FONT_PATH),"bytes":len(raw),"sha256":item["sha256"]}
    candidates=Asset.objects.filter(document_id=attempt.document_id,byte_count=item["bytes"],sha256=item["sha256"])
    if "asset_id" in item:
        asset=candidates.get(pk=item["asset_id"],relative_path=item["relative_path"])
    else:
        # The first engineering checkpoint stored absolute paths. Resolve only
        # matching document-owned asset records, never open the historical path.
        matches=[asset for asset in candidates if item.get("path","").endswith("/"+asset.relative_path)]
        if len(matches)!=1:raise LayoutError("SOURCE_INTEGRITY")
        asset=matches[0]
    with open_verified(asset):pass
    return {"path":str(controlled_path(asset.relative_path)),"bytes":asset.byte_count,"sha256":asset.sha256}


def create_inputs(document):
    verify_assets(document)
    refs=document.current_revision.payload["recognition"]
    source=document.assets.get(role="SOURCE")
    raster=document.assets.get(pk=refs["raster_id"],role="RASTER")
    evidence=document.assets.get(pk=refs["evidence_asset_id"],role="OCR_JSON")
    inputs={"source":descriptor(source),"raster":descriptor(raster),"evidence":descriptor(evidence)}
    with open_verified(evidence) as handle:data=parse(handle.read())
    text_asset=document.assets.get(pk=refs["text_asset_id"],role="OCR_TEXT")
    tsv_asset=document.assets.get(pk=refs["tsv_asset_id"],role="OCR_TSV")
    with open_verified(text_asset) as handle:text=handle.read().decode("utf-8")
    with open_verified(tsv_asset) as handle:tsv=handle.read().decode("utf-8")
    tokens=validate_outputs(text,tsv,raster.width,raster.height,settings.BIDOC_OCR_MAX_WORDS)
    if canonical(tokens)!=canonical(data["tokens"]) or canonical(data["raster"])!=canonical(raster_identity(raster)):
        raise WorkflowError("The saved recognition geometry is inconsistent. Restore it before reconstructing.")
    identities={"source":source_identity(source),"raster":raster_identity(raster),
                "recognition":{"attempt_id":refs["attempt_id"],"evidence_asset_id":str(evidence.id),"evidence_sha256":evidence.sha256,
                               "native_asset_sha256":None}}
    if refs.get("layout_asset_id"):
        native=document.assets.get(pk=refs["layout_asset_id"],role="LAY_JSON")
        with open_verified(native) as handle:layout=validate_layout(parse(handle.read()),identities["raster"],identities["source"])
        if layout["state"]=="NATIVE":
            graphics=document.assets.get(pk=refs["graphics_asset_id"],role="LAY_GFX")
            if graphics.sha256!=layout["graphics"]["sha256"]:raise WorkflowError("The saved source artwork changed.")
            inputs.update(native=descriptor(native),graphics=descriptor(graphics))
            identities["recognition"]["native_asset_sha256"]=native.sha256
    raw=FONT_PATH.read_bytes()
    inputs["font"]={"kind":"bundled-font","bytes":len(raw),"sha256":sha256(raw)}
    return evidence,inputs,identities


def snapshot_assets(snapshot,verify_files=True):
    data=validate(snapshot.payload)
    assets={Path(asset.relative_path).name:asset for asset in snapshot.attempt.assets.filter(role__startswith="REC_")}
    required={"layout.json",FONT_FILE,"manifest.json"}|{patch["file"] for patch in data["patches"]}
    if data["status"]!="UNSUPPORTED":required|={"reconstructed.pdf","preview.png"}
    if set(assets)!=required or assets["layout.json"].sha256!=snapshot.layout_sha256 or sha256(canonical(data))!=snapshot.layout_sha256:
        raise LayoutError("SOURCE_INTEGRITY")
    for name,item in [(FONT_FILE,data["font"]),*((patch["file"],patch) for patch in data["patches"])]:
        if (assets[name].sha256,assets[name].byte_count)!=(item["sha256"],item["bytes"]):raise LayoutError("SOURCE_INTEGRITY")
    if verify_files:
        for asset in assets.values():
            with open_verified(asset):pass
    return assets


def request_reconstruction(document_id,owner,version,snapshot=None):
    document=current_document(document_id,owner);editable(document,version)
    if snapshot is not None:
        if snapshot.document_id!=document.id:raise WorkflowError("The saved layout is unavailable.")
        assets=snapshot_assets(snapshot)
        inputs={name:descriptor(asset) for name,asset in assets.items() if name not in ("reconstructed.pdf","preview.png","manifest.json")}
        identities={name:snapshot.payload[name] for name in ("source","raster","recognition")}
        source=document.assets.get(role="SOURCE")
        if source.sha256!=identities["source"]["sha256"]:raise WorkflowError("The source identity changed.")
        with open_verified(source):pass
        expected={name:asset.sha256 for name,asset in assets.items() if name in ("layout.json","reconstructed.pdf","preview.png")}
        configuration={"mode":"rebuild","snapshot_id":str(snapshot.id),"inputs":inputs,"identities":identities,"expected":expected}
        evidence=snapshot.recognition_asset
    else:
        evidence,inputs,identities=create_inputs(document)
        configuration={"mode":"create","snapshot_id":str(uuid.uuid4()),"inputs":inputs,"identities":identities}
    with transaction.atomic():
        document=current_document(document_id,owner);editable(document,version)
        if document.source_sha256!=identities["source"]["sha256"]:raise WorkflowError("The source changed. Reload before reconstructing.")
        if snapshot is None and document.current_revision.payload["recognition"]["evidence_asset_id"]!=str(evidence.id):
            raise WorkflowError("Recognition changed. Reload before reconstructing.")
        sequence=(document.attempts.aggregate(value=Max("sequence"))["value"] or 0)+1
        attempt=ProcessingAttempt.objects.create(document=document,sequence=sequence,kind="LAYOUT_REBUILD" if snapshot else "LAYOUT_RECONSTRUCTION",
            input_asset=evidence,base_revision=document.current_revision,source_sha256=document.source_sha256,configuration=configuration)
        document.lock_version+=1;document.save(update_fields=["lock_version","updated_at"])
        touch_collection(owner.pk)
    return attempt


def artifacts(attempt,relative,result):
    import struct
    metadata=result["artifacts"]
    if type(metadata) is not dict or len(metadata)>40:raise LayoutError()
    if not {"layout.json",FONT_FILE,"manifest.json"}<=set(metadata):raise LayoutError()
    assets=[];contents={};total=0
    for name,item in metadata.items():
        if type(item) is not dict or set(item)!={"bytes","sha256"}:raise LayoutError()
        if name not in OUTPUTS and not re.fullmatch(r"patch-[0-9]{3}\.png",name):raise LayoutError()
        role,mime=OUTPUTS.get(name,("REC_GFX","image/png"))
        count=item["bytes"];total+=count
        if type(count) is not int or not 0<count<=80*1024**2 or total>80*1024**2:raise LayoutError("RECON_LIMIT")
        if role in ("REC_JSON","REC_MAN") and count>8*1024**2:raise LayoutError("RECON_LIMIT")
        asset=Asset(document_id=attempt.document_id,attempt=attempt,role=role,relative_path=relative+"/"+name,byte_count=count,sha256=item["sha256"],mime_type=mime)
        with open_verified(asset) as handle:
            if role in ("REC_JSON","REC_MAN"):contents[name]=parse(handle.read())
            elif mime=="image/png":
                header=handle.read(24)
                if len(header)!=24 or header[:16]!=b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":raise LayoutError()
                asset.width,asset.height=struct.unpack(">II",header[16:24])
            elif role=="REC_PDF" and handle.read(5)!=b"%PDF-":raise LayoutError()
        assets.append(asset)
    expected=attempt.configuration["identities"]
    data=validate(contents["layout.json"],**expected)
    if attempt.kind=='LAYOUT_RECONSTRUCTION' and data['schema_version']==3 and data['scan_artwork'] is not None:
        evidence_input=resolve_input(attempt,'evidence',attempt.configuration['inputs']['evidence'])
        validate_scan_evidence(data,parse(Path(evidence_input['path']).read_bytes()))
    if sha256(canonical(data))!=metadata["layout.json"]["sha256"]:raise LayoutError()
    filenames={"layout.json",FONT_FILE,"manifest.json"}|{patch["file"] for patch in data["patches"]}
    if data["status"]!="UNSUPPORTED":filenames|={"reconstructed.pdf","preview.png"}
    if filenames!=set(metadata):raise LayoutError()
    for patch in data["patches"]:
        if metadata[patch["file"]]!={"bytes":patch["bytes"],"sha256":patch["sha256"]}:raise LayoutError()
    if metadata[FONT_FILE]!={"bytes":data["font"]["bytes"],"sha256":data["font"]["sha256"]}:raise LayoutError()
    font_input=attempt.configuration["inputs"]["font" if attempt.kind=="LAYOUT_RECONSTRUCTION" else FONT_FILE]
    if metadata[FONT_FILE]!={"bytes":font_input["bytes"],"sha256":font_input["sha256"]}:raise LayoutError("SOURCE_INTEGRITY")
    for asset in assets:
        if asset.role=="REC_PNG" and (asset.width,asset.height)!=(data["raster"]["width"],data["raster"]["height"]):raise LayoutError()
        if asset.role=="REC_GFX":
            patch=next(patch for patch in data["patches"] if patch["file"]==Path(asset.relative_path).name)
            if (asset.width*1000,asset.height*1000)!=(patch["box"][2],patch["box"][3]):raise LayoutError()
    manifest=contents["manifest.json"]
    if type(manifest) is not dict or set(manifest)!={"profile","status","machine_reconstruction","human_reviewed","source","raster","recognition","versions","layout_sha256","font","patches","reasons","verification","files"}:raise LayoutError()
    if manifest["layout_sha256"]!=metadata["layout.json"]["sha256"] or manifest["human_reviewed"] is not False or manifest["machine_reconstruction"] is not True:raise LayoutError()
    for key in ("profile","status","source","raster","recognition","versions","font","patches","reasons"):
        if canonical(manifest[key])!=canonical(data[key]):raise LayoutError()
    if canonical(manifest["files"])!=canonical({name:item for name,item in metadata.items() if name!="manifest.json"}):raise LayoutError()
    verification=manifest["verification"]
    expected_characters=sum(len("".join(run["text"].split())) for run in data["runs"])
    if (type(verification) is not dict or set(verification)!={"visible_characters","expected_characters"}
            or any(type(value) is not int or value<0 for value in verification.values())
            or verification["expected_characters"]!=expected_characters
            or data["status"]!="UNSUPPORTED" and verification["visible_characters"]<expected_characters):raise LayoutError()
    return assets,data


def publish(attempt,assets,data,result,failure):
    with transaction.atomic():
        if not still_claimed(attempt):return False,failure or "INTERRUPTED"
        document=Document.objects.get(pk=attempt.document_id)
        comparisons=None
        if not failure and attempt.kind=="LAYOUT_REBUILD":
            replay=result.get("replay")
            if type(replay) is not dict or set(replay)!={"layout_equal","pdf_equal","preview_equal"} or any(type(value) is not bool for value in replay.values()):
                failure="RECON_INVALID"
            else:
                hashes={Path(asset.relative_path).name:asset.sha256 for asset in assets}
                expected=attempt.configuration["expected"]
                comparisons={key:hashes.get(name)==expected.get(name) for key,name in (("layout_equal","layout.json"),("pdf_equal","reconstructed.pdf"),("preview_equal","preview.png"))}
                if replay!=comparisons:failure="RECON_INVALID"
        if not failure:
            for asset in assets:asset.save(force_insert=True)
            if attempt.kind=="LAYOUT_RECONSTRUCTION":
                LayoutSnapshot.objects.create(id=attempt.configuration["snapshot_id"],document=document,attempt=attempt,
                    recognition_asset=attempt.input_asset,payload=data,layout_sha256=sha256(canonical(data)))
            else:
                if not all(comparisons.values()):failure="RECON_REPLAY_MISMATCH"
                LayoutReplay.objects.create(attempt=attempt,snapshot_id=attempt.configuration["snapshot_id"],result=comparisons)
        attempt.status,attempt.error_code=("FAILED",failure) if failure else ("SUCCEEDED","")
        attempt.claim_token,attempt.finished_at=None,timezone.now()
        attempt.save(update_fields=["status","error_code","claim_token","finished_at"])
        document.lock_version+=1;document.save(update_fields=["lock_version","updated_at"])
        touch_collection(document.owner_id)
    return True,failure


def run_reconstruction(attempt,should_stop=lambda:False):
    relative=f"attempts/{attempt.document_id}/{attempt.id}/{attempt.claim_token}"
    workspace=make_directory(relative)
    task={**attempt.configuration,"deadline":attempt.deadline_at.timestamp()}
    failure,assets,data,result,child=None,[],None,{},None
    try:
        if not still_claimed(attempt):raise LayoutError("INTERRUPTED")
        task["inputs"]={name:resolve_input(attempt,name,item) for name,item in task["inputs"].items()}
        task_path=workspace/"task.json"
        fd=os.open(task_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"wb") as handle:handle.write(canonical(task))
        child=subprocess.Popen([sys.executable,"-m","documents.reconstruction.run",str(task_path),str(workspace)],cwd=settings.BASE_DIR,
            env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8","OMP_THREAD_LIMIT":"1","OMP_NUM_THREADS":"1","OPENBLAS_NUM_THREADS":"1"},
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        while child.poll() is None:
            if should_stop() or not still_claimed(attempt):failure="INTERRUPTED";break
            if timezone.now()>=attempt.deadline_at:failure="TIMEOUT";break
            time.sleep(.1)
        else:
            if child.returncode:failure="RESOURCE_LIMIT" if child.returncode in (-signal.SIGKILL,-signal.SIGXCPU,-signal.SIGXFSZ) else "TIMEOUT" if child.returncode==-signal.SIGALRM else "RECON_FAILED"
        if child:stop_child(child);child=None
        if not failure:
            path=workspace/"result.json"
            if not path.is_file() or path.stat().st_size>16384:raise LayoutError()
            result=parse(path.read_bytes())
            if result.get("status")=="FAILED":failure=result["error"] if result["error"] in ERRORS else "RECON_FAILED"
            elif result.get("status")=="RECONSTRUCTED":assets,data=artifacts(attempt,relative,result)
            else:raise LayoutError()
    except LayoutError as exc:failure=exc.code
    except (OSError,ValueError,TypeError,KeyError,AttributeError,Asset.DoesNotExist):failure="RECON_FAILED"
    finally:
        if child:stop_child(child)
    committed,failure=publish(attempt,assets,data,result,failure)
    if not committed:
        ProcessingAttempt.objects.filter(pk=attempt.pk,status="CANCELLED",finished_at__isnull=True).update(finished_at=timezone.now())
    if not committed or (failure and not assets):shutil.rmtree(workspace,ignore_errors=True)
    return committed and not failure
