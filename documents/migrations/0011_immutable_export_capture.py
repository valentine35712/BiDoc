from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("documents", "0010_export_context_references")]
    operations = [migrations.RunSQL(
        "CREATE TRIGGER export_capture_immutable BEFORE UPDATE OF owner_id, preview_nonce, captured_at, snapshot ON documents_exportrun "
        "BEGIN SELECT RAISE(ABORT, 'Export captures are immutable'); END;",
        "DROP TRIGGER IF EXISTS export_capture_immutable;",
    ), migrations.RunSQL(
        "CREATE TRIGGER export_items_immutable BEFORE UPDATE ON documents_exportitem "
        "BEGIN SELECT RAISE(ABORT, 'Export references are immutable'); END;",
        "DROP TRIGGER IF EXISTS export_items_immutable;",
    )]
