"""Tests for safe restarts (--on-boot), production demo token rejection, and empty-run publish refusal."""

import io
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.actors import Actor
from accounts.models import AuthToken, DEMO_SEED_TOKENS, EventMembership, EventRole, User
from audit.models import AuditLogEntry
from events.models import Event, Track
from judging.models import (
    AssignmentStatus,
    JudgeAssignment,
    NormalizationRun,
    NormalizedScore,
    Rubric,
    RubricCriterion,
)
from services import judging as judging_services
from services import normalization as norm_services
from submissions.models import Project, ProjectStatus
from teams.models import Team


class SeedOnBootTests(TestCase):
    def test_entrypoint_uses_on_boot_flag(self):
        entrypoint = (Path(__file__).resolve().parents[1] / 'entrypoint.sh').read_text(encoding='utf-8')
        self.assertIn('seed_fixtures --on-boot', entrypoint)

    @override_settings(RUBRIC_PRODUCTION=True)
    def test_on_boot_does_nothing_in_production_even_on_empty_db(self):
        out = io.StringIO()
        call_command('seed_fixtures', '--on-boot', stdout=out)
        self.assertIn('Skipping seed_fixtures --on-boot', out.getvalue())
        self.assertEqual(Event.objects.count(), 0)
        self.assertEqual(Project.objects.count(), 0)

    @override_settings(RUBRIC_PRODUCTION=False)
    def test_on_boot_seeds_empty_db_then_preserves_edits_and_current_event(self):
        out1 = io.StringIO()
        call_command('seed_fixtures', '--on-boot', stdout=out1)
        seeded_event = Event.objects.get(external_id='evt_01')
        self.assertTrue(seeded_event.is_current)

        # Simulate organizer edits and switching the current event
        seeded_event.name = 'Edited Live Event Name'
        seeded_event.is_current = False
        seeded_event.save(update_fields=['name', 'is_current'])

        project = Project.objects.filter(event=seeded_event).order_by('id').first()
        project.title = 'Edited Live Project Title'
        project.save(update_fields=['title'])

        other_event = Event.objects.create(
            slug='real-live-event',
            name='Real Live Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
            is_current=True,
        )

        import_audits_before = AuditLogEntry.objects.filter(action='fixture.import').count()

        # Second --on-boot run must skip completely
        out2 = io.StringIO()
        call_command('seed_fixtures', '--on-boot', stdout=out2)
        self.assertIn('Skipping seed_fixtures --on-boot', out2.getvalue())

        seeded_event.refresh_from_db()
        other_event.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(seeded_event.name, 'Edited Live Event Name')
        self.assertFalse(seeded_event.is_current)
        self.assertTrue(other_event.is_current)
        self.assertEqual(project.title, 'Edited Live Project Title')
        self.assertEqual(
            AuditLogEntry.objects.filter(action='fixture.import').count(),
            import_audits_before,
        )

    @override_settings(RUBRIC_PRODUCTION=False)
    def test_without_on_boot_flag_still_seeds_when_event_exists(self):
        Event.objects.create(
            slug='existing-event',
            name='Existing Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
            is_current=True,
        )
        with patch.dict('os.environ', {'RUBRIC_SEED_DEMO_LOGINS': 'false'}):
            call_command('seed_fixtures', stdout=io.StringIO())
        self.assertTrue(Event.objects.filter(external_id='evt_01').exists())


class ProductionDemoTokenRejectionTests(TestCase):
    def setUp(self):
        self.client = Client()
        with patch.dict('os.environ', {'RUBRIC_SEED_DEMO_LOGINS': 'true'}):
            call_command('seed_fixtures', stdout=io.StringIO())
        self.organizer = User.objects.get(email='organizer@rubric.local')
        _, self.real_token = AuthToken.create_token(self.organizer, label='real-session')

    @override_settings(RUBRIC_PRODUCTION=True)
    def test_all_known_demo_tokens_rejected_in_production_via_header_and_cookie(self):
        protected_url = reverse('organizer_progress')
        for name, raw_token in DEMO_SEED_TOKENS.items():
            with self.subTest(persona=name, via='header'):
                resp = self.client.get(protected_url, HTTP_AUTHORIZATION=f'Bearer {raw_token}')
                self.assertEqual(resp.status_code, 401)
            with self.subTest(persona=name, via='cookie'):
                self.client.cookies['session'] = raw_token
                resp = self.client.get(protected_url)
                self.assertEqual(resp.status_code, 401)
                del self.client.cookies['session']

        # Real non-demo token still authenticates in production
        ok_resp = self.client.get(protected_url, HTTP_AUTHORIZATION=f'Bearer {self.real_token}')
        self.assertEqual(ok_resp.status_code, 200)

    @override_settings(RUBRIC_PRODUCTION=False)
    def test_demo_token_still_works_outside_production(self):
        resp = self.client.get(
            reverse('organizer_progress'),
            HTTP_AUTHORIZATION=f"Bearer {DEMO_SEED_TOKENS['organizer']}",
        )
        self.assertEqual(resp.status_code, 200)


class PublishEmptyNormalizationRunTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.event = Event.objects.create(
            slug='empty-pub-event',
            name='Empty Publish Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
            is_current=True,
        )
        self.track = Track.objects.create(event=self.event, name='General')
        self.organizer = User.objects.create_user(email='pub-org@example.org', password='password123')
        EventMembership.objects.create(event=self.event, user=self.organizer, role=EventRole.ORGANIZER)
        _, self.org_tok = AuthToken.create_token(self.organizer, label='org-tok')
        self.org_actor = Actor(self.organizer, self.event)

        team = Team.objects.create(event=self.event, name='Team A', invite_code='empty-pub-a')
        self.project = Project.objects.create(
            event=self.event,
            team=team,
            track=self.track,
            title='Project A',
            summary='Summary',
            status=ProjectStatus.SUBMITTED,
        )

    def test_refuses_publishing_run_with_zero_scores(self):
        empty_run = NormalizationRun.objects.create(event=self.event, method_name='empty')
        with self.assertRaises(ValueError) as ctx:
            norm_services.publish_run(self.org_actor, empty_run.pk)
        self.assertIn('no ranked projects', str(ctx.exception).lower())
        empty_run.refresh_from_db()
        self.assertIsNone(empty_run.published_at)

        resp = self.client.post(
            reverse('organizer_normalization_publish', kwargs={'run_id': empty_run.pk}),
            HTTP_AUTHORIZATION=f'Bearer {self.org_tok}',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn('no ranked projects', resp.content.decode('utf-8').lower())

    def test_refuses_publishing_run_with_only_unranked_scores_and_keeps_existing_published(self):
        # Create and publish a valid ranked run
        judge = User.objects.create_user(email='pub-jdg@example.org', password='password123')
        EventMembership.objects.create(event=self.event, user=judge, role=EventRole.JUDGE)
        rubric = Rubric.objects.create(event=self.event, name='Rubric')
        crit = RubricCriterion.objects.create(rubric=rubric, name='quality', weight=1, max_score=5)
        assignment = JudgeAssignment.objects.create(
            event=self.event, judge=judge, project=self.project, status=AssignmentStatus.PENDING,
        )
        judging_services.submit_ballot(Actor(judge, self.event), assignment.pk, {str(crit.pk): 4})
        ranked_run = norm_services.run(self.org_actor)
        norm_services.publish_run(self.org_actor, ranked_run.pk)

        unranked_run = NormalizationRun.objects.create(event=self.event, method_name='unranked')
        NormalizedScore.objects.create(run=unranked_run, project=self.project, rank=None)

        publish_audits_before = AuditLogEntry.objects.filter(action='normalization.publish').count()
        with self.assertRaises(ValueError):
            norm_services.publish_run(self.org_actor, unranked_run.pk)

        ranked_run.refresh_from_db()
        unranked_run.refresh_from_db()
        self.assertIsNotNone(ranked_run.published_at)
        self.assertIsNone(unranked_run.published_at)
        self.assertEqual(
            AuditLogEntry.objects.filter(action='normalization.publish').count(),
            publish_audits_before,
        )
