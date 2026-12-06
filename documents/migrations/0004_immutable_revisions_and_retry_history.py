from django.db import migrations


def preserve_retry_history(apps, schema_editor):
    Attempt = apps.get_model("documents", "ProcessingAttempt")
    for attempt in Attempt.objects.filter(kind="SOURCE_PREPARATION").iterator():
        attempt.retry_index = min(2, max(0, attempt.sequence - 1))
        attempt.save(update_fields=["retry_index"])


class Migration(migrations.Migration):
    dependencies = [("documents", "0003_processingattempt_input_asset_and_more")]
    operations = [
        migrations.RunPython(preserve_retry_history, migrations.RunPython.noop),
        migrations.RunSQL(
            """CREATE TRIGGER record_revision_immutable BEFORE UPDATE ON documents_recordrevision
               BEGIN SELECT RAISE(ABORT, 'Record revisions are immutable'); END;""",
            "DROP TRIGGER IF EXISTS record_revision_immutable;",
        ),
    ]
