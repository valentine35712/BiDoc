"""Visible selectable text from a saved fixed-coordinate snapshot, never new OCR."""
from importlib.metadata import version
from io import BytesIO
from pathlib import Path

from PIL import Image

from documents.reconstruction.schema import FONT_FILE, UNIT, LayoutError, canonical, sha256, validate


def render_pdf(data, resources, output):
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.utils import ImageReader
    validate(data)
    if (version("reportlab")!=data["versions"]["reportlab"] or version("Pillow")!=data["versions"]["pillow"]
            or sha256(Path(__file__).read_bytes())!=data["versions"]["renderer_sha256"]):
        raise LayoutError("RECON_RENDERER_CHANGED")
    font=Path(resources)/FONT_FILE
    raw=font.read_bytes()
    if sha256(raw)!=data["font"]["sha256"] or len(raw)!=data["font"]["bytes"]:raise LayoutError("SOURCE_INTEGRITY")
    pdfmetrics.registerFont(TTFont("BiDocSaved",str(font)))
    width,height=data["raster"]["width"],data["raster"]["height"]
    ratio=72/144
    pdf=canvas.Canvas(str(output),pagesize=(width*ratio,height*ratio),invariant=1,pageCompression=1)
    pdf.setTitle("BiDoc machine reconstruction - "+data["status"].lower()+" - unreviewed")
    pdf.setAuthor("BiDoc")
    pdf.setSubject("Derived as-recognised working copy. Original and financial corrections are separate.")
    def colour(fill):return tuple(int(fill[i:i+2],16)/255 for i in (1,3,5))
    for rule in data["rules"]:
        if rule["paint"]:
            x,y,w,h=[value/UNIT for value in rule["box"]]
            pdf.setFillColorRGB(*colour(rule["fill"]))
            pdf.rect(x*ratio,(height-y-h)*ratio,w*ratio,h*ratio,stroke=0,fill=1)
    for patch in data["patches"]:
        raw=(Path(resources)/patch["file"]).read_bytes()
        if len(raw)!=patch["bytes"] or sha256(raw)!=patch["sha256"]:raise LayoutError("SOURCE_INTEGRITY")
        x,y,w,h=[value/UNIT for value in patch["box"]]
        pdf.drawImage(ImageReader(BytesIO(raw)),x*ratio,(height-y-h)*ratio,width=w*ratio,height=h*ratio,mask="auto")
    for run in data["runs"]:
        tl,tr,_,bl=[[value/UNIT for value in point] for point in run["quad"]]
        left,top,right,bottom=run["ink"]
        u=[(tr[i]-tl[i])/(right-left) for i in (0,1)]
        v=[(bl[i]-tl[i])/(bottom-top) for i in (0,1)]
        pdf.saveState()
        pdf.transform(ratio*u[0],-ratio*u[1],-ratio*v[0],ratio*v[1],
                      ratio*(tl[0]-u[0]*left-v[0]*top),ratio*(height-tl[1]+u[1]*left+v[1]*top))
        pdf.setFillColorRGB(*colour(run["fill"]))
        obj=pdf.beginText(0,0);obj.setFont("BiDocSaved",1000);obj.setTextRenderMode(0)
        obj.textOut(run["text"]);pdf.drawText(obj)
        pdf.restoreState()
    pdf.showPage();pdf.save()


def render_preview(pdf_path, output, width, height):
    import pypdfium2 as pdfium
    with pdfium.PdfDocument(pdf_path) as pdf:
        if len(pdf)!=1:raise LayoutError()
        page=pdf[0]
        try:
            bitmap=page.render(scale=2)
            try:
                image=bitmap.to_pil().convert("RGB")
                if image.size!=(width,height):raise LayoutError()
                image.save(output,format="PNG")
            finally:bitmap.close()
        finally:page.close()


def semantic_nodes(data):
    runs={run["id"]:run for run in data["runs"]}
    blocks={block["id"]:block for block in data["blocks"]}
    tables={table["id"]:table for table in data["tables"]}
    result=[]
    for node in data["reading_order"]:
        if node["type"]=="block":
            block=blocks[node["id"]]
            result.append({"type":"block","text":" ".join(runs[identity]["text"] for identity in block["run_ids"]),"box":block["box"]})
        else:
            table=tables[node["id"]]
            lookup={(cell["row"],cell["column"]):cell for cell in table["cells"]}
            result.append({"type":"table","rows":[[" ".join(runs[identity]["text"] for identity in lookup.get((row,col),{}).get("run_ids",[]))
                for col in range(table["columns"])] for row in range(table["rows"])],"box":table["box"]})
    return result
