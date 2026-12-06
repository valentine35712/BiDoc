"""Conservative native glyph visibility, measured at the exact source raster."""
import ctypes
import math

import numpy as np


class VisibilityError(Exception):
    pass


def rect_clips(obj):
    from pypdfium2 import raw
    clip=raw.FPDFPageObj_GetClipPath(obj)
    if not clip:return []
    count=raw.FPDFClipPath_CountPaths(clip)
    # PDFium returns the address of an empty member even without clip state;
    # CountPaths is -1 when that member has no backing reference.
    if count==-1:return []
    # A non-null clip with no geometric paths may contain a text clipping path,
    # for which the public API provides no complete containment proof.
    if not 1<=count<=8:raise VisibilityError()
    rectangles=[]
    for index in range(count):
        size=raw.FPDFClipPath_CountPathSegments(clip,index)
        if size not in (4,5):raise VisibilityError()
        points=[]
        for si in range(size):
            segment=raw.FPDFClipPath_GetPathSegment(clip,index,si)
            if not segment or raw.FPDFPathSegment_GetType(segment)!=(raw.FPDF_SEGMENT_MOVETO if si==0 else raw.FPDF_SEGMENT_LINETO):raise VisibilityError()
            if bool(raw.FPDFPathSegment_GetClose(segment))!=(si==size-1):raise VisibilityError()
            x,y=ctypes.c_float(),ctypes.c_float()
            if not raw.FPDFPathSegment_GetPoint(segment,x,y) or not all(math.isfinite(value) for value in (x.value,y.value)):raise VisibilityError()
            points.append((x.value,y.value))
        if size==5:
            if points[0]!=points[-1]:raise VisibilityError()
            points.pop()
        xs=sorted({point[0] for point in points});ys=sorted({point[1] for point in points})
        if len(xs)!=2 or len(ys)!=2 or len(set(points))!=4:raise VisibilityError()
        if any((a[0]==b[0])==(a[1]==b[1]) for a,b in zip(points,points[1:]+points[:1])):raise VisibilityError()
        rectangles.append([xs[0],ys[0],xs[1],ys[1]])
    # Only a subpixel edge fringe may extend outside any enclosing rectangle.
    points=obj.get_quad_points()
    for left,bottom,right,top in rectangles:
        if any(not left-.5<=x<=right+.5 or not bottom-.5<=y<=top+.5 for x,y in points):raise VisibilityError()
    return rectangles


def pixel_box(points,width,height,pad=0):
    xs,ys=zip(*points)
    return (max(0,math.floor(min(xs))-pad),max(0,math.floor(min(ys))-pad),
            min(width,math.ceil(max(xs))+pad),min(height,math.ceil(max(ys))+pad))


def verify_clips(source_path,candidates,width,height):
    """Compare isolated original/expanded clips without changing the source page.

    Reject any added or lost opaque glyph ink. Only antialias edge coverage may
    differ, and every character must already have solid source ink. The separate
    original page continues to supply the exact source artwork and geometry.
    """
    import pypdfium2 as pdfium
    from pypdfium2 import raw
    if len(candidates)>32:raise VisibilityError()
    if not candidates:return []
    proofs=[]
    with pdfium.PdfDocument(source_path) as pdf:
        page=pdf[0]
        try:
            objects=list(page.get_objects(max_depth=0))
            for obj in objects:
                if not raw.FPDFPageObj_SetIsActive(obj,False):raise VisibilityError()
            for candidate in candidates:
                obj=objects[candidate['object_index']]
                if not raw.FPDFPageObj_SetIsActive(obj,True):raise VisibilityError()
                x0,y0,x1,y1=pixel_box(candidate['quad'],width,height,pad=2)
                if x1<=x0 or y1<=y0:raise VisibilityError()
                crop=(x0/2,(height-y1)/2,(width-x1)/2,y0/2)
                def alpha():
                    bitmap=page.render(scale=2,crop=crop,fill_color=(0,0,0,0))
                    try:return np.array(bitmap.to_pil().getchannel('A'))
                    finally:bitmap.close()
                original=alpha()
                points=obj.get_quad_points();cx=sum(p[0] for p in points)/4;cy=sum(p[1] for p in points)/4
                raw.FPDFPageObj_TransformClipPath(obj,100,0,0,100,-cx*99,-cy*99)
                expanded=alpha()
                if original.shape!=expanded.shape or np.any((original>=128)!=(expanded>=128)):raise VisibilityError()
                solid=original>=128
                if not np.any(solid):raise VisibilityError()
                for points in candidate['characters']:
                    l,t,r,b=pixel_box(points,width,height)
                    if l<x0 or t<y0 or r>x1 or b>y1 or not np.any(solid[t-y0:b-y0,l-x0:r-x0]):raise VisibilityError()
                proofs.append({'run_id':candidate['run_id'],'rectangles_pdf':candidate['rectangles'],
                               'checked_characters':len(candidate['characters']),'solid_ink_pixels':int(np.count_nonzero(solid)),
                               'antialias_coverage_changed_pixels':int(np.count_nonzero(original!=expanded))})
                raw.FPDFPageObj_SetIsActive(obj,False)
        finally:page.close()
    return proofs


def verify_character_visibility(characters,text_image,difference,visible,width,height):
    alpha=np.asarray(text_image.getchannel('A'));mismatch=np.asarray(difference);contribution=np.asarray(visible)
    occupied=set()
    for points in characters:
        box=pixel_box(points,width,height)
        if box in occupied:raise VisibilityError()
        occupied.add(box)
        l,t,r,b=box
        if r<=l or b<=t:raise VisibilityError()
        ink=alpha[t:b,l:r]>=128
        if not np.any(ink&(contribution[t:b,l:r]>3)) or np.any(ink&(mismatch[t:b,l:r]>16)):raise VisibilityError()
