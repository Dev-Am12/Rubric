from datetime import timedelta
from io import StringIO
import os
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
import yaml

from accounts.actors import Actor
from accounts.models import AuthAttempt, AuthToken, EventMembership, EventRole, User
from events import services as events_services
from events.models import Event, Prize, Track
from judging.models import (
    AssignmentStatus,
    JudgeAssignment,
    NormalizationRun,
    NormalizedScore,
)
from services import accounts as accounts_services
from services import assignment as assignment_services
from services import judging as judging_services
from services import voting as voting_services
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
            self.assertGreaterEqual(p.submitted_at, event.submissions_open_at, p.external_id)
            self.assertLessEqual(p.submitted_at, event.submissions_close_at, p.external_id)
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
        # Mock vendor so this test never drops a schema on any database backend.
        with patch.object(connection, 'vendor', 'sqlite'):
            with self.assertRaisesRegex(CommandError, 'PostgreSQL'):
                call_command('reset_demo')


class DemoModeFeatureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('seed_demo', stdout=StringIO())
        cls.event = Event.objects.get(slug='rubric-demo')
        cls.organizer = User.objects.get(email='organizer-demo@example.com')
        cls.judge = User.objects.get(email='judge-demo@example.com')
        cls.participant = User.objects.get(email='participant-demo@example.com')
        cls.track = Track.objects.filter(event=cls.event).first()
        cls.prize = Prize.objects.filter(event=cls.event).first()
        cls.org_actor = Actor(user=cls.organizer, event=cls.event)
        cls.participant_actor = Actor(user=cls.participant, event=cls.event)

    def _org_headers(self):
        _, tok = AuthToken.create_token(self.organizer)
        return {'HTTP_AUTHORIZATION': f'Bearer {tok}'}

    def _csrf_client(self, secure=False):
        client = Client(enforce_csrf_checks=True)
        extra = (
            {
                'HTTP_HOST': 'rubric.example.org',
                'HTTP_ORIGIN': 'https://rubric.example.org',
                'HTTP_X_FORWARDED_PROTO': 'https',
            }
            if secure else {}
        )
        resp = client.get('/', **extra)
        self.assertEqual(resp.status_code, 200)
        token = client.cookies['csrftoken'].value
        return client, token, extra

    @override_settings(RUBRIC_DEMO_MODE=False)
    def test_demo_mode_off_hides_ui_returns_404_and_allows_normal_actions(self):
        landing = self.client.get('/')
        self.assertEqual(landing.status_code, 200)
        self.assertNotContains(landing, 'Demo: data resets daily. The first load after a quiet period can be slow.')
        self.assertNotContains(landing, 'Try as organizer')
        self.assertNotContains(landing, 'Try as judge')
        self.assertNotContains(landing, 'Try as participant')
        self.assertContains(landing, 'Create account')

        # Outside demo mode, sign-in shows Create account and /accounts/register shows the form.
        login_page = self.client.get(reverse('login'))
        self.assertEqual(login_page.status_code, 200)
        self.assertContains(login_page, 'Create account')
        reg_page = self.client.get(reverse('register'))
        self.assertEqual(reg_page.status_code, 200)
        self.assertContains(reg_page, 'id="register-form"')

        for role in ('organizer', 'judge', 'participant'):
            self.assertEqual(self.client.post(reverse('demo_login', args=[role])).status_code, 404)
            self.assertEqual(self.client.get(reverse('demo_login', args=[role])).status_code, 404)

        # Normal registration, track/prize/event edits, invites, and resets still work.
        new_user, _ = accounts_services.register('normal@example.org', 'safe-pass-123', 'Normal')
        self.assertEqual(new_user.email, 'normal@example.org')
        new_track = events_services.create_track(self.org_actor, event=self.event, name='Normal Track')
        events_services.update_track(self.org_actor, new_track, name='Normal Track Edited')
        new_prize = events_services.create_prize(self.org_actor, event=self.event, rank_label='Honorable Mention')
        events_services.update_prize(self.org_actor, new_prize, description='Nice work')
        voting_services.close_voting_now(self.org_actor, self.event)
        voting_services.open_voting_now(self.org_actor, self.event)
        invite, invite_tok = judging_services.create_judge_invite(self.org_actor, self.event, 'invited@example.org')
        self.assertIsNotNone(invite.pk)
        reset_obj, reset_tok = accounts_services.create_password_reset_token(
            self.org_actor, self.event, self.participant.email,
        )
        self.assertIsNotNone(reset_obj.pk)
        accounts_services.use_password_reset_token(reset_tok, 'new-safe-pass-123')
        other = events_services.create_event(
            self.org_actor,
            name='Other Event',
            slug='other-event',
            submissions_close_at=timezone.now() + timedelta(days=5),
        )
        events_services.update_event(self.org_actor, other, name='Other Event Updated')
        events_services.set_current_event(self.org_actor, other)
        events_services.set_current_event(self.org_actor, self.event)
        # Accept invite while off
        invited_user = User.objects.create_user(email='invited@example.org', password='safe-pass-123', display_name='Invited')
        judging_services.accept_judge_invite(Actor(user=invited_user, event=self.event), invite_tok)

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_demo_mode_banner_buttons_csrf_sessions_and_rate_limit(self):
        landing = self.client.get('/')
        self.assertEqual(landing.status_code, 200)
        self.assertContains(landing, 'Demo: data resets daily. The first load after a quiet period can be slow.')
        self.assertContains(landing, 'Try as organizer')
        self.assertContains(landing, 'Try as judge')
        self.assertContains(landing, 'Try as participant')
        self.assertNotContains(landing, 'Create account')
        landing_html = landing.content.decode('utf-8')
        self.assertLess(landing_html.index('Try as organizer'), landing_html.index('Browse projects'))

        # Sign-in hides Create account; /accounts/register explains demo mode instead of showing the form.
        login_page = self.client.get(reverse('login'))
        self.assertEqual(login_page.status_code, 200)
        self.assertNotContains(login_page, 'Create account')

        reg_get = self.client.get(reverse('register'))
        self.assertEqual(reg_get.status_code, 200)
        self.assertContains(reg_get, 'Registration is disabled in demo mode')
        self.assertNotContains(reg_get, 'id="register-form"')

        # Landing dates read clearly for closed submissions and open voting.
        self.assertContains(landing, 'Closed on ')
        self.assertContains(landing, 'Open until ')

        # How scoring works clarifies worked example/figures come from fixtures.json.
        scoring_page = self.client.get(reverse('how_scoring_works'))
        self.assertEqual(scoring_page.status_code, 200)
        self.assertContains(scoring_page, 'fixtures.json')
        self.assertContains(scoring_page, 'not the event currently shown on screen')

        # Unknown role returns 404 even in demo mode.
        self.assertEqual(self.client.post(reverse('demo_login', args=['admin'])).status_code, 404)

        # GET on demo login returns 405 in demo mode.
        self.assertEqual(self.client.get(reverse('demo_login', args=['organizer'])).status_code, 405)

        # Missing CSRF token is refused with 403.
        csrf_client, csrf_token, _ = self._csrf_client()
        no_csrf = csrf_client.post(reverse('demo_login', args=['organizer']))
        self.assertEqual(no_csrf.status_code, 403)

        # Valid CSRF POST creates a normal session for each persona.
        expected = [
            ('organizer', '/organizer', 'Organizer dashboard'),
            ('judge', '/judge/queue', 'My queue'),
            ('participant', '/my/submissions', 'My submissions'),
        ]
        for role, target, marker in expected:
            c, tok, _ = self._csrf_client()
            resp = c.post(reverse('demo_login', args=[role]), {'csrfmiddlewaretoken': tok})
            self.assertEqual(resp.status_code, 302, resp.content[400:1400].decode('utf-8', errors='replace'))
            self.assertEqual(resp['Location'], target)
            self.assertIn('session', c.cookies)
            page = c.get(target)
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, marker)
            self.assertContains(page, 'Demo: data resets daily. The first load after a quiet period can be slow.')

        # Rate limit blocks after 10 attempts per IP.
        AuthAttempt.objects.all().delete()
        for _ in range(10):
            r = self.client.post(reverse('demo_login', args=['judge']), REMOTE_ADDR='198.51.100.7')
            self.assertEqual(r.status_code, 302)
        blocked = self.client.post(reverse('demo_login', args=['judge']), REMOTE_ADDR='198.51.100.7')
        self.assertEqual(blocked.status_code, 429)

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_demo_login_hidden_and_404_when_rubric_demo_not_current(self):
        other = Event.objects.create(
            name='Non Demo Current',
            slug='non-demo-current',
            submissions_close_at=timezone.now() + timedelta(days=2),
            is_current=False,
        )
        self.event.is_current = False
        self.event.save(update_fields=['is_current'])
        other.is_current = True
        other.save(update_fields=['is_current'])

        landing = self.client.get('/')
        self.assertEqual(landing.status_code, 200)
        self.assertNotContains(landing, 'Try as organizer')
        self.assertEqual(self.client.post(reverse('demo_login', args=['organizer'])).status_code, 404)

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_demo_mode_refuses_mutations_in_services_and_views(self):
        # Pre-create valid invite and reset token while briefly turning demo mode off.
        with override_settings(RUBRIC_DEMO_MODE=False):
            _, invite_tok = judging_services.create_judge_invite(self.org_actor, self.event, 'pre-invite@example.org')
            _, reset_tok = accounts_services.create_password_reset_token(
                self.org_actor, self.event, self.participant.email,
            )
            other_event = Event.objects.create(
                name='Other Inactive',
                slug='other-inactive',
                submissions_close_at=timezone.now() + timedelta(days=5),
                is_current=False,
            )
            EventMembership.objects.get_or_create(event=other_event, user=self.organizer, role=EventRole.ORGANIZER)

        # Direct service-layer refusals
        calls = [
            lambda: accounts_services.register('blocked@example.org', 'safe-pass-123', 'Blocked'),
            lambda: events_services.create_event(self.org_actor, name='X', slug='x', submissions_close_at=timezone.now() + timedelta(days=1)),
            lambda: events_services.update_event(self.org_actor, self.event, name='Renamed'),
            lambda: events_services.set_current_event(self.org_actor, other_event),
            lambda: events_services.create_track(self.org_actor, event=self.event, name='Blocked Track'),
            lambda: events_services.update_track(self.org_actor, self.track, name='Blocked Edit'),
            lambda: events_services.create_prize(self.org_actor, event=self.event, rank_label='Blocked Prize'),
            lambda: events_services.update_prize(self.org_actor, self.prize, description='Blocked Edit'),
            lambda: voting_services.open_voting_now(self.org_actor, self.event),
            lambda: voting_services.close_voting_now(self.org_actor, self.event),
            lambda: judging_services.create_judge_invite(self.org_actor, self.event, 'newjudge@example.org'),
            lambda: judging_services.accept_judge_invite(self.participant_actor, invite_tok),
            lambda: accounts_services.create_password_reset_token(self.org_actor, self.event, self.participant.email),
            lambda: accounts_services.use_password_reset_token(reset_tok, 'new-pass-123'),
        ]
        for fn in calls:
            with self.assertRaisesRegex(ValueError, 'disabled in demo mode'):
                fn()

        # View-layer refusals show the clear message cleanly (no 500s).
        headers = self._org_headers()
        reg_resp = self.client.post(reverse('register'), {
            'email': 'blocked@example.org', 'password': 'safe-pass-123', 'display_name': 'Blocked',
        })
        self.assertEqual(reg_resp.status_code, 400)
        self.assertContains(reg_resp, 'disabled in demo mode', status_code=400)

        view_checks = [
            (reverse('organizer_events'), {'name': 'X', 'submissions_close_at': '2027-02-01T12:00'}),
            (reverse('organizer_event_dates', args=[self.event.pk]), {'name': 'Renamed', 'slug': self.event.slug, 'submissions_close_at': '2027-02-01T12:00', 'voting_access': 'OPEN'}),
            (reverse('organizer_event_make_current', args=[other_event.pk]), {}),
            (reverse('organizer_event_tracks', args=[self.event.pk]), {'name': 'Blocked Track'}),
            (reverse('organizer_event_track_edit', args=[self.event.pk, self.track.pk]), {'name': 'Blocked Edit'}),
            (reverse('organizer_event_prizes', args=[self.event.pk]), {'rank_label': 'Blocked Prize'}),
            (reverse('organizer_event_prize_edit', args=[self.event.pk, self.prize.pk]), {'rank_label': 'Blocked Edit'}),
            (reverse('organizer_voting_open_now', args=[self.event.pk]), {}),
            (reverse('organizer_voting_close_now', args=[self.event.pk]), {}),
            (reverse('organizer_judges'), {'email': 'newjudge@example.org'}),
            (reverse('organizer_password_reset_create'), {'email': self.participant.email}),
        ]
        for url, data in view_checks:
            resp = self.client.post(url, data, **headers)
            self.assertIn(resp.status_code, (200, 400), f'Unexpected status for {url}: {resp.status_code}')
            self.assertContains(resp, 'disabled in demo mode', status_code=resp.status_code)

        # Password reset confirm view also shows clear message.
        reset_resp = self.client.post(
            reverse('password_reset_confirm', args=[reset_tok]),
            {'new_password': 'new-password-123', 'confirm_password': 'new-password-123'},
        )
        self.assertEqual(reset_resp.status_code, 400)
        self.assertContains(reset_resp, 'disabled in demo mode', status_code=400)

    @override_settings(
        RUBRIC_DEMO_MODE=True,
        RUBRIC_PRODUCTION=True,
        RUBRIC_COOKIE_SECURE=True,
        SESSION_COOKIE_SECURE=True,
        CSRF_COOKIE_SECURE=True,
        SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    )
    def test_demo_mode_together_with_production_mode(self):
        client, csrf_token, extra = self._csrf_client(secure=True)
        resp = client.post(
            reverse('demo_login', args=['organizer']),
            {'csrfmiddlewaretoken': csrf_token},
            HTTP_X_FORWARDED_FOR='10.0.0.1, 203.0.113.50',
            **extra,
        )
        self.assertEqual(resp.status_code, 302, resp.content[400:1400].decode('utf-8', errors='replace'))
        self.assertEqual(resp['Location'], '/organizer')
        self.assertTrue(client.cookies['session']['secure'])

        # Banner is shown and mutations stay disabled in production+demo mode.
        dash = client.get('/organizer', **extra)
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, 'Demo: data resets daily. The first load after a quiet period can be slow.')
        with self.assertRaisesRegex(ValueError, 'disabled in demo mode'):
            accounts_services.register('prod-demo@example.org', 'safe-pass-123', 'No')

        # Rate limit uses the last X-Forwarded-For entry in production mode.
        AuthAttempt.objects.all().delete()
        for _ in range(10):
            r = client.post(
                reverse('demo_login', args=['judge']),
                {'csrfmiddlewaretoken': csrf_token},
                HTTP_X_FORWARDED_FOR='10.0.0.9, 203.0.113.99',
                **extra,
            )
            self.assertEqual(r.status_code, 302)
        blocked = client.post(
            reverse('demo_login', args=['judge']),
            {'csrfmiddlewaretoken': csrf_token},
            HTTP_X_FORWARDED_FOR='10.0.0.10, 203.0.113.99',
            **extra,
        )
        self.assertEqual(blocked.status_code, 429)
        other_ip = client.post(
            reverse('demo_login', args=['judge']),
            {'csrfmiddlewaretoken': csrf_token},
            HTTP_X_FORWARDED_FOR='10.0.0.10, 203.0.113.100',
            **extra,
        )
        self.assertEqual(other_ip.status_code, 302)

    def test_entrypoint_and_env_example_document_demo_reset(self):
        root = Path(settings.BASE_DIR).parent
        entrypoint = (root / 'entrypoint.sh').read_text(encoding='utf-8')
        self.assertIn('reset_demo --if-stale', entrypoint)
        self.assertNotIn('reset_demo --if-empty', entrypoint)
        self.assertIn('RUBRIC_DEMO_MODE', entrypoint)
        self.assertIn('seed_fixtures --on-boot', entrypoint)
        self.assertIn('Starting database migrations...', entrypoint)
        self.assertIn('--access-logfile -', entrypoint)

        env_example = (root / '.env.example').read_text(encoding='utf-8')
        self.assertIn('RUBRIC_DEMO_MODE=false', env_example)
        self.assertIn('RUBRIC_CLIENT_IP_HEADER=', env_example)
        self.assertIn('reset_demo --if-stale', env_example)

    def test_render_yaml_blueprint_and_db_health_checks(self):
        root = Path(settings.BASE_DIR).parent
        blueprint = yaml.safe_load((root / 'render.yaml').read_text(encoding='utf-8'))
        self.assertNotIn('databases', blueprint)
        services = blueprint.get('services', [])
        self.assertEqual(len(services), 1)
        svc = services[0]
        self.assertEqual(svc['type'], 'web')
        self.assertEqual(svc['runtime'], 'docker')
        self.assertEqual(svc['region'], 'singapore')
        self.assertEqual(svc['plan'], 'free')
        self.assertEqual(svc['autoDeployTrigger'], 'checksPass')

        env_map = {item['key']: item for item in svc['envVars']}
        self.assertEqual(env_map['PORT']['value'], '8080')
        self.assertEqual(env_map['RUBRIC_PRODUCTION']['value'], 'true')
        self.assertEqual(env_map['RUBRIC_DEMO_MODE']['value'], 'true')
        self.assertEqual(env_map['RUBRIC_CLIENT_IP_HEADER']['value'], 'CF-Connecting-IP')
        for secret_key in ('DATABASE_URL', 'DJANGO_SECRET_KEY', 'DJANGO_ALLOWED_HOSTS'):
            self.assertIs(env_map[secret_key].get('sync'), False)
            self.assertNotIn('value', env_map[secret_key])

    @override_settings(RUBRIC_DEMO_MODE=True)
    def test_reset_demo_if_stale_skips_fresh_and_attempts_reset_when_stale(self):
        # Freshly seeded demo (<24h) skips cleanly.
        out = StringIO()
        call_command('reset_demo', '--if-stale', stdout=out)
        self.assertIn('Skipping reset_demo --if-stale', out.getvalue())

        # Stale demo (>24h) proceeds to reset path (mock vendor so no schema is dropped in tests).
        stale_dt = timezone.now() - timedelta(hours=25)
        from importer.management.commands.reset_demo import Command as ResetDemoCmd
        with patch.object(ResetDemoCmd, '_last_demo_seed_at', return_value=stale_dt):
            with patch.object(connection, 'vendor', 'sqlite'):
                with self.assertRaisesRegex(CommandError, 'PostgreSQL'):
                    call_command('reset_demo', '--if-stale')

        # Refuses when demo mode is off even with --if-stale.
        with override_settings(RUBRIC_DEMO_MODE=False):
            with self.assertRaisesRegex(CommandError, 'RUBRIC_DEMO_MODE'):
                call_command('reset_demo', '--if-stale')

    def test_client_ip_header_validation_and_production_gate(self):
        rf = RequestFactory()

        # Production + valid IPv4 header wins over X-Forwarded-For and REMOTE_ADDR.
        with override_settings(RUBRIC_PRODUCTION=True, RUBRIC_CLIENT_IP_HEADER='CF-Connecting-IP'):
            req = rf.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='198.51.100.1, 198.51.100.2',
                HTTP_CF_CONNECTING_IP='203.0.113.42',
            )
            self.assertEqual(accounts_services.get_client_ip(req), '203.0.113.42')

            # Valid IPv6 header is accepted and normalized.
            req_v6 = rf.get('/', REMOTE_ADDR='10.0.0.1', HTTP_CF_CONNECTING_IP='2001:0db8::1')
            self.assertEqual(accounts_services.get_client_ip(req_v6), '2001:db8::1')

            # Invalid header value falls back to last X-Forwarded-For entry.
            req_bad = rf.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='198.51.100.1, 198.51.100.9',
                HTTP_CF_CONNECTING_IP='not-an-ip',
            )
            self.assertEqual(accounts_services.get_client_ip(req_bad), '198.51.100.9')

            # Multi-value header string fails ipaddress validation and falls back.
            req_multi = rf.get(
                '/',
                REMOTE_ADDR='10.0.0.1',
                HTTP_X_FORWARDED_FOR='198.51.100.1, 198.51.100.8',
                HTTP_CF_CONNECTING_IP='203.0.113.42, 203.0.113.43',
            )
            self.assertEqual(accounts_services.get_client_ip(req_multi), '198.51.100.8')

        # Outside production, RUBRIC_CLIENT_IP_HEADER is ignored.
        with override_settings(RUBRIC_PRODUCTION=False, RUBRIC_CLIENT_IP_HEADER='CF-Connecting-IP'):
            req = rf.get(
                '/',
                REMOTE_ADDR='127.0.0.1',
                HTTP_X_FORWARDED_FOR='198.51.100.2',
                HTTP_CF_CONNECTING_IP='203.0.113.42',
            )
            self.assertEqual(accounts_services.get_client_ip(req), '127.0.0.1')

    def test_landing_date_labels_for_each_state(self):
        now = timezone.now()
        # Both upcoming ("Opens on ...")
        self.event.submissions_open_at = now + timedelta(days=1)
        self.event.submissions_close_at = now + timedelta(days=5)
        self.event.voting_opens_at = now + timedelta(days=6)
        self.event.voting_closes_at = now + timedelta(days=9)
        self.event.save()
        upcoming = self.client.get('/')
        self.assertContains(upcoming, 'Opens on ', count=2)

        # Submissions open, voting closed
        self.event.submissions_open_at = now - timedelta(days=1)
        self.event.submissions_close_at = now + timedelta(days=2)
        self.event.voting_opens_at = now - timedelta(days=5)
        self.event.voting_closes_at = now - timedelta(days=1)
        self.event.save()
        mixed = self.client.get('/')
        self.assertContains(mixed, 'Open until ')
        self.assertContains(mixed, 'Closed on ')

        # Voting open with no close date ("Open now")
        self.event.voting_opens_at = now - timedelta(days=1)
        self.event.voting_closes_at = None
        self.event.save()
        no_close = self.client.get('/')
        self.assertContains(no_close, 'Open now')

    def test_dockerfile_copies_demo_and_compose_passes_demo_mode(self):
        root = Path(settings.BASE_DIR).parent
        dockerfile = (root / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn('COPY demo/ /app/demo/', dockerfile)

        compose = (root / 'docker-compose.yml').read_text(encoding='utf-8')
        self.assertIn('RUBRIC_DEMO_MODE: ${RUBRIC_DEMO_MODE:-false}', compose)

        ci_yml = (root / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')
        self.assertIn('RUBRIC_DEMO_MODE: "true"', ci_yml)
        self.assertIn('Try as organizer', ci_yml)
