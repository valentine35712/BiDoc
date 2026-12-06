"""Visible text over versioned cached source artwork; saved glyph evidence stays separate."""
from importlib.metadata import version
from io import BytesIO
from pathlib import Path

from documents.reconstruction.schema import FONT_FILE,UNIT,LayoutError,sha256,validate


def render_pdf(data,resources,output):
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.utils import ImageReader
    validate(data)
    if data['schema_version']!=3:raise LayoutError()
    if (version('reportlab')!=data['versions']['reportlab'] or version('Pillow')!=data['versions']['pillow']
            or sha256(Path(__file__).read_bytes())!=data['versions']['renderer_sha256']):raise LayoutError('RECON_RENDERER_CHANGED')
    font=Path(resources)/FONT_FILE;raw=font.read_bytes()
    if len(raw)!=data['font']['bytes'] or sha256(raw)!=data['font']['sha256']:raise LayoutError('SOURCE_INTEGRITY')
    pdfmetrics.registerFont(TTFont('BiDocSaved',str(font)))
    width,height=data['raster']['width'],data['raster']['height'];ratio=.5
    pdf=canvas.Canvas(str(output),pagesize=(width*ratio,height*ratio),invariant=1,pageCompression=1)
    pdf.setTitle('BiDoc machine reconstruction - '+data['status'].lower()+' - unreviewed');pdf.setAuthor('BiDoc')
    pdf.setSubject('Derived as-recognised working copy. Original and financial corrections are separate.')
    colour=lambda fill:tuple(int(fill[i:i+2],16)/255 for i in (1,3,5))
    for rule in data['rules']:
        if rule['paint']:
            x,y,w,h=[value/UNIT for value in rule['box']];pdf.setFillColorRGB(*colour(rule['fill']))
            pdf.rect(x*ratio,(height-y-h)*ratio,w*ratio,h*ratio,stroke=0,fill=1)
    for patch in data['patches']:
        raw=(Path(resources)/patch['file']).read_bytes()
        if len(raw)!=patch['bytes'] or sha256(raw)!=patch['sha256']:raise LayoutError('SOURCE_INTEGRITY')
        x,y,w,h=[value/UNIT for value in patch['box']]
        pdf.drawImage(ImageReader(BytesIO(raw)),x*ratio,(height-y-h)*ratio,width=w*ratio,height=h*ratio,mask='auto')
    for word in data['word_units']:
        tl,tr,_,bl=[[value/UNIT for value in point] for point in word['quad']];left,top,right,bottom=word['ink']
        u=[(tr[i]-tl[i])/(right-left) for i in (0,1)];v=[(bl[i]-tl[i])/(bottom-top) for i in (0,1)]
        pdf.saveState();pdf.transform(ratio*u[0],-ratio*u[1],-ratio*v[0],ratio*v[1],
            ratio*(tl[0]-u[0]*left-v[0]*top),ratio*(height-tl[1]+u[1]*left+v[1]*top))
        pdf.setFillColorRGB(*colour(word['fill']))
        obj=pdf.beginText(0,0);obj.setFont('BiDocSaved',1000);obj.setTextRenderMode(0);obj.textOut(word['text']);pdf.drawText(obj);pdf.restoreState()
    pdf.showPage();pdf.save()
