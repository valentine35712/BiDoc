from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("documents", "0012_hosted_assistance")]
    operations = [migrations.RunSQL(
        "CREATE TRIGGER provider_consent_immutable BEFORE UPDATE OF attempt_id, consent_nonce, consented_at, consent ON documents_providercall "
        "BEGIN SELECT RAISE(ABORT, 'Provider consent is immutable'); END;",
        "DROP TRIGGER IF EXISTS provider_consent_immutable;",
    )]
