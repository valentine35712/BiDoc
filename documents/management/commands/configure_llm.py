from getpass import getpass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import BaseCommand, CommandError

from documents.llm.config import MODEL, ProviderError, canonical, configure, write_private


class Command(BaseCommand):
    help = "Configure optional Anthropic assistance for one account. Stores a private key locally; makes no network request."

    def add_arguments(self, parser):
        parser.add_argument("--account", help="Existing account allowed to confirm calls billed to this server credential.")
        parser.add_argument("--disable", action="store_true", help="Disable new calls; keeps private keys/history for operator-managed rotation/backup.")

    def handle(self, *args, **options):
        if options["disable"]:
            write_private(settings.BIDOC_DATA_DIR, "llm/config.json", canonical({"enabled": False}))
            self.stdout.write("Hosted assistance disabled. No provider request was made; already transmitted work/charges cannot be recalled.")
            return
        account = get_user_model().objects.filter(username=options["account"], is_active=True).first() if options["account"] else None
        if not account:
            raise CommandError("Choose an existing active account with --account USERNAME.")
        self.stdout.write(f"Provider: Anthropic; model: {MODEL}; fixed destination: https://api.anthropic.com/v1/messages.")
        self.stdout.write("This stores a credential, without testing or spending quota. Browser confirmation is required for every document call.")
        try:
            key = getpass("Anthropic API key (hidden): ")
            configure(settings.BIDOC_DATA_DIR, account.pk, key)
        except (ProviderError, OSError, UnicodeError, EOFError):
            raise CommandError("The private provider configuration was not completed. Check key format and private storage.") from None
        self.stdout.write("Private configuration saved for the selected account. Set provider-side spending/retention controls before live use.")
        self.stdout.write("An explicit fictional test is available with: python manage.py test_llm --confirm-provider-charge")
