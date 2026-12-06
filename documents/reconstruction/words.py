"""Source word units without rewriting the retained native glyph geometry."""
import math
import re

from documents.reconstruction.schema import run_box


def units_for(runs,font):
    indexed=[];fallback=[]
    for position,run in enumerate(runs):
        match=re.fullmatch(r'native-[0-9]+:([0-9]+):([0-9]+)',run['source_ids'][0]) if run['origin']=='NATIVE' and len(run['source_ids'])==1 else None
        if match:indexed.append((int(match[1]),int(match[2]),position,run))
        else:fallback.append([run])
    groups=[];previous_end=None;limited=False;length=0
    for start,end,_,run in sorted(indexed):
        same_direction=False
        if groups:
            prior=groups[-1][-1];a=prior['quad'];b=run['quad']
            u=[a[1][i]-a[0][i] for i in (0,1)];v=[b[1][i]-b[0][i] for i in (0,1)]
            same_direction=sum(u[i]*v[i] for i in (0,1))/max(1,math.hypot(*u)*math.hypot(*v))>.999
        adjacent=groups and previous_end is not None and start==previous_end+1 and same_direction
        merge=adjacent and run['fill']==groups[-1][-1]['fill']
        if adjacent and not merge:limited=True
        if merge and length+len(run['text'])<=4096:
            groups[-1].append(run);length+=len(run['text'])
        else:
            if merge:limited=True
            groups.append([run]);length=len(run['text'])
        previous_end=end
    groups.extend(fallback);units=[]
    for group in groups:
        first=group[0];tl,tr,_,bl=first['quad']
        if len(group)==1:quad=first['quad']
        else:
            u=[tr[i]-tl[i] for i in (0,1)];v=[bl[i]-tl[i] for i in (0,1)]
            u=[value/math.hypot(*u) for value in u];v=[value/math.hypot(*v) for value in v]
            points=[point for run in group for point in run['quad']]
            xs=[sum((point[i]-tl[i])*u[i] for i in (0,1)) for point in points]
            ys=[sum((point[i]-tl[i])*v[i] for i in (0,1)) for point in points]
            quad=[[round(tl[i]+x*u[i]+y*v[i]) for i in (0,1)] for x,y in ((min(xs),min(ys)),(max(xs),min(ys)),(max(xs),max(ys)),(min(xs),max(ys)))]
        text=''.join(run['text'] for run in group)
        try:ink=list(font.getbbox(text,anchor='ls',features=['-kern']))
        except KeyError:ink=list(font.getbbox(text,anchor='ls'))
        unit={'id':f'unit-{len(units)+1:06d}','text':text,'quad':quad,'ink':ink,'fill':first['fill'],'run_ids':[run['id'] for run in group]}
        unit['box']=run_box(unit);units.append(unit)
    return units,limited
