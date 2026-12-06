from django.contrib.auth.decorators import login_required
from django.db import OperationalError
from django.http import Http404
from django.shortcuts import get_object_or_404,redirect,render
from django.views.decorators.http import require_GET,require_POST

from documents.forms import VersionForm
from documents.models import Asset,LayoutSnapshot
from documents.reconstruction.presentation import semantic_nodes
from documents.reconstruction.schema import UNIT,LayoutError
from documents.reconstruction.workflow import request_reconstruction,snapshot_assets
from documents.services import WorkflowError
from documents.storage import open_verified
from documents.views import owned_document

REASONS={
    "word_background_requires_inspection":"Some words over complex artwork are preserved in the source layer and need inspection.",
    "unrecognised_source_regions_preserved_as_artwork":"Some source marks could not be confirmed as recognised text; inspect the original.",
    "source_text_coverage_too_low":"Too little source text could be safely reconstructed as visible text.",
    "recognised_word_has_no_source_ink":"A recognised word could not be matched to visible source marks and was left out of this copy.",
    "native_word_units_require_inspection":"Some source letters could not be safely grouped into complete words.",
    "labelled_table_association_uncertain":"Some labelled table columns or rows need source inspection.",
    "table_structure_outside_bounds":"A table exceeds the supported row or column limit.",
    "ambiguous_or_merged_table_cells":"Some table cells could not be associated reliably.",
    "table_analysis_uncertain":"Table structure could not be verified; inspect the source.",
    "overlapping_spanning_reading_order_requires_inspection":"Overlapping regions make reading order uncertain.",
    "some_native_objects_could_not_be_split_into_verified_words":"Some source text remains grouped rather than split into words.",
    "font_does_not_cover_recognised_characters":"The saved font cannot represent every recognised character.",
    "text_shaping_outside_printed_english_profile":"Some text requires shaping outside the supported printed English profile.",
    "rotated_or_tall_ocr_region_preserved_as_source":"A potentially rotated text region is retained as source pixels.",
    "preserved_unclassified_source_regions_require_inspection":"Some regions are retained as source pixels and need visual inspection.",
    "source_regions_overlap_visible_text":"Source regions overlap recognised text and cannot be reconstructed safely.",
    "more_than_ten_table_rows":"The table exceeds ten supported body rows.",
    "multiple_tables_outside_single_table_envelope":"Multiple tables need inspection; the supported profile includes one simple table.",
    "source_region_too_large_for_visible_text_reconstruction":"Too much of the page would remain an image rather than visible selectable text.",
    "no_reconstructable_text":"No text could be safely reconstructed from this nonblank page.",
}


def error_response(request,document,error,status=409):
    return render(request,"documents/reconstruction_error.html",{"document":document,"error":error},status=status)


@login_required
@require_POST
def create(request,document_id):
    document=owned_document(request,document_id);form=VersionForm(request.POST)
    if not form.is_valid():return error_response(request,document,"Reload the saved document before reconstructing.",400)
    try:request_reconstruction(document_id,request.user,form.cleaned_data["version"])
    except (WorkflowError,LayoutError,OSError,ValueError,KeyError,Asset.DoesNotExist):
        return error_response(request,document,"The saved source/recognition changed or is unavailable. Reload or restore it before reconstructing.")
    except OperationalError:return error_response(request,document,"The workspace is busy. Try again shortly.",503)
    return redirect("documents:detail",document_id=document_id)


@login_required
@require_POST
def rebuild(request,document_id,snapshot_id):
    document=owned_document(request,document_id)
    snapshot=get_object_or_404(LayoutSnapshot,pk=snapshot_id,document=document)
    form=VersionForm(request.POST)
    if not form.is_valid():return error_response(request,document,"Reload this saved copy before rebuilding.",400)
    try:request_reconstruction(document_id,request.user,form.cleaned_data["version"],snapshot=snapshot)
    except (WorkflowError,LayoutError,OSError,ValueError,KeyError,Asset.DoesNotExist):return error_response(request,document,"The saved layout/resources or document version changed. Restore verified files or reload before rebuilding.")
    except OperationalError:return error_response(request,document,"The workspace is busy. Try again shortly.",503)
    return redirect("documents:detail",document_id=document_id)


@login_required
@require_GET
def detail(request,document_id,snapshot_id):
    document=owned_document(request,document_id)
    snapshot=get_object_or_404(LayoutSnapshot,pk=snapshot_id,document=document)
    try:
        assets=snapshot_assets(snapshot)
        data=snapshot.payload
        raster=document.assets.get(pk=data["raster"]["id"],role="RASTER",sha256=data["raster"]["sha256"])
        with open_verified(raster):pass
        words=[]
        for run in data.get('word_units',data['runs']):
            tl,tr,_,bl=[[value/UNIT for value in point] for point in run["quad"]]
            l,t,r,b=run["ink"]
            matrix=[(tr[0]-tl[0])/(r-l),(tr[1]-tl[1])/(r-l),(bl[0]-tl[0])/(b-t),(bl[1]-tl[1])/(b-t),*tl]
            words.append({**run,"quad_values":",".join(str(value/UNIT) for point in run["quad"] for value in point),
                          "text_x":-l,"text_y":-t,"transform":"matrix("+" ".join(f"{value:.9f}" for value in matrix)+")"})
        patches=[{**patch,"asset":assets[patch["file"]],"rect":[value/UNIT for value in patch["box"]]} for patch in data["patches"]]
        rules=[{**rule,"rect":[value/UNIT for value in rule["box"]]} for rule in data["rules"] if rule["paint"]]
        semantic=semantic_nodes(data)
        for node in semantic:node["box"]=[value/UNIT for value in node["box"]]
    except (LayoutError,OSError,KeyError,TypeError,ValueError,Asset.DoesNotExist):
        return error_response(request,document,"This saved reconstruction or its exact source resources are missing or changed. Your other saved work is still available.")
    return render(request,"documents/reconstruction.html",{"document":document,"snapshot":snapshot,"data":data,"raster":raster,
        "font_asset":assets["font.ttf"],"pdf_asset":assets.get("reconstructed.pdf"),"json_asset":assets["layout.json"],
        "manifest_asset":assets["manifest.json"],"preview_asset":assets.get("preview.png"),"layout_words":words,
        "reason_messages":[REASONS.get(reason["code"],"A source region needs visual inspection.") for reason in data["reasons"]],
        "patches":patches,"rules":rules,"semantic":semantic,"replays":snapshot.replays.select_related("attempt").all()[:20]})
