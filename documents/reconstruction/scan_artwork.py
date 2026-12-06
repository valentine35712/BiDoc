"""Cache source artwork while replacing recognised words with visible PDF text."""
import math
from pathlib import Path
from statistics import median

import numpy as np
from PIL import ImageDraw

from documents.reconstruction.schema import UNIT,MAX_PATCHES,LayoutError,run_box,sha256


def rectangle(run,width,height,pad=0):
    x,y,w,h=[value/UNIT for value in run_box(run)]
    left=max(0,math.floor(x)-pad);top=max(0,math.floor(y)-pad)
    right=min(width,math.ceil(x+w)+pad);bottom=min(height,math.ceil(y+h)+pad)
    return [left,top,right-left,bottom-top]


def area_overlap(a,b):
    return max(0,min(a[0]+a[2],b[0]+b[2])-max(a[0],b[0]))*max(0,min(a[1]+a[3],b[1]+b[3])-max(a[1],b[1]))


def compact_marks(gray,runs,scale,width,height):
    """Small filled marks in the heading; reject partial-word intersections."""
    import cv2
    typical=median(run_box(run)[3]/UNIT*scale for run in runs) if runs else 16
    mask=(gray<190).astype('uint8');count,_,stats,_=cv2.connectedComponentsWithStats(mask)
    result=[]
    for x,y,w,h,area in stats[1:]:
        if (area<max(100,typical*typical*2) or min(w,h)<max(18,typical*1.6)
                or y+h>gray.shape[0]*.25 or w>gray.shape[1]*.20 or h>gray.shape[0]*.15
                or not .35<=w/h<=3 or area/(w*h)<.45):continue
        inset=max(1,round(min(w,h)*.15));crop=mask[y:y+h,x:x+w]
        edges=[crop[inset,inset:w-inset],crop[h-inset-1,inset:w-inset],
               crop[inset:h-inset,inset],crop[inset:h-inset,w-inset-1]]
        if any(float(np.mean(edge))<.65 for edge in edges):continue
        box=[max(0,math.floor(x/scale)-1),max(0,math.floor(y/scale)-1),0,0]
        box[2]=min(width,math.ceil((x+w)/scale)+1)-box[0];box[3]=min(height,math.ceil((y+h)/scale)+1)-box[1]
        if any(0<area_overlap(box,rectangle(run,width,height))<.90*run_box(run)[2]*run_box(run)[3]/UNIT**2 for run in runs):continue
        contained=[run for run in runs if area_overlap(box,rectangle(run,width,height))>=.90*run_box(run)[2]*run_box(run)[3]/UNIT**2]
        label=''.join(char for run in contained for char in run['text'].upper() if char.isalpha())
        if label in {'INVOICE','RECEIPT','PAID','VOID','COPY','DRAFT','DATE','TOTAL','CURRENCY','TAX','VAT','AMOUNT','QTY','QUANTITY','QUOTATION'}:continue
        result.append(box)
        if len(result)>MAX_PATCHES:raise LayoutError('RECON_LIMIT')
    return result


def word_colours(original,box):
    x,y,w,h=box;width,height=original.size
    left=max(0,x-2);top=max(0,y-2);right=min(width,x+w+2);bottom=min(height,y+h+2)
    crop=np.asarray(original.crop((left,top,right,bottom))).astype('int16')
    border=np.concatenate([crop[:2].reshape(-1,3),crop[-2:].reshape(-1,3),crop[:, :2].reshape(-1,3),crop[:, -2:].reshape(-1,3)])
    bins=(border[:,0]//16)*256+(border[:,1]//16)*16+border[:,2]//16
    unique,counts=np.unique(bins,return_counts=True);chosen=unique[np.argmax(counts)]
    background=np.median(border[bins==chosen],axis=0).astype(int)
    uniform=int(np.max(counts))/max(1,len(border))
    inside=np.asarray(original.crop((x,y,x+w,y+h))).astype('int16');distance=np.max(np.abs(inside-background),axis=2)
    maximum=float(distance.max())
    if maximum<3:return background,None,uniform,None
    foreground=inside[distance>=min(maximum,max(24,float(np.percentile(distance,85))))]
    ink=np.median(foreground,axis=0).astype(int)
    # OCR boxes can contain extra line leading. Fit visible glyphs to measured
    # source ink, retaining the original OCR box separately in the mask record.
    ys,xs=np.where(distance>=max(3,maximum*.35))
    bounds=[x+int(xs.min()),y+int(ys.min()),int(xs.max()-xs.min()+1),int(ys.max()-ys.min()+1)]
    return background,ink,uniform,bounds


def build_artwork(original,runs,small,scale,workspace,raster_sha256):
    import cv2
    width,height=original.size;arr=np.asarray(small);gray=cv2.cvtColor(arr,cv2.COLOR_RGB2GRAY)
    brands=compact_marks(gray,runs,scale,width,height);artwork=original.copy();draw=ImageDraw.Draw(artwork)
    selected=[];masked=[];reasons=[];known=np.zeros(gray.shape,dtype='uint8')
    typical=median(run_box(run)[3]/UNIT*scale for run in runs) if runs else 16
    for run in runs:
        box=rectangle(run,width,height);x,y,w,h=box
        if any(area_overlap(box,brand)>=.90*w*h for brand in brands):continue
        if h>2*w and len(run['text'])>1:
            reasons.append({'code':'rotated_or_tall_ocr_region_preserved_as_source','box':run_box(run)});continue
        background,ink,uniform,bounds=word_colours(original,box)
        if ink is None:
            reasons.append({'code':'recognised_word_has_no_source_ink','box':run_box(run)});continue
        if uniform<.60:
            reasons.append({'code':'word_background_requires_inspection','box':run_box(run)});continue
        erase=rectangle(run,width,height,pad=1);left,top,ew,eh=erase
        draw.rectangle((left,top,left+ew-1,top+eh-1),fill=tuple(int(value) for value in background))
        bx,by,bw,bh=[value*UNIT for value in bounds]
        selected.append({**run,'quad':[[bx,by],[bx+bw,by],[bx+bw,by+bh],[bx,by+bh]],
                         'fill':'#'+''.join(f'{value:02x}' for value in ink)})
        masked.append({'run_id':run['id'],'box':[value*UNIT for value in erase],
                       'source_box':run_box(run),'fill':'#'+''.join(f'{value:02x}' for value in background)})
        sx,sy,sw,sh=[round(value*scale) for value in erase]
        known[max(0,sy-1):min(small.height,sy+sh+1),max(0,sx-1):min(small.width,sx+sw+1)]=1
    # Find unrecognised high-contrast text without treating flat fills, faint
    # card borders and dashed rules as unknown words. All source pixels outside
    # the explicitly replaced word regions remain in the cached artwork.
    local=cv2.medianBlur(gray,31);contrast=np.abs(gray.astype('int16')-local.astype('int16'))
    foreground=((contrast>24)&((gray<190)|(local<190))).astype('uint8')
    structural=np.zeros_like(foreground)
    for horizontal in (True,False):
        close=(15,1) if horizontal else (1,15);opening=(max(40,small.width//25),1) if horizontal else (1,max(40,small.height//35))
        closed=cv2.morphologyEx((gray<235).astype('uint8'),cv2.MORPH_CLOSE,np.ones(close[::-1],dtype='uint8'))
        lines=cv2.morphologyEx(closed,cv2.MORPH_OPEN,np.ones(opening[::-1],dtype='uint8'))
        contours,_=cv2.findContours(lines,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x,y,w,h=cv2.boundingRect(contour)
            if (h<=4 if horizontal else w<=4):structural[y:y+h,x:x+w]=1
    # Filled bands have real lettering; suppress only their outer edges.
    count,_,stats,_=cv2.connectedComponentsWithStats((gray<190).astype('uint8'))
    for x,y,w,h,area in stats[1:]:
        if min(w,h)<max(25,typical) or area/(w*h)<.6:continue
        border=min(12,max(2,round(min(w,h)*.15)))
        structural[y:y+border,x:x+w]=1;structural[y+h-border:y+h,x:x+w]=1
        structural[y:y+h,x:x+border]=1;structural[y:y+h,x+w-border:x+w]=1
    for box in brands:
        x,y,w,h=[round(value*scale) for value in box];structural[y:y+h,x:x+w]=1
    foreground[cv2.dilate(structural,np.ones((3,3),dtype='uint8'))>0]=0
    denominator=int(np.count_nonzero(foreground));covered=int(np.count_nonzero(foreground&known))
    fraction=round(1000*covered/denominator) if denominator else 1000
    unknown=foreground.copy();unknown[known>0]=0;unknown=cv2.dilate(unknown,np.ones((3,3),dtype='uint8'))
    count,_,stats,_=cv2.connectedComponentsWithStats(unknown);regions=[]
    for x,y,w,h,area in stats[1:]:
        if area>=20 and w>=3 and h>=max(5,.35*typical):
            left=max(0,min(width-1,math.floor(x/scale)));top=max(0,min(height-1,math.floor(y/scale)))
            right=min(width,math.ceil((x+w)/scale));bottom=min(height,math.ceil((y+h)/scale))
            regions.append([left*UNIT,top*UNIT,(right-left)*UNIT,(bottom-top)*UNIT])
    if regions:reasons.append({'code':'unrecognised_source_regions_preserved_as_artwork','box':None})
    if fraction<650:reasons.append({'code':'source_text_coverage_too_low','box':None})
    target=Path(workspace)/'patch-000.png';artwork.save(target,format='PNG');raw=target.read_bytes()
    patch={'file':target.name,'box':[0,0,width*UNIT,height*UNIT],'sha256':sha256(raw),'bytes':len(raw),'kind':'SCANNED_ARTWORK'}
    metadata={'method':'source-background-word-replacement/v1','source_raster_sha256':raster_sha256,'masked_runs':masked,
              'preserved_brand_boxes':[[value*UNIT for value in box] for box in brands],
              'unclassified_regions':regions[:32],'unclassified_region_count':len(regions),'known_text_ink_fraction_milli':fraction}
    return selected,patch,metadata,reasons
