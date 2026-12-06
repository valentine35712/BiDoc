from django.core.management import BaseCommand, call_command


class Command(BaseCommand):
    help = "Initialise the private database and collect packaged static files. Preserves existing data."

    def handle(self, *args, **options):
        call_command("migrate", interactive=False, stdout=self.stdout, verbosity=options["verbosity"])
        call_command("reconcile_records", stdout=self.stdout, verbosity=options["verbosity"])
        call_command("collectstatic", interactive=False, stdout=self.stdout, verbosity=options["verbosity"])
        self.stdout.write(self.style.SUCCESS("Local database and static files are ready."))
        self.stdout.write("Create the owner with: python manage.py createowner YOUR_USERNAME")
        self.stdout.write("Then check startup with: python manage.py doctor")

