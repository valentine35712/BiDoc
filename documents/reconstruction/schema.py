"""Canonical fixed-point layout contract; no document markup or external paths."""
import hashlib
import json
import re

PROFILE = "bidoc-reconstruction/v1"
UNIT = 1000
MAX_RUNS = 20_000
MAX_RULES = 1000
MAX_PATCHES = 32
MAX_TABLES = 8
MAX_JSON_BYTES = 8*1024**2
FONT_FILE = "font.ttf"


class LayoutError(Exception):
    def __init__(self, code="RECON_INVALID"):
        self.code = code
        super().__init__(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def parse(raw):
    def pairs(items):
        result={}
        for key,value in items:
            if key in result:raise LayoutError()
            result[key]=value
        return result
    def constant(value):raise LayoutError()
    try:return json.loads(raw.decode("utf-8") if isinstance(raw,bytes) else raw,object_pairs_hook=pairs,parse_constant=constant)
    except (ValueError,TypeError,UnicodeError,RecursionError):raise LayoutError() from None


def number(value, minimum=0, maximum=100_000_000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise LayoutError()


def text(value, limit=4096):
    if type(value) is not str or len(value) > limit or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise LayoutError()


def keys(value, expected):
    if type(value) is not dict or set(value) != set(expected):
        raise LayoutError()


def digest(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}",value):raise LayoutError()


def identities(data):
    keys(data["source"],("id","sha256","mime_type"))
    keys(data["raster"],("id","attempt_id","sha256","width","height","page"))
    keys(data["recognition"],("attempt_id","evidence_asset_id","evidence_sha256","native_asset_sha256"))
    for item in (data["source"],data["raster"]):
        text(item["id"],80);digest(item["sha256"])
        if not item["id"]:raise LayoutError()
    if data["source"]["mime_type"] not in ("image/png","image/jpeg","application/pdf"):raise LayoutError()
    for value in (data["raster"]["attempt_id"],data["recognition"]["attempt_id"],data["recognition"]["evidence_asset_id"]):
        text(value,80)
        if not value:raise LayoutError()
    digest(data["recognition"]["evidence_sha256"])
    if data["recognition"]["native_asset_sha256"] is not None:digest(data["recognition"]["native_asset_sha256"])
    number(data["raster"]["width"],1);number(data["raster"]["height"],1)
    number(data["raster"]["page"],1,1)


def references(value,seen,members):
    if type(value) is not list or len(value)>MAX_RUNS:raise LayoutError()
    for identity in value:
        text(identity,80)
        if identity not in seen or identity in members:raise LayoutError()
        members.add(identity)


def rectangle(rect, width, height):
    if type(rect) is not list or len(rect) != 4:
        raise LayoutError()
    x,y,w,h=rect
    for value in rect: number(value)
    if w <= 0 or h <= 0 or x+w > width or y+h > height:
        raise LayoutError()


def run_box(run):
    xs,ys=zip(*run["quad"])
    return [min(xs),min(ys),max(xs)-min(xs),max(ys)-min(ys)]


def validate_scan_evidence(data,evidence):
    """Bind derived ink boxes to the unchanged, independently retained OCR."""
    if data['schema_version']!=3 or data['scan_artwork'] is None:return
    tokens={token['id']:token for token in evidence['tokens']}
    masks={mask['run_id']:mask for mask in data['scan_artwork']['masked_runs']}
    for run in data['runs']:
        token=tokens.get(run['id'])
        if (token is None or run['source_ids']!=[token['id']] or run['text']!=token['text']
                or masks[run['id']]['source_box']!=[value*UNIT for value in token['box']]):
            raise LayoutError('SOURCE_INTEGRITY')


def validate(data, source=None, raster=None, recognition=None):
    version=data.get('schema_version')
    fields=("schema_version","profile","source","raster","recognition","coordinate_system","font","versions","status",
            "reasons","runs","rules","patches","tables","columns","blocks","reading_order")
    if type(version) is int and version>=2:fields+=('word_units',)
    if type(version) is int and version==3:fields+=('scan_artwork',)
    keys(data,fields)
    if type(version) is not int or version not in (1,2,3) or data['profile']!=f'bidoc-reconstruction/v{version}':
        raise LayoutError()
    identities(data)
    if ((source is not None and canonical(data["source"]) != canonical(source))
            or (raster is not None and canonical(data["raster"]) != canonical(raster))
            or (recognition is not None and canonical(data["recognition"]) != canonical(recognition))):
        raise LayoutError("SOURCE_INTEGRITY")
    if data["coordinate_system"] != {"unit":"1/1000 raster pixel","origin":"top-left","pdf_dpi":144}:
        raise LayoutError()
    width,height=data["raster"]["width"]*UNIT,data["raster"]["height"]*UNIT
    if data["raster"]["width"]*data["raster"]["height"] > 20_000_000 or data["status"] not in ("SUPPORTED","PARTIAL","UNSUPPORTED","EMPTY"):
        raise LayoutError()
    keys(data["font"],("file","sha256","bytes","name"))
    if data["font"]["file"] != FONT_FILE or data["font"]["name"] != "DejaVu Sans": raise LayoutError()
    digest(data["font"]["sha256"])
    number(data["font"]["bytes"],1,2*1024**2)
    if type(data["versions"]) is not dict or set(data["versions"]) != {"analyzer","reportlab","pillow","pdfium","opencv","img2table","renderer_sha256"}:
        raise LayoutError()
    for value in data["versions"].values(): text(value,100)
    digest(data["versions"]["renderer_sha256"])
    runs=data["runs"]
    if type(runs) is not list or len(runs)>MAX_RUNS: raise LayoutError()
    seen=set()
    for run in runs:
        keys(run,("id","text","quad","fill","ink","origin","source_ids"))
        text(run["id"],80);text(run["text"])
        if not run["text"].strip() or run["id"] in seen or run["origin"] not in ("NATIVE","OCR"):
            raise LayoutError()
        seen.add(run["id"])
        text(run["fill"],7)
        if not re.fullmatch(r"#[0-9a-f]{6}",run["fill"]): raise LayoutError()
        if type(run["quad"]) is not list or len(run["quad"]) != 4: raise LayoutError()
        for point in run["quad"]:
            if type(point) is not list or len(point)!=2: raise LayoutError()
            number(point[0],0,width);number(point[1],0,height)
        tl,tr,br,bl=run["quad"]
        if (abs((tr[0]-tl[0])*(bl[1]-tl[1])-(tr[1]-tl[1])*(bl[0]-tl[0])) < 100
                or any(abs(br[i]-(tr[i]+bl[i]-tl[i]))>3 for i in (0,1))): raise LayoutError()
        if type(run["ink"]) is not list or len(run["ink"])!=4: raise LayoutError()
        for value in run["ink"]: number(value,-10_000_000,10_000_000)
        if run["ink"][2]<=run["ink"][0] or run["ink"][3]<=run["ink"][1]: raise LayoutError()
        if type(run["source_ids"]) is not list or len(run["source_ids"])>64: raise LayoutError()
        for identity in run["source_ids"]: text(identity,80)
    if version>=2:
        if type(data['word_units']) is not list or len(data['word_units'])>MAX_RUNS:raise LayoutError()
        units_seen=set();assigned=set();by_id={run['id']:run for run in runs}
        for unit in data['word_units']:
            keys(unit,('id','text','quad','box','ink','fill','run_ids'));text(unit['id'],80);text(unit['text'])
            if not unit['id'] or unit['id'] in units_seen:raise LayoutError()
            units_seen.add(unit['id']);references(unit['run_ids'],seen,assigned)
            if not unit['run_ids'] or unit['text']!=''.join(by_id[identity]['text'] for identity in unit['run_ids']):raise LayoutError()
            if any(by_id[identity]['fill']!=unit['fill'] for identity in unit['run_ids']):raise LayoutError()
            rectangle(unit['box'],width,height)
            if type(unit['quad']) is not list or len(unit['quad'])!=4:raise LayoutError()
            for point in unit['quad']:
                if type(point) is not list or len(point)!=2:raise LayoutError()
                number(point[0],0,width);number(point[1],0,height)
            tl,tr,br,bl=unit['quad']
            if (any(abs(br[i]-tr[i]-bl[i]+tl[i])>3 for i in (0,1))
                    or abs((tr[0]-tl[0])*(bl[1]-tl[1])-(tr[1]-tl[1])*(bl[0]-tl[0]))<100):raise LayoutError()
            if run_box(unit)!=unit['box']:raise LayoutError()
            boxes=[run_box(by_id[identity]) for identity in unit['run_ids']]
            x=min(box[0] for box in boxes);y=min(box[1] for box in boxes)
            bounds=[x,y,max(box[0]+box[2] for box in boxes)-x,max(box[1]+box[3] for box in boxes)-y]
            if any(abs(a-b)>3 for a,b in zip(bounds,unit['box'])):raise LayoutError()
            if type(unit['ink']) is not list or len(unit['ink'])!=4:raise LayoutError()
            for value in unit['ink']:number(value,-10_000_000,10_000_000)
            if unit['ink'][2]<=unit['ink'][0] or unit['ink'][3]<=unit['ink'][1]:raise LayoutError()
        if assigned!=seen:raise LayoutError()
    if type(data["rules"]) is not list or len(data["rules"])>MAX_RULES: raise LayoutError()
    for rule in data["rules"]:
        keys(rule,("box","fill","paint"));rectangle(rule["box"],width,height)
        text(rule["fill"],7)
        if type(rule["paint"]) is not bool or not re.fullmatch(r"#[0-9a-f]{6}",rule["fill"]): raise LayoutError()
    if type(data["patches"]) is not list or len(data["patches"])>MAX_PATCHES: raise LayoutError()
    filenames=set()
    for patch in data["patches"]:
        keys(patch,("file","box","sha256","bytes","kind"))
        text(patch["file"],20)
        if not re.fullmatch(r"patch-[0-9]{3}\.png",patch["file"]) or patch["file"] in filenames: raise LayoutError()
        filenames.add(patch["file"]);rectangle(patch["box"],width,height)
        if patch["kind"] not in (("NATIVE_ARTWORK","SOURCE_REGION","SCANNED_ARTWORK") if version==3 else ("NATIVE_ARTWORK","SOURCE_REGION")):raise LayoutError()
        digest(patch["sha256"])
        number(patch["bytes"],1,80*1024**2)
    if version==3:
        artwork=data['scan_artwork'];scanned=[patch for patch in data['patches'] if patch['kind']=='SCANNED_ARTWORK']
        if artwork is None:
            if scanned:raise LayoutError()
        else:
            keys(artwork,('method','source_raster_sha256','masked_runs','preserved_brand_boxes','unclassified_regions','unclassified_region_count','known_text_ink_fraction_milli'))
            if artwork['method']!='source-background-word-replacement/v1' or artwork['source_raster_sha256']!=data['raster']['sha256']:raise LayoutError()
            if len(scanned)!=1 or scanned[0]['box']!=[0,0,width,height]:raise LayoutError()
            if type(artwork['masked_runs']) is not list or len(artwork['masked_runs'])>MAX_RUNS:raise LayoutError()
            by_id={run['id']:run for run in runs};masked=set()
            for mask in artwork['masked_runs']:
                keys(mask,('run_id','box','source_box','fill'));text(mask['run_id'],80);rectangle(mask['box'],width,height)
                rectangle(mask['source_box'],width,height)
                if mask['run_id'] not in by_id or mask['run_id'] in masked or by_id[mask['run_id']]['origin']!='OCR':raise LayoutError()
                masked.add(mask['run_id'])
                text(mask['fill'],7)
                if not re.fullmatch(r'#[0-9a-f]{6}',mask['fill']):raise LayoutError()
                if any(abs(a-b)>3000 for a,b in zip(mask['box'],mask['source_box'])):raise LayoutError()
                x,y,w,h=run_box(by_id[mask['run_id']]);sx,sy,sw,sh=mask['source_box']
                if x<sx or y<sy or x+w>sx+sw or y+h>sy+sh:raise LayoutError()
            if masked!=seen:raise LayoutError()
            for name in ('preserved_brand_boxes','unclassified_regions'):
                if type(artwork[name]) is not list or len(artwork[name])>32:raise LayoutError()
                for box in artwork[name]:rectangle(box,width,height)
            number(artwork['unclassified_region_count'],len(artwork['unclassified_regions']),1_000_000)
            number(artwork['known_text_ink_fraction_milli'],0,1000)
    for name,limit in (("tables",MAX_TABLES),("columns",3),("blocks",MAX_RUNS),("reasons",256),("reading_order",MAX_RUNS+MAX_TABLES)):
        if type(data[name]) is not list or len(data[name])>limit: raise LayoutError()
    nodes={};members=set()
    for table in data["tables"]:
        keys(table,("id","box","rows","columns","cells","method"));text(table["id"],80);rectangle(table["box"],width,height)
        number(table["rows"],1,11);number(table["columns"],1,10);text(table["method"],100)
        if type(table["cells"]) is not list or len(table["cells"])!=table["rows"]*table["columns"]:raise LayoutError()
        positions=set()
        for cell in table["cells"]:
            keys(cell,("row","column","box","run_ids"));number(cell["row"],0,table["rows"]-1);number(cell["column"],0,table["columns"]-1)
            rectangle(cell["box"],width,height)
            x,y,w,h=cell["box"];tx,ty,tw,th=table["box"]
            if x<tx or y<ty or x+w>tx+tw or y+h>ty+th:raise LayoutError()
            position=(cell["row"],cell["column"])
            if position in positions:raise LayoutError()
            positions.add(position);references(cell["run_ids"],seen,members)
        if table["id"] in nodes: raise LayoutError()
        nodes[table["id"]]="table"
    column_ids=set()
    for column in data["columns"]:
        keys(column,("id","box"));text(column["id"],80);rectangle(column["box"],width,height)
        if not column["id"] or column["id"] in column_ids or column["id"]=="span":raise LayoutError()
        column_ids.add(column["id"])
    for block in data["blocks"]:
        keys(block,("id","box","run_ids","column"));text(block["id"],80);rectangle(block["box"],width,height)
        if block["column"] not in [column["id"] for column in data["columns"]] and block["column"] != "span":raise LayoutError()
        references(block["run_ids"],seen,members)
        if block["id"] in nodes:raise LayoutError()
        nodes[block["id"]]="block"
    if members!=seen or len(data["reading_order"])!=len(nodes):raise LayoutError()
    ordered=set()
    for node in data["reading_order"]:
        keys(node,("type","id"))
        text(node["id"],80);text(node["type"],10)
        if nodes.get(node["id"])!=node["type"] or node["id"] in ordered:raise LayoutError()
        ordered.add(node["id"])
    for reason in data["reasons"]:
        keys(reason,("code","box"));text(reason["code"],100)
        if reason["box"] is not None:rectangle(reason["box"],width,height)
    if data["status"] == "SUPPORTED" and data["reasons"]:raise LayoutError()
    if len(canonical(data))>MAX_JSON_BYTES:raise LayoutError("RECON_LIMIT")
    return data
