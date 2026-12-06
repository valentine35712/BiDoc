"""Refine verified native objects into words using actual PDF character geometry."""
import ctypes
import math

from documents.reconstruction.schema import LayoutError, sha256


def native_words(path, layout):
    import pypdfium2 as pdfium
    from pypdfium2 import raw
    if sha256(path.read_bytes())!=layout["source"]["sha256"]:raise LayoutError("SOURCE_INTEGRITY")
    width,height=layout["raster"]["width"],layout["raster"]["height"]
    result=[];uncertain=False
    with pdfium.PdfDocument(path) as pdf:
        page=pdf[0]
        textpage=page.get_textpage()
        try:
            objects=[obj for obj in page.get_objects(max_depth=0) if obj.type==raw.FPDF_PAGEOBJ_TEXT]
            objects=[obj for obj in objects if setattr(obj,"textpage",textpage) is None and obj.extract().strip()]
            if len(objects)!=len(layout["runs"]) or textpage.count_chars()>1_048_576:raise LayoutError("SOURCE_INTEGRITY")
            lookup={ctypes.cast(obj.raw,ctypes.c_void_p).value:[] for obj in objects}
            for index in range(textpage.count_chars()):
                obj=raw.FPDFText_GetTextObject(textpage,index)
                pointer=ctypes.cast(obj,ctypes.c_void_p).value if obj else None
                if pointer in lookup:
                    code=raw.FPDFText_GetUnicode(textpage,index)
                    lookup[pointer].append((index,chr(code) if code else ""))
            left,bottom,right,top=page.get_bbox()
            def device(x,y):
                dx,dy=ctypes.c_int(),ctypes.c_int()
                if not raw.FPDF_PageToDevice(page,0,0,width,height,0,x,y,dx,dy):raise LayoutError()
                return dx.value,dy.value
            origin=device(left,bottom);horizontal=device(right,bottom);vertical=device(left,top)
            def mapped(x,y):
                u,v=(x-left)/(right-left),(y-bottom)/(top-bottom)
                return [origin[i]+u*(horizontal[i]-origin[i])+v*(vertical[i]-origin[i]) for i in (0,1)]
            for obj,parent in zip(objects,layout["runs"]):
                if obj.extract().strip()!=parent["text"]:raise LayoutError("SOURCE_INTEGRITY")
                characters=lookup[ctypes.cast(obj.raw,ctypes.c_void_p).value]
                tl,tr,_,bl=parent["quad"]
                u=[tr[i]-tl[i] for i in (0,1)];v=[bl[i]-tl[i] for i in (0,1)]
                axis_aligned=(min(abs(u[0]),abs(u[1]))<.01 and min(abs(v[0]),abs(v[1]))<.01)
                if "".join(char for _,char in characters).strip()!=parent["text"] or not axis_aligned:
                    result.append({**parent,"source_ids":[parent["id"]]});uncertain=True;continue
                u=[value/math.hypot(*u) for value in u];v=[value/math.hypot(*v) for value in v]
                groups=[];current=[]
                for index,char in characters:
                    if char.isspace():
                        if current:groups.append(current);current=[]
                    else:current.append((index,char))
                if current:groups.append(current)
                for count,group in enumerate(groups,1):
                    points=[]
                    for index,_ in group:
                        l,b,r,t=textpage.get_charbox(index)
                        points.extend(mapped(x,y) for x,y in ((l,b),(l,t),(r,b),(r,t)))
                    sx=[sum((point[i]-tl[i])*u[i] for i in (0,1)) for point in points]
                    sy=[sum((point[i]-tl[i])*v[i] for i in (0,1)) for point in points]
                    x1,x2,y1,y2=min(sx),max(sx),min(sy),max(sy)
                    if x2-x1<.1 or y2-y1<.1:uncertain=True;continue
                    quad=[[round(tl[i]+x*u[i]+y*v[i],6) for i in (0,1)] for x,y in ((x1,y1),(x2,y1),(x2,y2),(x1,y2))]
                    result.append({"id":parent["id"]+f"-word-{count:03d}","text":"".join(char for _,char in group),"quad":quad,
                                   "fill":parent["fill"],"source_ids":[parent["id"]+f":{group[0][0]}:{group[-1][0]}"]})
        finally:textpage.close();page.close()
    return result,uncertain
