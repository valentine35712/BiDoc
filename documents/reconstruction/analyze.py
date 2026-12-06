"""Bounded local geometry analysis using saved OCR, OpenCV and img2table."""
from bisect import bisect_left
from importlib.metadata import version
from io import BytesIO
import math
from pathlib import Path
import re
import shutil
from statistics import median
import unicodedata

from PIL import Image, ImageFont

from documents.extraction import COLUMN_ALIASES, LABELS
from documents.reconstruction.native import native_words
from documents.reconstruction.words import units_for
from documents.reconstruction.tables import labelled_table
from documents.reconstruction.scan_artwork import build_artwork,compact_marks
from documents.reconstruction.schema import FONT_FILE, MAX_PATCHES, MAX_RULES, UNIT, LayoutError, run_box, sha256, validate,validate_scan_evidence

ANALYZER = "saved-geometry-opencv-img2table-artwork/v6"


def fixed(value):return round(value*UNIT)


def rect_union(rectangles):
    x=min(rect[0] for rect in rectangles);y=min(rect[1] for rect in rectangles)
    return [x,y,max(rect[0]+rect[2] for rect in rectangles)-x,max(rect[1]+rect[3] for rect in rectangles)-y]


def overlap(a,b):
    return max(0,min(a[0]+a[2],b[0]+b[2])-max(a[0],b[0]))*max(0,min(a[1]+a[3],b[1]+b[3])-max(a[1],b[1]))


def group_lines(runs):
    if not runs:return []
    typical=median(run_box(run)[3] for run in runs)
    groups=[];small=[]
    for run in sorted(runs,key=lambda r:(run_box(r)[1],run_box(r)[0])):
        x,y,w,h=run_box(run);centre=y+h/2
        if h<.35*typical:
            small.append(run);continue
        candidates=[]
        for group in groups[-16:]:
            top,gh=group[0],group[1]
            intersection=max(0,min(y+h,top+gh)-max(y,top))
            if (min(gh,h)>=.35*max(gh,h) and intersection>=.5*min(gh,h)
                    and abs(top+gh/2-centre)<.55*max(gh,h)):
                candidates.append((abs(top+gh/2-centre),group))
        if candidates:
            match=min(candidates,key=lambda value:value[0])[1]
            match[2].append(run);match[3]=min(match[3],x);match[4]=max(match[4],x+w)
        else:groups.append([y,h,[run],x,x+w])
    # Short fragments cannot establish a baseline before ordinary words.
    # Retain every fragment, attaching only to a geometrically nearby line.
    groups.sort(key=lambda group:group[0]+group[1]/2)
    centres=[group[0]+group[1]/2 for group in groups];unmatched=[]
    for run in small:
        x,y,w,h=run_box(run);centre=y+h/2;index=bisect_left(centres,centre);candidates=[]
        for group in groups[max(0,index-8):index+8]:
            top,gh,_,left,right=group
            horizontal=max(0,left-x-w,x-right)
            if top-.15*gh<=centre<=top+1.15*gh and horizontal<=max(4*UNIT,2*gh):
                candidates.append((horizontal,abs(top+gh/2-centre),group))
        if candidates:
            match=min(candidates,key=lambda value:value[:2])[2]
            match[2].append(run);match[3]=min(match[3],x);match[4]=max(match[4],x+w)
        else:unmatched.append([y,h,[run],x,x+w])
    return [sorted(group[2],key=lambda r:run_box(r)[0])
            for group in sorted(groups+unmatched,key=lambda group:group[0]+group[1]/2)]


def explicit_table(runs,width,height,rules=None):
    return labelled_table(group_lines(runs),width,height,rules)


def table_candidates(rgb,runs,scale,reasons,width,height):
    from img2table.document import Image as TableImage
    from img2table.ocr._types import OCRData, OCRInstance
    records=[]
    for run in runs:
        x,y,w,h=[value/UNIT*scale for value in run_box(run)]
        records.append({"id":run["id"],"parent":f"line-{round(y/max(h,1))}","value":run["text"],"confidence":100,
                        "x1":round(x),"y1":round(y),"x2":round(x+w),"y2":round(y+h)})
    class SavedOCR(OCRInstance):
        def of(self,document):return OCRData({0:records})
    output=BytesIO();rgb.save(output,format="PNG")
    tables=[]
    try:
        native=TableImage(src=output.getvalue(),detect_rotation=False).extract_tables(ocr=SavedOCR(),borderless_tables=True,min_confidence=1,max_workers=1)
        for candidate in native[:16]:
            rows=list(candidate.content.values())
            if not rows or len(rows)<2 or max(map(len,rows))<2:continue
            if len({len(row) for row in rows})!=1:
                reasons.append({"code":"ambiguous_or_merged_table_cells","box":None});continue
            if len(rows)>11 or max(map(len,rows))>10:
                reasons.append({"code":"table_structure_outside_bounds","box":None});continue
            cells=[];seen_boxes=set();seen_ids=set();uncertain=False
            for r,row in enumerate(rows):
                for c,cell in enumerate(row):
                    bbox=cell.bbox
                    x1=max(0,min(width,bbox.x1/scale));y1=max(0,min(height,bbox.y1/scale))
                    x2=max(0,min(width,bbox.x2/scale));y2=max(0,min(height,bbox.y2/scale))
                    rect=[fixed(x1),fixed(y1),fixed(x2)-fixed(x1),fixed(y2)-fixed(y1)]
                    if rect[2]<=0 or rect[3]<=0:uncertain=True;continue
                    if tuple(rect) in seen_boxes:uncertain=True;break
                    seen_boxes.add(tuple(rect))
                    contained=[]
                    for run in runs:
                        rb=run_box(run)
                        fraction=overlap(rect,rb)/max(1,rb[2]*rb[3])
                        if fraction>.65:
                            if run["id"] in seen_ids:uncertain=True
                            seen_ids.add(run["id"]);contained.append(run["id"])
                        elif fraction>.15:uncertain=True
                    cells.append({"row":r,"column":c,"box":rect,"run_ids":contained})
            first=" ".join(run["text"].lower() for run in runs if run["id"] in {identity for cell in cells if cell["row"]==0 for identity in cell["run_ids"]})
            headings=sum(any(re.search(r'(?<!\w)'+re.escape(" ".join(alias))+r'(?!\w)',first) for alias in aliases) for aliases in COLUMN_ALIASES.values())
            # Aligned address cards and summary fields are not line-item tables.
            if headings<2:continue
            if uncertain:
                reasons.append({"code":"ambiguous_or_merged_table_cells","box":None});continue
            if not cells or not seen_ids:continue
            if (any(not cell['run_ids'] for cell in cells if cell['row']==0)
                    or any(sum(bool(cell['run_ids']) for cell in cells if cell['row']==r)<2 for r in range(1,len(rows)))
                    or any(len(group_lines([run for run in runs if run['id'] in cell['run_ids']]))>1 for cell in cells)):
                reasons.append({'code':'ambiguous_or_merged_table_cells','box':None});continue
            rect=rect_union([cell["box"] for cell in cells])
            if any(overlap(rect,table["box"])/max(1,min(rect[2]*rect[3],table["box"][2]*table["box"][3]))>.6 for table in tables):continue
            if any(identity in {identity for table in tables for cell in table["cells"] for identity in cell["run_ids"]} for identity in seen_ids):continue
            tables.append({"id":f"table-{len(tables)+1:03d}","box":rect,"rows":len(rows),"columns":max(map(len,rows)),"cells":cells,"method":"img2table-2.0.0-saved-ocr"})
    except (ValueError,IndexError,KeyError,TypeError,AttributeError):
        reasons.append({"code":"table_analysis_uncertain","box":None})
    return tables


def reading_structure(runs,tables,width,height,reasons,allow_columns=True):
    assigned={identity for table in tables for cell in table["cells"] for identity in cell["run_ids"]}
    remaining=[run for run in runs if run["id"] not in assigned]
    chunks=[]
    for line in group_lines(remaining):
        current=[]
        for run in line:
            if current:
                previous=run_box(current[-1]);rect=run_box(run)
                if rect[0]-previous[0]-previous[2]>.04*width*UNIT:chunks.append(current);current=[]
            current.append(run)
        if current:chunks.append(current)
    body=[rect_union([run_box(run) for run in chunk]) for chunk in chunks]
    body=[rect for rect in body if .18*height*UNIT<rect[1]<.85*height*UNIT and rect[2]<.65*width*UNIT]
    gaps=[]
    for step in range(25,76):
        x=width*UNIT*step/100
        left=[rect for rect in body if rect[0]+rect[2]<x-width*UNIT*.02]
        right=[rect for rect in body if rect[0]>x+width*UNIT*.02]
        crossing=[rect for rect in body if rect not in left and rect not in right]
        if not crossing and len(left)>=3 and len(right)>=3:
            lb=rect_union(left);rb=rect_union(right)
            if min(lb[1]+lb[3],rb[1]+rb[3])-max(lb[1],rb[1])>.2*height*UNIT:gaps.append(x)
    split=round(sum(gaps)/len(gaps)) if gaps and allow_columns else None
    columns=[{"id":"column-1","box":[0,0,split or width*UNIT,height*UNIT]}]
    if split:columns.append({"id":"column-2","box":[split,0,width*UNIT-split,height*UNIT]})
    blocks=[]
    spanning={run["id"] for chunk in chunks if (rect_union([run_box(run) for run in chunk])[2]>.65*width*UNIT)
              for run in chunk}
    for column in ["span"]+[item["id"] for item in columns]:
        selected=[]
        for run in remaining:
            x,y,w,h=run_box(run)
            # Header/footer position does not make a line span the columns.
            # Preserve separate metadata columns unless the geometry crosses
            # the gutter or establishes an actual page-wide chunk.
            belongs="span" if split and (x<split<x+w or run["id"] in spanning) else "column-2" if split and x+w/2>=split else "column-1"
            if belongs==column:selected.append(run)
        for line in group_lines(selected):
            bounds=rect_union([run_box(run) for run in line])
            blocks.append({"id":f"block-{len(blocks)+1:06d}","box":bounds,"run_ids":[run["id"] for run in line],"column":column})
    nodes=[{"type":"block","id":block["id"],"box":block["box"],"column":block["column"]} for block in blocks]
    for table in tables:
        x,y,w,h=table["box"]
        column="span" if split and x<split<x+w else "column-2" if split and x+w/2>=split else "column-1"
        nodes.append({"type":"table","id":table["id"],"box":table["box"],"column":column})
    if split:
        pending=[node for node in nodes if node["column"]!="span"];ordered=[]
        column_order=lambda node:(node["column"],node["box"][1],node["box"][0])
        def band_order(band):
            left=[node['box'] for node in band if node['column']=='column-1']
            right=[node['box'] for node in band if node['column']=='column-2']
            # Separate vertical sections (for example totals followed by notes)
            # follow the page from top to bottom. Concurrent columns read down.
            concurrent=any(min(a[1]+a[3],b[1]+b[3])-max(a[1],b[1])>=.35*min(a[3],b[3]) for a in left for b in right)
            return sorted(band,key=column_order if concurrent else lambda node:(node['box'][1],node['box'][0]))
        for span in sorted((node for node in nodes if node["column"]=="span"),key=lambda node:node["box"][1]):
            before=[node for node in pending if node["box"][1]+node["box"][3]<=span["box"][1]]
            ordered.extend(band_order(before));pending=[node for node in pending if node not in before]
            if any(node["box"][1]<span["box"][1]+span["box"][3] for node in pending):
                reasons.append({"code":"overlapping_spanning_reading_order_requires_inspection","box":span["box"]})
            ordered.append(span)
        ordered.extend(band_order(pending))
    else:ordered=sorted(nodes,key=lambda node:(node["box"][1],node["box"][0]))
    return columns,blocks,[{"type":node["type"],"id":node["id"]} for node in ordered]


def analyze(raster_path,source_path,evidence,native,graphics_path,font_path,workspace,identities):
    import cv2
    import numpy as np
    from reportlab.pdfbase.ttfonts import TTFont
    cv2.setNumThreads(1)
    workspace=Path(workspace);reasons=[]
    with Image.open(raster_path,formats=["PNG"]) as image:original=image.convert("RGB")
    width,height=original.size
    if (width,height)!=(evidence["raster"]["width"],evidence["raster"]["height"]):raise LayoutError("SOURCE_INTEGRITY")
    scale=min(1,math.sqrt(4_000_000/(width*height)))
    small=original.resize((round(width*scale),round(height*scale))) if scale<1 else original
    arr=np.asarray(small);gray=cv2.cvtColor(arr,cv2.COLOR_RGB2GRAY)
    binary=(gray<235).astype("uint8")*255
    rules=[];rulemask=np.zeros_like(binary)
    for horizontal in (True,False):
        kernel=(max(30,small.width//25),1) if horizontal else (1,max(30,small.height//35))
        mask=cv2.morphologyEx(binary,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,kernel))
        accepted=np.zeros_like(binary)
        contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x,y,w,h=cv2.boundingRect(contour)
            if (horizontal and h>max(8,w*.05)) or (not horizontal and w>max(8,h*.05)):continue
            accepted[y:y+h,x:x+w]=mask[y:y+h,x:x+w]
            pixels=arr[y:y+h,x:x+w][mask[y:y+h,x:x+w]>0]
            colour=np.median(pixels,axis=0).astype(int) if len(pixels) else [0,0,0]
            rules.append({"box":[fixed(x/scale),fixed(y/scale),fixed(min(width,(x+w)/scale))-fixed(x/scale),fixed(min(height,(y+h)/scale))-fixed(y/scale)],"fill":"#"+"".join(f"{v:02x}" for v in colour),"paint":not native})
        rulemask=cv2.bitwise_or(rulemask,accepted)
    if len(rules)>MAX_RULES:raise LayoutError("RECON_LIMIT")
    raw_runs=[]
    if native:
        raw_runs,uncertain=native_words(source_path,native)
        if uncertain:reasons.append({"code":"some_native_objects_could_not_be_split_into_verified_words","box":None})
    else:
        for token in evidence["tokens"]:
            x,y,w,h=token["box"]
            raw_runs.append({"id":token["id"],"text":token["text"],"quad":[[x,y],[x+w,y],[x+w,y+h],[x,y+h]],"fill":"#153b38","source_ids":[token["id"]]})
    font=ImageFont.truetype(str(font_path),1000)
    face=TTFont("BiDocGeometry",str(font_path)).face
    runs=[]
    for run in raw_runs:
        try:ink=list(font.getbbox(run["text"],anchor="ls",features=["-kern"]))
        except KeyError:ink=list(font.getbbox(run["text"],anchor="ls"))
        if ink[2]<=ink[0] or ink[3]<=ink[1]:raise LayoutError()
        if any(ord(char) not in face.charToGlyph for char in run["text"]):reasons.append({"code":"font_does_not_cover_recognised_characters","box":None})
        if any(unicodedata.bidirectional(char) in ("R","AL","AN") or unicodedata.category(char).startswith("M") for char in run["text"]):
            reasons.append({"code":"text_shaping_outside_printed_english_profile","box":None})
        runs.append({**run,"quad":[[fixed(value) for value in point] for point in run["quad"]],"ink":ink,"origin":"NATIVE" if native else "OCR"})
    patches=[]
    def add_patch(box,kind,source=None):
        filename=f"patch-{len(patches):03d}.png";target=workspace/filename
        if source:shutil.copyfile(source,target)
        else:
            x,y,w,h=box;original.crop((x,y,x+w,y+h)).save(target,format="PNG")
        raw=target.read_bytes()
        patches.append({"file":filename,"box":[fixed(value) for value in box],"sha256":sha256(raw),"bytes":len(raw),"kind":kind})
    if native:
        add_patch([0,0,width,height],"NATIVE_ARTWORK",graphics_path)
        # Native PDFs may encode each letter as a separate object. A large
        # rounded letter is not a logo: test containment against whole words.
        whole_words,_=units_for(runs,font)
        brands=compact_marks(gray,whole_words,scale,width,height)
        if len(brands)+len(patches)>MAX_PATCHES:raise LayoutError('RECON_LIMIT')
        for box in brands:
            retained=[]
            for run in runs:
                rb=[value/UNIT for value in run_box(run)]
                if overlap(box,rb)<.90*rb[2]*rb[3]:retained.append(run)
            runs=retained;add_patch(box,'SOURCE_REGION')
        scan_artwork=None
    else:
        runs,patch,scan_artwork,scan_reasons=build_artwork(original,runs,small,scale,workspace,evidence['raster']['sha256'])
        patches=[patch];reasons.extend(scan_reasons)
        for rule in rules:rule['paint']=False
    words,word_limited=units_for(runs,font)
    if word_limited:reasons.append({'code':'native_word_units_require_inspection','box':None})
    proposal_reasons=[]
    tables=table_candidates(small,words,scale,proposal_reasons,width,height) if words else []
    fallback=explicit_table(words,width,height,rules)
    if fallback and not fallback.get('overflow') and not fallback.get('uncertain'):tables=[fallback]
    else:reasons.extend(proposal_reasons)
    if fallback and fallback.get('uncertain'):
        tables=[];reasons.append({'code':'labelled_table_association_uncertain','box':None})
    if fallback and fallback.get('overflow'):
        tables=[];reasons.append({'code':'more_than_ten_table_rows','box':None})
    if len(tables)>1:reasons.append({'code':'multiple_tables_outside_single_table_envelope','box':None})
    tables=tables[:8]
    columns,blocks,order=reading_structure(words,tables,width,height,reasons,allow_columns=not (fallback and fallback.get('overflow')))
    by_word={word['id']:word for word in words}
    for block in blocks:block['run_ids']=[identity for word in block['run_ids'] for identity in by_word[word]['run_ids']]
    for table in tables:
        for cell in table['cells']:cell['run_ids']=[identity for word in cell['run_ids'] for identity in by_word[word]['run_ids']]
    missing_glyphs=any(reason["code"] in ("font_does_not_cover_recognised_characters","text_shaping_outside_printed_english_profile","source_regions_overlap_visible_text","source_text_coverage_too_low") for reason in reasons)
    large_patch=not native and any(patch["kind"]!="SCANNED_ARTWORK" and patch["box"][2]*patch["box"][3]>.6*width*height*UNIT**2 for patch in patches)
    status="UNSUPPORTED" if missing_glyphs or large_patch or (not runs and np.any(binary)) else "EMPTY" if not runs else "PARTIAL" if reasons else "SUPPORTED"
    if not runs and np.any(binary):reasons.append({"code":"no_reconstructable_text","box":None})
    if large_patch:reasons.append({"code":"source_region_too_large_for_visible_text_reconstruction","box":None})
    shutil.copyfile(font_path,workspace/FONT_FILE);font_raw=(workspace/FONT_FILE).read_bytes()
    data={"schema_version":3,"profile":"bidoc-reconstruction/v3",**identities,
          "coordinate_system":{"unit":"1/1000 raster pixel","origin":"top-left","pdf_dpi":144},
          "font":{"file":FONT_FILE,"sha256":sha256(font_raw),"bytes":len(font_raw),"name":"DejaVu Sans"},
          "versions":{"analyzer":ANALYZER,"reportlab":version("reportlab"),"pillow":version("Pillow"),"pdfium":version("pypdfium2"),"opencv":version("opencv-contrib-python"),"img2table":version("img2table"),
                      "renderer_sha256":sha256(Path(__file__).with_name("render_v3.py").read_bytes())},
          "status":status,"reasons":reasons[:256],"runs":runs,"word_units":words,"scan_artwork":scan_artwork,"rules":rules,"patches":patches,"tables":tables,"columns":columns,"blocks":blocks,"reading_order":order}
    validate(data);validate_scan_evidence(data,evidence)
    return data
