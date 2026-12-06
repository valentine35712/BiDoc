"""Prove that retained PDF Form XObjects contain bounded vector graphics only.

Keep complete groups in the original renderer, including matrices, clipping and
paint order. Never promote nested text or raster images into this artwork path.
"""
import ctypes

MAX_OBJECTS=20_000
MAX_FORMS=256
MAX_DEPTH=8
METHOD='bounded-vector-only-forms/v1'


class FormProofError(Exception):
    pass


def prove_vector_forms(objects):
    from pypdfium2 import raw
    checked=len(objects)
    if checked>MAX_OBJECTS:raise FormProofError()
    proofs=[];seen=set();form_count=0
    for index,obj in enumerate(objects):
        if obj.type!=raw.FPDF_PAGEOBJ_FORM:continue
        proof={'method':METHOD,'object_index':index,'objects_checked':0,'forms':0,'paths':0,'maximum_depth':0}
        pending=[(obj.raw,1)]
        while pending:
            handle,depth=pending.pop()
            pointer=ctypes.cast(handle,ctypes.c_void_p).value
            if not pointer or pointer in seen:raise FormProofError()
            seen.add(pointer);proof['objects_checked']+=1
            kind=raw.FPDFPageObj_GetType(handle)
            if kind==raw.FPDF_PAGEOBJ_PATH:
                proof['paths']+=1
                continue
            if kind!=raw.FPDF_PAGEOBJ_FORM or depth>MAX_DEPTH:raise FormProofError()
            form_count+=1
            if form_count>MAX_FORMS:raise FormProofError()
            proof['forms']+=1;proof['maximum_depth']=max(proof['maximum_depth'],depth)
            count=raw.FPDFFormObj_CountObjects(handle)
            if not 0<=count<=MAX_OBJECTS-checked:raise FormProofError()
            checked+=count
            for child_index in range(count):
                child=raw.FPDFFormObj_GetObject(handle,child_index)
                if not child:raise FormProofError()
                pending.append((child,depth+1))
        proofs.append(proof)
    return proofs


def validate_form_proofs(proofs,top_level_objects):
    if type(top_level_objects) is not int or not 1<=top_level_objects<=MAX_OBJECTS:raise FormProofError()
    if type(proofs) is not list or len(proofs)>MAX_FORMS:raise FormProofError()
    seen=set();checked=top_level_objects;forms=0
    for proof in proofs:
        if (type(proof) is not dict
                or set(proof)!={'method','object_index','objects_checked','forms','paths','maximum_depth'}
                or proof['method']!=METHOD
                or any(type(proof[k]) is not int for k in ('object_index','objects_checked','forms','paths','maximum_depth'))):
            raise FormProofError()
        if (not 0<=proof['object_index']<top_level_objects or proof['object_index'] in seen
                or not 1<=proof['forms']<=MAX_FORMS or not 0<=proof['paths']<=MAX_OBJECTS
                or proof['objects_checked']!=proof['forms']+proof['paths']
                or not 1<=proof['maximum_depth']<=min(MAX_DEPTH,proof['forms'])):
            raise FormProofError()
        seen.add(proof['object_index']);checked+=proof['objects_checked']-1;forms+=proof['forms']
        if checked>MAX_OBJECTS or forms>MAX_FORMS:raise FormProofError()
