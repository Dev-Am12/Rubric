import getpass

from django.core.management.base import BaseCommand, CommandError

from services import accounts as accounts_service


class Command(BaseCommand):
    help = "Reset the password for any account and revoke all existing sessions."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True, help="Account email address")
        parser.add_argument("--password", default=None, help="New password (prompts if omitted)")

    def handle(self, *args, **options):
        email = (options["email"] or "").strip()
        if not email:
            raise CommandError("--email is required.")

        password = options.get("password")
        if password is None:
            password = getpass.getpass("New password: ")
            confirm = getpass.getpass("Confirm new password: ")
            if password != confirm:
                raise CommandError("Passwords do not match.")

        try:
            user, revoked = accounts_service.reset_user_password(email=email, new_password=password)
        except ValueError as exc:
            raise CommandError(str(exc))

        self.stdout.write(
            self.style.SUCCESS(
                f"Password reset for '{user.email}' ({revoked} session(s) revoked)."
            )
        )
