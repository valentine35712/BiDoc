"""Versioned renderer selection; keep v1's implementation/hash unchanged."""
from documents.reconstruction.schema import validate


def render_pdf(data,resources,output):
    validate(data)
    if data['schema_version']==1:
        from documents.reconstruction.render import render_pdf as retained_v1
        return retained_v1(data,resources,output)
    if data['schema_version']==3:
        from documents.reconstruction.render_v3 import render_pdf as artwork_v3
        return artwork_v3(data,resources,output)
    from documents.reconstruction.render_v2 import render_pdf as words_v2
    return words_v2(data,resources,output)
