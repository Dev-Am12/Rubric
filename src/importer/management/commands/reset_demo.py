"""
Reset the database to a fresh Rubric Demo Hackathon state.

Safety guards (checked BEFORE any destructive operation):
1. Refuses unless RUBRIC_DEMO_MODE is enabled.
2. Refuses unless the database is empty or holds only the 'rubric-demo' event
   (and refuses if user accounts exist when no event exists).

On PostgreSQL, drops and recreates the public schema (because audit log
triggers block TRUNCATE/DELETE), runs migrate, then runs seed_demo.
"""

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection


DEMO_EVENT_SLUG = 'rubric-demo'


class Command(BaseCommand):
    help = (
        'Drop and recreate the public schema (PostgreSQL), migrate, and run seed_demo. '
        'Refuses unless RUBRIC_DEMO_MODE=true and the DB is empty or holds only rubric-demo.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--if-empty',
            action='store_true',
            help='Only migrate and seed if the database is empty; skip if rubric-demo already exists.',
        )

    def _inspect_database(self):
        """Return (is_empty, existing_slugs) without raising on unmigrated schemas."""
        tables = set(connection.introspection.table_names())
        if 'events_event' not in tables:
            if 'accounts_user' in tables:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT COUNT(*) FROM accounts_user')
                    if cursor.fetchone()[0] > 0:
                        raise CommandError(
                            'reset_demo refused: database has user accounts without the rubric-demo event.'
                        )
            return True, set()

        with connection.cursor() as cursor:
            cursor.execute('SELECT slug FROM events_event')
            slugs = {row[0] for row in cursor.fetchall()}

        non_demo = slugs - {DEMO_EVENT_SLUG}
        if non_demo:
            raise CommandError(
                'reset_demo refused: database contains non-demo events: '
                + ', '.join(sorted(non_demo))
            )

        if not slugs and 'accounts_user' in tables:
            with connection.cursor() as cursor:
                cursor.execute('SELECT COUNT(*) FROM accounts_user')
                if cursor.fetchone()[0] > 0:
                    raise CommandError(
                        'reset_demo refused: database has user accounts without the rubric-demo event.'
                    )

        return (len(slugs) == 0), slugs

    def handle(self, *args, **options):
        if not getattr(settings, 'RUBRIC_DEMO_MODE', False):
            raise CommandError(
                'reset_demo refused: RUBRIC_DEMO_MODE is not enabled.'
            )

        is_empty, existing_slugs = self._inspect_database()

        if options.get('if_empty') and not is_empty:
            self.stdout.write(
                f"Skipping reset_demo --if-empty (database already contains {', '.join(sorted(existing_slugs))})."
            )
            return

        if not is_empty:
            if connection.vendor != 'postgresql':
                raise CommandError(
                    'reset_demo requires PostgreSQL to drop and recreate the public schema.'
                )
            self.stdout.write('Dropping and recreating PostgreSQL public schema...')
            with connection.cursor() as cursor:
                cursor.execute('DROP SCHEMA public CASCADE')
                cursor.execute('CREATE SCHEMA public')
            # Clear cached schema/table metadata on the connection after schema recreation.
            connection.close()

        call_command('migrate', '--noinput', stdout=self.stdout, stderr=self.stderr)
        call_command('seed_demo', stdout=self.stdout, stderr=self.stderr)
