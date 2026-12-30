from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
import re

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.actors import Actor
from accounts.models import AuthToken, EventMembership, EventRole, User
from events import services as events_services
from events.models import Event
from judging.models import AssignmentStatus, JudgeAssignment
from services import audit as audit_services
from services import voting as voting_services
from submissions.models import Project
from voting.models import VoteAttemptOutcome


class OrganizerPages3cTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_fixtures', verbosity=0)
        cls.event = Event.objects.get(is_current=True)
        cls.organizer = User.objects.create_user(
            email='organizer-3c@example.org',
            password='safe-password-123!',
            display_name='Organizer 3c',
        )
        EventMembership.objects.create(event=cls.event, user=cls.organizer, role=EventRole.ORGANIZER)
        cls.organizer_actor = Actor(
            user=cls.organizer,
            event=cls.event,
        )
        _, cls.organizer_token = AuthToken.create_token(cls.organizer)
        cls.judge_member = User.objects.create_user(
            email='voter-judge-3c@example.org',
            password='safe-password-123!',
            display_name='Voter Judge 3c',
        )
        EventMembership.objects.create(event=cls.event, user=cls.judge_member, role=EventRole.JUDGE)

    def _auth_headers(self):
        return {'HTTP_AUTHORIZATION': f'Bearer {self.organizer_token}'}

    def test_dashboard_order_single_actions_and_judge_progress(self):
        # Create a judge with no completed assignments so "Not started" is definitely populated.
        idle_judge = User.objects.create_user(
            email='idle-judge@example.org',
            password='safe-password-123!',
            display_name='Idle Judge',
        )
        EventMembership.objects.create(event=self.event, user=idle_judge, role=EventRole.JUDGE)
        project = Project.objects.filter(event=self.event, is_duplicate_of__isnull=True).first()
        JudgeAssignment.objects.get_or_create(
            event=self.event,
            judge=idle_judge,
            project=project,
            defaults={'status': AssignmentStatus.PENDING},
        )

        response = self.client.get(reverse('organizer_dashboard'), **self._auth_headers())
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')

        # Exact required section order.
        order_markers = [
            'What needs attention',
            'Review coverage',
            'Judge progress',
            'Connectivity',
            'Voting totals',
        ]
        positions = [html.index(marker) for marker in order_markers]
        self.assertEqual(positions, sorted(positions), f'Unexpected section order: {positions}')

        # Auto-refresh kept.
        self.assertIn('hx-trigger="every 10s"', html)

        # Judge who hasn't started appears with Not started status.
        self.assertIn('Idle Judge', html)
        self.assertIn('Not started', html)

        # Each action URL appears exactly once inside the dashboard body (outside global nav).
        main_html = html.split('<main', 1)[1]
        for href in [
            '/organizer/assignments',
            '/organizer/normalization',
            '/api/export.csv',
            '/organizer/audit-log',
        ]:
            self.assertEqual(
                len(re.findall(rf'href="{re.escape(href)}"', main_html)),
                1,
                f'Action link {href} should appear exactly once in dashboard main content',
            )

        # Bracketed planning labels removed.
        for banned in ['priority #1', '[restore]', '[Run assignment]', '[Run normalization]', '[view connectivity']:
            self.assertNotIn(banned, html)

        # Progress uses native <progress> element.
        self.assertIn('<progress', html)

    def test_voting_totals_readable_labels_and_only_blocked_projects(self):
        self.event.voting_opens_at = timezone.now() - timedelta(hours=1)
        self.event.voting_closes_at = timezone.now() + timedelta(hours=1)
        self.event.save(update_fields=['voting_opens_at', 'voting_closes_at'])

        projects = list(Project.objects.filter(event=self.event, is_duplicate_of__isnull=True).order_by('pk')[:2])
        clean_proj, blocked_proj = projects[0], projects[1]

        voter = Actor(user=self.judge_member, event=self.event)
        voting_services.cast(voter, self.event, clean_proj, ip='127.0.0.1')
        # Duplicate vote on blocked_proj creates a blocked attempt.
        voting_services.cast(voter, self.event, blocked_proj, ip='127.0.0.1')
        dup = voting_services.cast(voter, self.event, blocked_proj, ip='127.0.0.1')
        self.assertEqual(dup.outcome, VoteAttemptOutcome.REJECTED_DUPLICATE)

        response = self.client.get(reverse('organizer_dashboard'), **self._auth_headers())
        html = response.content.decode('utf-8')

        self.assertIn('Rate limited', html)
        self.assertIn('Duplicate', html)
        self.assertNotIn('Rejectedratelimit', html)
        self.assertNotIn('Rejectedduplicate', html)
        self.assertIn('accepted actions (votes + comments)', html)

        # Only blocked_proj should appear in the blocked-attempts table.
        self.assertIn(f'data-project-id="{blocked_proj.pk}"', html)
        self.assertNotIn(f'data-project-id="{clean_proj.pk}"', html)

    def test_progress_page_deleted_and_redirects(self):
        template_path = Path(settings.BASE_DIR) / 'templates' / 'judging' / 'organizer_progress.html'
        self.assertFalse(template_path.exists(), 'organizer_progress.html should be deleted')

        resp = self.client.get(reverse('organizer_progress_page'), **self._auth_headers())
        self.assertRedirects(resp, reverse('organizer_dashboard'))

    def test_event_html_datetime_local_converts_to_utc_while_service_stays_strict(self):
        # GET pages use datetime-local labelled UTC.
        list_html = self.client.get(reverse('organizer_events'), **self._auth_headers()).content.decode('utf-8')
        self.assertIn('type="datetime-local"', list_html)
        self.assertIn('(UTC)', list_html)

        dates_html = self.client.get(reverse('organizer_event_dates', args=[self.event.pk]), **self._auth_headers()).content.decode('utf-8')
        self.assertIn('type="datetime-local"', dates_html)
        self.assertIn('(UTC)', dates_html)

        # POST naive datetime-local via HTML view saves as UTC.
        create_resp = self.client.post(reverse('organizer_events'), {
            'name': 'UTC Local Event',
            'slug': 'utc-local-event',
            'submissions_open_at': '2026-09-01T09:30',
            'submissions_close_at': '2026-09-10T18:45',
            'voting_opens_at': '2026-09-11T08:00',
            'voting_closes_at': '2026-09-12T20:00',
        }, **self._auth_headers())
        self.assertEqual(create_resp.status_code, 302)
        created = Event.objects.get(slug='utc-local-event')
        self.assertEqual(created.submissions_open_at, datetime(2026, 9, 1, 9, 30, tzinfo=dt_timezone.utc))
        self.assertEqual(created.submissions_close_at, datetime(2026, 9, 10, 18, 45, tzinfo=dt_timezone.utc))

        # Edit dates via HTML view with naive datetime-local also saves as UTC.
        update_resp = self.client.post(reverse('organizer_event_dates', args=[created.pk]), {
            'name': 'UTC Local Event',
            'slug': 'utc-local-event',
            'submissions_open_at': '2026-09-02T10:00',
            'submissions_close_at': '2026-09-15T22:15',
            'voting_access': 'OPEN',
        }, **self._auth_headers())
        self.assertEqual(update_resp.status_code, 302)
        created.refresh_from_db()
        self.assertEqual(created.submissions_open_at, datetime(2026, 9, 2, 10, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(created.submissions_close_at, datetime(2026, 9, 15, 22, 15, tzinfo=dt_timezone.utc))

        # Service/API layer stays strict and rejects naive datetimes.
        with self.assertRaisesRegex(ValueError, 'Naive datetimes are not allowed'):
            events_services.create_event(
                self.organizer_actor,
                name='Strict Fail',
                slug='strict-fail',
                submissions_close_at='2026-09-15T22:15',
            )
        with self.assertRaisesRegex(ValueError, 'Naive datetimes are not allowed'):
            events_services.update_event(
                self.organizer_actor,
                created,
                submissions_close_at='2026-09-20T12:00',
            )

    def test_audit_log_details_are_closed_key_value_pairs(self):
        audit_services.record(
            self.organizer_actor,
            'test.detail_check',
            self.event,
            {'scores_count': 4, 'previous_scores': {'impact': '4.00'}},
        )
        response = self.client.get(reverse('organizer_audit_log_page'), **self._auth_headers())
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')

        self.assertIn('<details class="audit-details">', html)
        self.assertNotIn('<details class="audit-details" open', html)
        self.assertIn('<dt>Scores count</dt>', html)
        self.assertRegex(html, r'<dd>\s*4\s*</dd>')
        self.assertIn('<dt>Previous scores</dt>', html)
        self.assertIn('<dt>Impact</dt>', html)

    def test_all_templates_have_no_inline_styles_or_hex_and_css_has_no_aliases(self):
        templates_dir = Path(settings.BASE_DIR) / 'templates'
        hex_re = re.compile(r'#[0-9a-fA-F]{3,8}\b')
        style_attr_re = re.compile(r'\sstyle\s*=', re.IGNORECASE)
        style_tag_re = re.compile(r'<style\b', re.IGNORECASE)

        offenders = []
        for path in sorted(templates_dir.rglob('*.html')):
            text = path.read_text(encoding='utf-8')
            if style_attr_re.search(text) or style_tag_re.search(text) or hex_re.search(text):
                offenders.append(str(path.relative_to(templates_dir)))
        self.assertEqual(offenders, [], f'Templates contain inline styles or hex colours: {offenders}')

        css_path = Path(settings.BASE_DIR) / 'static' / 'css' / 'rubric.css'
        css_text = css_path.read_text(encoding='utf-8')
        hex_lines = [line.strip() for line in css_text.splitlines() if hex_re.search(line)]
        self.assertEqual(len(hex_lines), 10, f'Expected exactly 10 token hex lines in rubric.css, got {len(hex_lines)}: {hex_lines}')
        for line in hex_lines:
            self.assertIn('light-dark(', line)

        for alias in ['--bg-page', '--text-primary', '--border-subtle', '.actor-badge', '.banner-warning', '.project-card', '.detail-section', '.form-actions']:
            self.assertNotIn(alias, css_text, f'Legacy alias {alias} still present in rubric.css')
