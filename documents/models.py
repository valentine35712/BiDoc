import uuid

from django.conf import settings
from django.core.validators import RegexValidator
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Document(models.Model):
    """Private source identity and pointers to immutable, unreviewed OCR drafts."""
    class Lifecycle(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        DELETING = "DELETING", "Deleting"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    lifecycle = models.CharField(max_length=8, choices=Lifecycle, default=Lifecycle.ACTIVE)
    original_filename = models.CharField(max_length=255)
    source_sha256 = models.CharField(
        max_length=64, db_index=True,
        validators=[RegexValidator(r"\A[0-9a-f]{64}\Z", "Expected a lowercase SHA-256 digest.")],
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    lock_version = models.PositiveBigIntegerField(default=0)
    source_state = models.CharField(max_length=8, default="PENDING", choices=[
        ("PENDING", "Awaiting validation"), ("VALID", "Source ready"), ("REJECTED", "Source rejected"),
    ])
    current_revision = models.ForeignKey("RecordRevision", on_delete=models.SET_NULL, null=True, related_name="current_for")
    reviewed_revision = models.ForeignKey("RecordRevision", on_delete=models.SET_NULL, null=True, related_name="reviewed_for")
    match_supplier = models.CharField(max_length=600, blank=True, default="")
    match_number = models.CharField(max_length=384, blank=True, default="")
    match_receipt = models.CharField(max_length=64, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["-created_at", "id"]
        indexes = [models.Index(fields=["owner", "-created_at"], name="document_owner_created"),
                   models.Index(fields=["owner", "match_supplier", "match_number"], name="document_match_number")]
        constraints = [models.CheckConstraint(
            condition=models.Q(lifecycle__in=["ACTIVE", "DELETING"]),
            name="document_valid_lifecycle",
        )]


class ProcessingAttempt(models.Model):
    class Kind(models.TextChoices):
        SOURCE_PREPARATION = "SOURCE_PREPARATION", "Source preparation"
        DOCUMENT_EXTRACTION = "DOCUMENT_EXTRACTION", "Text recognition"
        LLM_EXTRACTION = "LLM_EXTRACTION", "Hosted suggestions"
        LAYOUT_RECONSTRUCTION = "LAYOUT_RECONSTRUCTION", "Layout reconstruction"
        LAYOUT_REBUILD = "LAYOUT_REBUILD", "Saved layout rebuild"

    class Status(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        RUNNING = "RUNNING", "Preparing source"
        SUCCEEDED = "SUCCEEDED", "Source ready"
        FAILED = "FAILED", "Preparation failed"
        CANCELLED = "CANCELLED", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="attempts")
    sequence = models.PositiveIntegerField()
    kind = models.CharField(max_length=24, choices=Kind, default=Kind.SOURCE_PREPARATION, editable=False)
    status = models.CharField(max_length=10, choices=Status, default=Status.QUEUED)
    source_sha256 = models.CharField(max_length=64)
    claim_token = models.UUIDField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    deadline_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    error_code = models.CharField(max_length=32, blank=True)
    configuration = models.JSONField(default=dict)
    input_asset = models.ForeignKey("Asset", on_delete=models.SET_NULL, null=True, related_name="recognition_attempts")
    base_revision = models.ForeignKey("RecordRevision", on_delete=models.SET_NULL, null=True, related_name="based_attempts")
    retry_index = models.PositiveSmallIntegerField(default=0)

    @property
    def display_status(self):
        if self.kind == self.Kind.SOURCE_PREPARATION:
            return self.get_status_display()
        if self.kind == self.Kind.LLM_EXTRACTION:
            return {"QUEUED": "Queued for hosted assistance", "RUNNING": "Requesting hosted suggestions",
                    "SUCCEEDED": "Hosted draft needs review", "FAILED": "Hosted assistance failed", "CANCELLED": "Hosted attempt cancelled"}[self.status]
        if self.kind in (self.Kind.LAYOUT_RECONSTRUCTION,self.Kind.LAYOUT_REBUILD):
            return {"QUEUED":"Queued for reconstruction","RUNNING":"Building reconstructed copy","SUCCEEDED":"Reconstruction saved",
                    "FAILED":"Reconstruction failed","CANCELLED":"Reconstruction cancelled"}[self.status]
        return {"QUEUED": "Queued for OCR", "RUNNING": "Reading text", "SUCCEEDED": "Draft needs review",
                "FAILED": "OCR failed", "CANCELLED": "Cancelled"}[self.status]

    class Meta:
        ordering = ["-sequence"]
        constraints = [
            models.UniqueConstraint(fields=["document", "sequence"], name="attempt_sequence_unique"),
            models.UniqueConstraint(fields=["document"], condition=models.Q(status__in=["QUEUED", "RUNNING"]), name="one_active_attempt"),
            models.CheckConstraint(condition=models.Q(status__in=["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]), name="attempt_valid_status"),
            models.CheckConstraint(condition=models.Q(kind__in=["SOURCE_PREPARATION", "DOCUMENT_EXTRACTION", "LLM_EXTRACTION", "LAYOUT_RECONSTRUCTION", "LAYOUT_REBUILD"]), name="attempt_valid_kind"),
            models.CheckConstraint(condition=models.Q(retry_index__lte=2), name="attempt_retry_limit"),
        ]


class Asset(models.Model):
    class Role(models.TextChoices):
        SOURCE = "SOURCE", "Original source"
        RASTER = "RASTER", "Page preview"
        OCR_TEXT = "OCR_TEXT", "Recognised text"
        OCR_TSV = "OCR_TSV", "Raw word geometry"
        OCR_JSON = "OCR_JSON", "Recognition evidence"
        LAY_JSON = "LAY_JSON", "Derived layout evidence"
        LAY_GFX = "LAY_GFX", "Source artwork layer"
        LAY_TEXT = "LAY_TEXT", "Native layout text"
        LLM_IN = "LLM_IN", "Consented provider request"
        LLM_OUT = "LLM_OUT", "Private provider response"
        LLM_META = "LLM_META", "Hosted attempt provenance"
        REC_JSON = "REC_JSON", "Saved reconstruction layout"
        REC_PDF = "REC_PDF", "Reconstructed PDF"
        REC_PNG = "REC_PNG", "Reconstructed preview"
        REC_MAN = "REC_MAN", "Reconstruction manifest"
        REC_GFX = "REC_GFX", "Preserved source region"
        REC_FONT = "REC_FONT", "Saved reconstruction font"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="assets")
    attempt = models.ForeignKey(ProcessingAttempt, on_delete=models.CASCADE, null=True, related_name="assets")
    role = models.CharField(max_length=8, choices=Role)
    relative_path = models.CharField(max_length=255, unique=True)
    byte_count = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    mime_type = models.CharField(max_length=32)
    width = models.PositiveIntegerField(null=True)
    height = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["document"], condition=models.Q(role="SOURCE"), name="one_original_source")]


class RecordRevision(models.Model):
    """Append-only snapshot. SQLite also rejects updates via a migration trigger."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="revisions")
    revision_number = models.PositiveIntegerField()
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="children")
    attempt = models.ForeignKey(ProcessingAttempt, on_delete=models.CASCADE, related_name="revisions")
    actor = models.CharField(max_length=8, default="SYSTEM")
    created_at = models.DateTimeField(auto_now_add=True)
    schema_version = models.PositiveSmallIntegerField(default=1)
    payload = models.JSONField()
    check_report = models.JSONField()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Record revisions are immutable; create a new revision.")
        return super().save(*args, **kwargs)

    class Meta:
        ordering = ["-revision_number"]
        constraints = [models.UniqueConstraint(fields=["document", "revision_number"], name="revision_number_unique")]


class AuthWindow(models.Model):
    """Short-lived hashed authentication rate-limit buckets; no passwords or names."""
    key = models.CharField(max_length=64, primary_key=True)
    started_at = models.DateTimeField()
    count = models.PositiveIntegerField(default=0)


class CollectionState(models.Model):
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    generation = models.PositiveBigIntegerField(default=0)


class DuplicateCase(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    left = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="duplicate_left")
    right = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="duplicate_right")
    rules = models.JSONField(default=list)
    fingerprint = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    decision = models.CharField(max_length=12, default="PENDING", choices=[
        ("PENDING", "Needs decision"), ("DUPLICATE", "Duplicate"), ("SEPARATE", "Keep separately")])
    reason = models.CharField(max_length=1000, blank=True)
    decided_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "left", "right"], name="duplicate_pair_unique"),
                       models.CheckConstraint(condition=~models.Q(left=models.F("right")), name="duplicate_distinct_documents"),
                       models.CheckConstraint(condition=models.Q(decision__in=["PENDING", "DUPLICATE", "SEPARATE"]), name="duplicate_valid_decision")]


class ReviewEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="review_events")
    revision = models.ForeignKey(RecordRevision, on_delete=models.CASCADE, null=True, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    duplicate_case = models.ForeignKey(DuplicateCase, on_delete=models.CASCADE, null=True)
    kind = models.CharField(max_length=24, choices=[("SAVED", "Saved corrections"), ("REVIEWED", "Marked reviewed"),
        ("ACKNOWLEDGED", "Acknowledged finding"), ("APPROVAL_CLEARED", "Review cleared"), ("DUPLICATE_DECISION", "Duplicate decision")])
    fingerprint = models.CharField(max_length=64, blank=True)
    reason = models.CharField(max_length=1000, blank=True)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Review events are append-only.")
        return super().save(*args, **kwargs)


class ExportRun(models.Model):
    """Immutable capture, with separately mutable generation/download state."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    preview_nonce = models.UUIDField(unique=True)
    captured_at = models.DateTimeField(default=timezone.now)
    snapshot = models.JSONField()
    status = models.CharField(max_length=10, default="GENERATING", choices=[
        ("GENERATING", "Generating"), ("COMPLETE", "Ready"), ("FAILED", "Generation failed"), ("REVOKED", "Access revoked")])
    relative_path = models.CharField(max_length=255, blank=True)
    byte_count = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    finished_at = models.DateTimeField(null=True)
    error_code = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["-captured_at", "id"]
        constraints = [models.CheckConstraint(condition=models.Q(status__in=["GENERATING", "COMPLETE", "FAILED", "REVOKED"]), name="export_valid_status")]


class ExportItem(models.Model):
    run = models.ForeignKey(ExportRun, on_delete=models.CASCADE, related_name="items")
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="export_items")
    revision = models.ForeignKey(RecordRevision, on_delete=models.CASCADE, null=True)
    included = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["run", "document"], name="export_document_unique")]


class ProviderCall(models.Model):
    attempt = models.OneToOneField(ProcessingAttempt, primary_key=True, on_delete=models.CASCADE, related_name="provider_call")
    consent_nonce = models.UUIDField(unique=True)
    consented_at = models.DateTimeField(default=timezone.now)
    consent = models.JSONField()
    provenance = models.JSONField(default=dict)


class LayoutSnapshot(models.Model):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    document = models.ForeignKey(Document,on_delete=models.CASCADE,related_name="layout_snapshots")
    attempt = models.OneToOneField(ProcessingAttempt,on_delete=models.CASCADE,related_name="layout_snapshot")
    recognition_asset = models.ForeignKey(Asset,on_delete=models.CASCADE,related_name="layout_snapshots")
    created_at = models.DateTimeField(default=timezone.now)
    payload = models.JSONField()
    layout_sha256 = models.CharField(max_length=64)

    class Meta:
        ordering=["-created_at","id"]

    def save(self,*args,**kwargs):
        if not self._state.adding:raise ValidationError("Layout snapshots are immutable.")
        return super().save(*args,**kwargs)


class LayoutReplay(models.Model):
    attempt = models.OneToOneField(ProcessingAttempt,on_delete=models.CASCADE,primary_key=True,related_name="layout_replay")
    snapshot = models.ForeignKey(LayoutSnapshot,on_delete=models.CASCADE,related_name="replays")
    created_at = models.DateTimeField(default=timezone.now)
    result = models.JSONField()

    class Meta:
        ordering=["-created_at"]

    def save(self,*args,**kwargs):
        if not self._state.adding:raise ValidationError("Layout replays are immutable.")
        return super().save(*args,**kwargs)

