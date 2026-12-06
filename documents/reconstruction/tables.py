"""Conservative labelled table geometry, independent of financial row values."""
import re
from statistics import median

from documents.extraction import COLUMN_ALIASES,LABELS
from documents.reconstruction.schema import UNIT,run_box


def union(boxes):
    x=min(box[0] for box in boxes);y=min(box[1] for box in boxes)
    return [x,y,max(box[0]+box[2] for box in boxes)-x,max(box[1]+box[3] for box in boxes)-y]


def clusters(line):
    result=[]
    for word in sorted(line,key=lambda value:run_box(value)[0]):
        rect=run_box(word)
        if result:
            previous=run_box(result[-1][-1]);gap=rect[0]-previous[0]-previous[2]
            if gap<=max(4*UNIT,.8*min(rect[3],previous[3])):result[-1].append(word);continue
        result.append([word])
    return result


def heading_columns(line):
    found=set();joined=' '.join(word['text'].lower().strip('.:()') for word in line)
    for name,aliases in COLUMN_ALIASES.items():
        if any(re.search(r'(?<!\w)'+re.escape(' '.join(alias))+r'(?!\w)',joined) for alias in aliases):found.add(name)
    if len(found)<2:return None
    columns=[]
    for cluster in clusters(line):
        text=' '.join(word['text'] for word in cluster)
        if any(LABELS[name].match(text) for name in ('document_number','document_date')):continue
        if re.search(r'\d',text):return None
        columns.append(cluster)
    return columns if 2<=len(columns)<=10 else None


def is_summary(parts,header=None,description_column=None):
    # A complete data row can contain descriptions such as "Tax" or
    # "Shipping box". Its words are not footer instructions.
    if header and len(header)>=3 and len(parts)>=len(header):return False
    text=' '.join(word['text'] for word in parts[0])
    for name in ('subtotal','tax','total'):
        match=LABELS[name].match(text)
        if match:
            tail=text[match.end():].strip()
            if not tail or re.match(r'^(?:USD|ZWG|ZiG|\$|[\d.(])',tail,re.I):return True
            if name=='total' and header and description_column is not None and len(parts)<len(header) and re.fullmatch(r'(?:items|units|quantity|quantities|qty|count)\s*[:.-]?',tail,re.I):
                label=union([run_box(word) for word in parts[0]])
                distances=sorted((min(abs(label[0]-head[0]),abs(label[0]+label[2]-head[0]-head[2])),column) for column,head in enumerate(header))
                if distances[1][0]-distances[0][0]>=2*UNIT and distances[0][1]!=description_column:return True
    if re.fullmatch(r'(?:cash|change|discount|shipping|delivery|rounding)\s*[:.-]?',text,re.I):return True
    return len(parts)==1 and bool(re.match(r'^(?:thank|terms|currency|notes|payment)\b',text,re.I))


def assign_parts(parts,header,rank):
    assigned=[[] for _ in header]
    for part in parts:
        box=union([run_box(word) for word in part]);x=box[0];end=x+box[2]
        distances=sorted((min(abs(x-head[0]),abs(end-head[0]-head[2])),column) for column,head in enumerate(header))
        if distances[1][0]-distances[0][0]<2*UNIT:return None
        assigned[distances[0][1]].extend(part)
    # Clustering a multi-line cell by x must not interleave its lines in the
    # copyable text. The original saved baseline order supplies this rank.
    return [sorted(cell,key=lambda word:rank[word['id']]) for cell in assigned]


def ruled_rows(body,columns,header,rules,left,right,rank,description_column):
    if not rules:return None
    size=median(box[3] for box in header);start=max(box[1]+box[3] for box in header)
    edges=[]
    for rule in rules:
        x,y,w,h=rule['box']
        if (w>10*h and h<=size*.3 and x<=header[0][0]+size
                and x+w>=header[-1][0]+header[-1][2]-size and y+h/2>start):
            edges.append(y+h/2)
    continuous=[];previous=start
    for edge in sorted(set(edges)):
        if edge-previous>8*size:break
        continuous.append(edge);previous=edge
    if len(continuous)<2:return None
    rows=[columns]
    for edge in continuous:
        selected=[word for line in body for word in line
                  if left<=run_box(word)[0]+run_box(word)[2]/2<=right
                  and start<run_box(word)[1]+run_box(word)[3]/2<=edge]
        start=edge
        if not selected:continue
        parts=clusters(selected)
        if len(parts)>=2 and is_summary(parts,header,description_column):return rows
        if len(rows)>=11:return {'overflow':True}
        assigned=assign_parts(parts,header,rank)
        if assigned is None or sum(bool(cell) for cell in assigned)<2:return {'uncertain':True}
        rows.append(assigned)
    # A final open row below the last border is possible. Do not truncate it
    # just because its bottom rule is missing: decline this stronger proposal
    # and let the ordinary line-based association inspect all remaining words.
    for line in body:
        selected=[word for word in line if left<=run_box(word)[0]+run_box(word)[2]/2<=right
                  and start<run_box(word)[1]+run_box(word)[3]/2<=start+8*size]
        if not selected:continue
        if is_summary(clusters(selected),header,description_column):break
        return None
    return rows


def labelled_table(lines,width,height,rules=None):
    headings=[(index,heading_columns(line)) for index,line in enumerate(lines)]
    headings=[(index,columns) for index,columns in headings if columns]
    if not headings:return None
    if len(headings)!=1:return {'uncertain':True}
    index,columns=headings[0];count=len(columns);header=[union([run_box(word) for word in column]) for column in columns]
    descriptions=[i for i,column in enumerate(columns) if any(re.search(r'(?<!\w)'+re.escape(' '.join(alias))+r'(?!\w)',
                  ' '.join(word['text'].lower() for word in column)) for alias in COLUMN_ALIASES['description'])]
    description_column=descriptions[0] if len(descriptions)==1 else None
    gap_left=max(header[1][0]-header[0][0],4*UNIT);gap_right=max(header[-1][0]-header[-2][0],4*UNIT)
    left=max(0,header[0][0]-gap_left/2);right=min(width*UNIT,header[-1][0]+header[-1][2]+gap_right/2)
    rank={word['id']:i for i,word in enumerate(word for line in lines for word in line)}
    rows=ruled_rows(lines[index+1:],columns,header,rules,left,right,rank,description_column)
    if isinstance(rows,dict):return rows
    ruled=rows is not None
    if rows is None:
        bottom=max(box[1]+box[3] for box in header);rows=[columns];last_y=bottom
        for line in lines[index+1:]:
            selected=[word for word in line if left<=run_box(word)[0]+run_box(word)[2]/2<=right]
            if not selected:continue
            parts=clusters(selected)
            if is_summary(parts,header,description_column):break
            rect=union([run_box(word) for word in selected])
            if rect[1]-last_y>8*median(box[3] for box in header):break
            assigned=assign_parts(parts,header,rank)
            if assigned is None or sum(bool(cell) for cell in assigned)<2:return {'uncertain':True}
            if len(rows)>=11:return {'overflow':True}
            rows.append(assigned);last_y=rect[1]+rect[3]
    if len(rows)<2:return None
    ranges=[]
    for column in range(count):
        boxes=[run_box(word) for row in rows for word in row[column]]
        ranges.append((min(box[0] for box in boxes),max(box[0]+box[2] for box in boxes)))
    if any(a[1]>=b[0] for a,b in zip(ranges,ranges[1:])):return {'uncertain':True}
    row_boxes=[union([run_box(word) for cell in row for word in cell]) for row in rows]
    edges=[max(0,ranges[0][0]-UNIT)]+[round((a[1]+b[0])/2) for a,b in zip(ranges,ranges[1:])]+[min(width*UNIT,ranges[-1][1]+UNIT)]
    ys=[max(0,row_boxes[0][1]-UNIT)]+[round((a[1]+a[3]+b[1])/2) for a,b in zip(row_boxes,row_boxes[1:])]+[min(height*UNIT,row_boxes[-1][1]+row_boxes[-1][3]+UNIT)]
    cells=[{'row':r,'column':c,'box':[edges[c],ys[r],edges[c+1]-edges[c],ys[r+1]-ys[r]],'run_ids':[word['id'] for word in rows[r][c]]} for r in range(len(rows)) for c in range(count)]
    return {'id':'table-001','box':[edges[0],ys[0],edges[-1]-edges[0],ys[-1]-ys[0]],'rows':len(rows),'columns':count,'cells':cells,'method':'ruled-source-word-grid/v3' if ruled else 'labelled-source-word-grid/v3'}
