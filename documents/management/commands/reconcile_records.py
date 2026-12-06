"""Rebuild derived match indexes after an upgrade or verified restore."""
from django.core.management import BaseCommand
from django.db import transaction

from documents.duplicates import basis, fingerprint, reconcile
from documents.models import Document


class Command(BaseCommand):
    help = "Refresh private duplicate indexes and reconcile current candidate pairs."

    def handle(self, *args, **options):
        # Populate all profiles before querying peers, including pre-upgrade
        # records. No financial values or original files are changed.
        for item in Document.objects.select_related("current_revision").iterator(chunk_size=100):
            data = basis(item)
            receipt = fingerprint([data[k] for k in ("supplier", "date", "currency", "total")]) if (
                data["kind"] == "RECEIPT" and not data["number"] and data["supplier"] and data["date"]
                and data["currency"] in ("USD", "ZWG") and type(data["total"]) is int) else ""
            Document.objects.filter(pk=item.pk).update(match_supplier=data["supplier"], match_number=data["number"], match_receipt=receipt)
        count = 0
        for identity in Document.objects.values_list("id", flat=True).iterator(chunk_size=100):
            with transaction.atomic():
                item = Document.objects.select_related("current_revision").filter(pk=identity).first()
                if item:
                    reconcile(item)
                    count += 1
        self.stdout.write(f"Refreshed duplicate context for {count} local records.")
