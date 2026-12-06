from getpass import getpass

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management import BaseCommand, CommandError
from django.db import OperationalError, transaction


class Command(BaseCommand):
    help = "Create the single local owner with a private password prompt. No default credentials."

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, *args, **options):
        User = get_user_model()
        try:
            if User.objects.exists():
                raise CommandError("An owner already exists. Use changepassword to reset their password.")
        except OperationalError as exc:
            raise CommandError("Run setup_local before creating the owner.") from exc
        user = User(username=options["username"])
        try:
            user.full_clean(exclude=["password"])
            password = getpass("New password (at least 12 characters): ")
            confirmation = getpass("Repeat password: ")
            if password != confirmation:
                raise CommandError("Passwords did not match; no owner was created.")
            validate_password(password, user)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        except (EOFError, KeyboardInterrupt) as exc:
            raise CommandError("Password entry cancelled; no owner was created.") from exc
        user.set_password(password)
        with transaction.atomic():
            if User.objects.exists():
                raise CommandError("An owner already exists; no second account was created.")
            user.save()
        self.stdout.write(self.style.SUCCESS("Owner created. Run: python manage.py serve"))

