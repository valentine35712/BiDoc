"""Stopped-workspace integrity audit, without opening provider credential files."""
from django.db import connection
from django.db.models import Count,F,Q
from django.core.exceptions import ValidationError

from documents.models import Asset,Document,ExportRun,LayoutSnapshot,ProcessingAttempt,RecordRevision
from documents.reconstruction.schema import LayoutError
from documents.reconstruction.workflow import snapshot_assets
from documents.storage import open_verified


def audit_storage():
    issues=[];counts={'assets_verified':0,'exports_verified':0,'layouts_verified':0,'rejected_sources_skipped':0,
                      'deleting_documents':Document.objects.filter(lifecycle='DELETING').count(),
                      'unfinished_claims':ProcessingAttempt.objects.filter(started_at__isnull=False,finished_at__isnull=True).count()}
    def issue(code,identity=None):
        # Bounded diagnostics contain only static codes and object UUIDs; never
        # document text, file names/paths, credentials or raw filesystem errors.
        if len(issues)<100:issues.append({'code':code,'id':str(identity) if identity is not None else None})
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA quick_check')
        if cursor.fetchmany(2)!=[('ok',)]:issue('DATABASE_INTEGRITY')
        cursor.execute('PRAGMA foreign_key_check')
        if cursor.fetchone() is not None:issue('DATABASE_FOREIGN_KEY')
    scopes=[
        Document.objects.filter(current_revision__isnull=False).exclude(current_revision__document_id=F('pk')),
        Document.objects.filter(reviewed_revision__isnull=False).exclude(reviewed_revision__document_id=F('pk')),
        Asset.objects.filter(attempt__isnull=False).exclude(attempt__document_id=F('document_id')),
        ProcessingAttempt.objects.filter(Q(input_asset__isnull=False)&~Q(input_asset__document_id=F('document_id'))
                                         |Q(base_revision__isnull=False)&~Q(base_revision__document_id=F('document_id'))),
        RecordRevision.objects.filter(Q(parent__isnull=False)&~Q(parent__document_id=F('document_id'))
                                      |Q(attempt__isnull=False)&~Q(attempt__document_id=F('document_id'))),
        LayoutSnapshot.objects.exclude(attempt__document_id=F('document_id')),
        LayoutSnapshot.objects.exclude(recognition_asset__document_id=F('document_id')),
    ]
    for queryset in scopes:
        for identity in queryset.values_list('pk',flat=True)[:100]:issue('REFERENCE_SCOPE',identity)
    active=Document.objects.exclude(lifecycle='DELETING')
    for doc in active.annotate(source_count=Count('assets',filter=Q(assets__role='SOURCE'))).exclude(source_count=1).only('id'):
        issue('SOURCE_REFERENCE_MISSING_OR_DUPLICATED',doc.id)
    for doc in active.filter(source_state='VALID').annotate(rasters=Count('assets',filter=Q(assets__role='RASTER'))).filter(rasters=0).only('id'):
        issue('RASTER_REFERENCE_MISSING',doc.id)
    for revision in RecordRevision.objects.exclude(document__lifecycle='DELETING').iterator(chunk_size=100):
        refs=revision.payload.get('recognition',{}) if type(revision.payload) is dict else {}
        if type(refs) is not dict:issue('REVISION_EVIDENCE_REFERENCE',revision.id);continue
        for key,role in (('raster_id','RASTER'),('evidence_asset_id','OCR_JSON'),('text_asset_id','OCR_TEXT'),('tsv_asset_id','OCR_TSV'),
                         ('layout_asset_id','LAY_JSON'),('graphics_asset_id','LAY_GFX')):
            identity=refs.get(key)
            if key in ('layout_asset_id','graphics_asset_id') and not identity:continue
            try:
                valid=bool(identity) and Asset.objects.filter(pk=identity,document_id=revision.document_id,role=role).exists()
            except (ValueError,TypeError,ValidationError):valid=False
            if not valid:issue('REVISION_EVIDENCE_REFERENCE',revision.id);break
    for asset in Asset.objects.exclude(document__lifecycle='DELETING').select_related('document').iterator(chunk_size=100):
        if asset.role=='SOURCE' and asset.document.source_state=='REJECTED':counts['rejected_sources_skipped']+=1;continue
        try:
            with open_verified(asset):pass
            counts['assets_verified']+=1
        except (OSError,ValueError):issue('ASSET_INTEGRITY',asset.id)
    for run in ExportRun.objects.filter(status='COMPLETE').iterator(chunk_size=100):
        try:
            with open_verified(run):pass
            counts['exports_verified']+=1
        except (OSError,ValueError):issue('EXPORT_INTEGRITY',run.id)
    for snapshot in LayoutSnapshot.objects.exclude(document__lifecycle='DELETING').iterator(chunk_size=100):
        try:
            snapshot_assets(snapshot);counts['layouts_verified']+=1
        except (LayoutError,OSError,KeyError,TypeError,ValueError):issue('LAYOUT_INTEGRITY',snapshot.id)
    if counts['deleting_documents']:issue('DELETION_PENDING')
    if counts['unfinished_claims']:issue('RECOVERY_PENDING')
    return {'status':'passed' if not issues else 'needs-attention','counts':counts,'issues':issues,
            'scope':'Database relationships and retained asset hashes; no financial/OCR accuracy or provider credential validation.'}
