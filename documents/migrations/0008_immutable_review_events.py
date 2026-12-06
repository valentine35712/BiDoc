from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("documents", "0007_review_and_duplicates")]
    operations = [migrations.RunSQL(
        "CREATE TRIGGER review_events_immutable BEFORE UPDATE ON documents_reviewevent "
        "BEGIN SELECT RAISE(ABORT, 'Review events are immutable'); END;",
        "DROP TRIGGER IF EXISTS review_events_immutable;",
    )]
