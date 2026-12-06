from django.db import migrations


class Migration(migrations.Migration):
    dependencies=[("documents","0015_layout_snapshots")]
    operations=[migrations.RunSQL(
        "CREATE TRIGGER layout_snapshots_immutable BEFORE UPDATE ON documents_layoutsnapshot BEGIN SELECT RAISE(ABORT, 'Layout snapshots are immutable'); END;",
        "DROP TRIGGER IF EXISTS layout_snapshots_immutable;"),migrations.RunSQL(
        "CREATE TRIGGER layout_replays_immutable BEFORE UPDATE ON documents_layoutreplay BEGIN SELECT RAISE(ABORT, 'Layout replays are immutable'); END;",
        "DROP TRIGGER IF EXISTS layout_replays_immutable;")]
