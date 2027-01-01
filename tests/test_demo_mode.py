from io import StringIO
import os

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.actors import Actor
from accounts.models import AuthToken, EventMembership, EventRole, User
from events.models import Event, Prize, Track
from judging.models import (
    AssignmentStatus,
    JudgeAssignment,
    NormalizationRun,
    NormalizedScore,
)
from services import assignment as assignment_services
from submissions.models import Project


class DemoModeAndUiTests(TestCase):
    def test_rubric_demo_mode_defaults_false(self):
        if os.environ.get('RUBRIC_DEMO_MODE', '').strip().lower() not in ('1', 'true', 'yes', 'on'):
            self.assertFalse(settings.RUBRIC_DEMO_MODE)

    def test_seed_demo_structure_accounts_and_ui(self):
        out = StringIO()
        call_command('seed_demo', stdout=out)

        event = Event.objects.get(slug='rubric-demo')
        self.assertEqual(event.name, 'Rubric Demo Hackathon')
        self.assertTrue(event.is_current)

        # Dates relative to now: submissions closed, voting open.
        now = timezone.now()
        self.assertLess(event.submissions_close_at, now)
        self.assertLess(event.voting_opens_at, now)
        self.assertGreater(event.voting_closes_at, now)

        self.assertEqual(Track.objects.filter(event=event).count(), 5)
        self.assertEqual(Prize.objects.filter(event=event).count(), 3)
        self.assertEqual(
            EventMembership.objects.filter(event=event, role=EventRole.JUDGE).count(),
            10,
        )

        projects = list(Project.objects.filter(event=event))
        self.assertEqual(len(projects), 24)
        for p in projects:
            self.assertTrue(p.summary.strip())
            self.assertTrue(p.description.strip())
            for url_val in (p.repo_url, p.live_url, p.demo_video_url):
                self.assertTrue(url_val.startswith('https://example.com/'), url_val)

        # Exactly 1 duplicate flagged.
        duplicates = [p for p in projects if p.is_duplicate_of_id is not None]
        self.assertEqual(len(duplicates), 1)

        # Connected judge graph (1 component).
        health = assignment_services.compute_graph_health(event)
        self.assertEqual(health['n_components'], 1)

        # Normalization run created and published.
        pub_run = NormalizationRun.objects.get(event=event, published_at__isnull=False)
        params = pub_run.parameters
        constant_flags = [f for f in params.get('judge_flags', []) if f.get('type') == 'constant_judge']
        self.assertEqual(len(constant_flags), 1)

        dup_keys = {p.external_id for p in duplicates}
        thin_projects = [
            pkey for pkey, pflags in params.get('project_flags', {}).items()
            if pkey not in dup_keys and any(f.get('type') == 'thin_batch' for f in pflags)
        ]
        self.assertEqual(sorted(thin_projects), ['demo_prj_19', 'demo_prj_20'])

        # Judge bias diversity (clearly harsh and clearly generous judges present).
        judge_means = [
            s['mean'] for s in params.get('judge_stats', {}).values() if s.get('n', 0) >= 2
        ]
        if judge_means:
            self.assertGreater(max(judge_means) - min(judge_means), 1.5)

        # Demo accounts: no usable passwords, no fixed tokens.
        self.assertEqual(AuthToken.objects.count(), 0)

        organizer = User.objects.get(email='organizer-demo@example.com')
        self.assertFalse(organizer.is_site_admin)
        self.assertFalse(organizer.has_usable_password())
        self.assertTrue(
            EventMembership.objects.filter(event=event, user=organizer, role=EventRole.ORGANIZER).exists()
        )

        demo_judge = User.objects.get(email='judge-demo@example.com')
        self.assertFalse(demo_judge.has_usable_password())
        pending_count = JudgeAssignment.objects.filter(
            event=event, judge=demo_judge, status=AssignmentStatus.PENDING
        ).count()
        self.assertEqual(pending_count, 3)

        demo_participant = User.objects.get(email='participant-demo@example.com')
        self.assertFalse(demo_participant.has_usable_password())
        ranked_owned = NormalizedScore.objects.filter(
            run=pub_run,
            rank__isnull=False,
            project__team__memberships__user=demo_participant,
        ).exists()
        self.assertTrue(ranked_owned, 'Demo participant should own a ranked project')

        # Public standings page renders published demo standings.
        standings_resp = self.client.get(reverse('public_standings', args=['rubric-demo']))
        self.assertEqual(standings_resp.status_code, 200)
        self.assertContains(standings_resp, 'GridPulse Microgrid Planner')

        # Create temporary test token only for inspecting authenticated pages (not created by seed_demo).
        _, org_tok = AuthToken.create_token(organizer)
        org_headers = {'HTTP_AUTHORIZATION': f'Bearer {org_tok}'}

        # 1. Normalization page labels and non-clipping table class.
        norm_resp = self.client.get(reverse('organizer_normalization'), **org_headers)
        self.assertEqual(norm_resp.status_code, 200)
        self.assertContains(norm_resp, 'Evidence from this event')
        self.assertNotContains(norm_resp, 'Real fixture evidence')
        self.assertContains(norm_resp, 'Shrinkage (v1)')
        self.assertNotContains(norm_resp, 'empirical_bayes_shrinkage_v1')
        self.assertContains(norm_resp, 'evidence-grid-wide')
        self.assertContains(norm_resp, 'data-table-compact')

        # 2. Dashboard puts unfinished judges first and finished judges in closed <details>.
        dash_resp = self.client.get(reverse('organizer_dashboard'), **org_headers)
        self.assertEqual(dash_resp.status_code, 200)
        dash_html = dash_resp.content.decode('utf-8')
        self.assertIn('<details class="finished-judges-details">', dash_html)
        self.assertNotIn('<details class="finished-judges-details" open', dash_html)
        unfinished_pos = dash_html.index('Nadia Okafor')
        details_pos = dash_html.index('Finished judges (9)')
        finished_pos = dash_html.index('Martin Halvorsen')
        self.assertLess(unfinished_pos, details_pos)
        self.assertLess(details_pos, finished_pos)

        # 3. Ballot capitalises criterion names.
        _, judge_tok = AuthToken.create_token(demo_judge)
        pending_assignment = JudgeAssignment.objects.filter(
            event=event, judge=demo_judge, status=AssignmentStatus.PENDING
        ).first()
        ballot_resp = self.client.get(
            reverse('judge_ballot', args=[pending_assignment.pk]),
            HTTP_AUTHORIZATION=f'Bearer {judge_tok}',
        )
        self.assertEqual(ballot_resp.status_code, 200)
        self.assertContains(ballot_resp, '<label class="field-label">Functionality</label>')
        self.assertContains(ballot_resp, '<label class="field-label">Quality</label>')
        self.assertContains(ballot_resp, '<label class="field-label">Innovation</label>')

        # Idempotent re-run keeps exact counts.
        call_command('seed_demo', stdout=StringIO())
        self.assertEqual(Project.objects.filter(event=event).count(), 24)
        self.assertEqual(Event.objects.count(), 1)

    @override_settings(RUBRIC_DEMO_MODE=False)
    def test_reset_demo_refuses_when_demo_mode_off(self):
        with self.assertRaisesRegex(CommandError, 'RUBRIC_DEMO_MODE'):
            call_command('reset_demo')

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_reset_demo_refuses_when_non_demo_event_exists(self):
        Event.objects.create(
            name='Real Event',
            slug='real-event',
            submissions_close_at=timezone.now(),
            is_current=True,
        )
        with self.assertRaisesRegex(CommandError, 'real-event'):
            call_command('reset_demo')
        with self.assertRaisesRegex(CommandError, 'real-event'):
            call_command('reset_demo', '--if-empty')

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_reset_demo_refuses_when_users_exist_without_demo_event(self):
        User.objects.create_user(
            email='real-user@example.org',
            password='safe-password-123!',
            display_name='Real User',
        )
        with self.assertRaisesRegex(CommandError, 'user accounts'):
            call_command('reset_demo')

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_reset_demo_if_empty_skips_when_demo_exists(self):
        call_command('seed_demo', stdout=StringIO())
        out = StringIO()
        call_command('reset_demo', '--if-empty', stdout=out)
        self.assertIn('Skipping reset_demo --if-empty', out.getvalue())

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_reset_demo_refuses_non_postgresql_when_wiping(self):
        call_command('seed_demo', stdout=StringIO())
        with self.assertRaisesRegex(CommandError, 'PostgreSQL'):
            call_command('reset_demo')
