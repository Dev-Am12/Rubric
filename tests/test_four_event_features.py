"""Tests for complete ballot submission, ballot audit detail, published standings, and offline password reset."""

import io
import json
from datetime import timedelta

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.actors import Actor, AnonymousActor, PermissionDenied
from accounts.models import AuthToken, EventMembership, EventRole, PasswordResetToken, User
from audit.models import AuditLogEntry
from events.models import Event, Track
from judging.models import (
    AssignmentStatus,
    Ballot,
    BallotScore,
    JudgeAssignment,
    NormalizationRun,
    Rubric,
    RubricCriterion,
)
from services import accounts as accounts_services
from services import judging as judging_services
from services import normalization as norm_services
from submissions.models import Project, ProjectStatus
from teams.models import Team


def _make_event_fixture(slug='feat-event', name='Feature Event', is_current=True):
    event = Event.objects.create(
        slug=slug,
        name=name,
        submissions_close_at=timezone.now() + timedelta(days=7),
        is_current=is_current,
    )
    track = Track.objects.create(event=event, name='Core')
    organizer = User.objects.create_user(
        email=f'org-{slug}@example.org',
        password='org-password-123',
        display_name='Event Organizer',
    )
    EventMembership.objects.create(event=event, user=organizer, role=EventRole.ORGANIZER)
    judge = User.objects.create_user(
        email=f'judge-{slug}@example.org',
        password='judge-password-123',
        display_name='Secret Judge Name',
        external_id=f'jdg_{slug}',
    )
    EventMembership.objects.create(event=event, user=judge, role=EventRole.JUDGE)
    participant = User.objects.create_user(
        email=f'part-{slug}@example.org',
        password='part-password-123',
        display_name='Participant User',
    )
    EventMembership.objects.create(event=event, user=participant, role=EventRole.PARTICIPANT)
    team = Team.objects.create(event=event, name='Rocket Team', invite_code=f'code-{slug}')
    project = Project.objects.create(
        event=event,
        team=team,
        track=track,
        title='Orbital App',
        summary='Summary text',
        status=ProjectStatus.SUBMITTED,
    )
    rubric = Rubric.objects.create(event=event, name='Default Rubric')
    c1 = RubricCriterion.objects.create(rubric=rubric, name='functionality', weight=1, max_score=5, order=0)
    c2 = RubricCriterion.objects.create(rubric=rubric, name='quality', weight=1, max_score=5, order=1)
    assignment = JudgeAssignment.objects.create(
        event=event, judge=judge, project=project, status=AssignmentStatus.PENDING,
    )
    _, org_tok = AuthToken.create_token(organizer, label='test-org')
    _, judge_tok = AuthToken.create_token(judge, label='test-judge')
    _, part_tok = AuthToken.create_token(participant, label='test-part')
    return {
        'event': event,
        'track': track,
        'organizer': organizer,
        'judge': judge,
        'participant': participant,
        'team': team,
        'project': project,
        'rubric': rubric,
        'c1': c1,
        'c2': c2,
        'assignment': assignment,
        'org_tok': org_tok,
        'judge_tok': judge_tok,
        'part_tok': part_tok,
    }


class BallotCompletenessAndAuditTests(TestCase):
    def setUp(self):
        self.fx = _make_event_fixture('ballot-feat')
        self.judge_actor = Actor(self.fx['judge'], self.fx['event'])
        self.assignment = self.fx['assignment']
        self.c1 = self.fx['c1']
        self.c2 = self.fx['c2']
        self.client = Client()

    def test_partial_draft_allowed_and_not_audited(self):
        before_audit = AuditLogEntry.objects.count()
        ballot = judging_services.save_ballot_draft(
            self.judge_actor,
            self.assignment.pk,
            {str(self.c1.pk): 4},
            comment='Draft note',
        )
        self.assertFalse(ballot.is_complete)
        self.assertEqual(ballot.scores.count(), 1)
        self.assertEqual(ballot.comment, 'Draft note')
        self.assertEqual(AuditLogEntry.objects.count(), before_audit)

    def test_submit_rejects_missing_criterion_and_leaves_ballot_unchanged(self):
        draft = judging_services.save_ballot_draft(
            self.judge_actor,
            self.assignment.pk,
            {str(self.c1.pk): 3},
            comment='Keep this draft comment',
        )
        before_audit = AuditLogEntry.objects.count()

        with self.assertRaises(ValueError) as ctx:
            judging_services.submit_ballot(
                self.judge_actor,
                self.assignment.pk,
                {str(self.c1.pk): 5},
                comment='Should not overwrite',
            )
        self.assertIn('quality', str(ctx.exception))

        draft.refresh_from_db()
        self.assignment.refresh_from_db()
        self.assertFalse(draft.is_complete)
        self.assertIsNone(draft.submitted_at)
        self.assertEqual(draft.comment, 'Keep this draft comment')
        self.assertEqual(self.assignment.status, AssignmentStatus.PENDING)
        self.assertEqual(draft.scores.get(criterion=self.c1).value, 3)
        self.assertEqual(draft.scores.count(), 1)
        self.assertEqual(AuditLogEntry.objects.count(), before_audit)

    def test_submit_view_shows_error_message_and_preserves_ballot(self):
        url = reverse('judge_ballot', kwargs={'assignment_id': self.assignment.pk})
        self.client.cookies['session'] = self.fx['judge_tok']
        resp = self.client.post(url, {f'score_{self.c1.pk}': '4', 'comment': 'Attempt'})
        self.assertEqual(resp.status_code, 400)
        html = resp.content.decode('utf-8')
        self.assertIn('quality', html)
        self.assertIn('Please score every rubric criterion before submitting.', html)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, AssignmentStatus.PENDING)
        self.assertFalse(Ballot.objects.filter(assignment=self.assignment).exists())

    def test_submit_api_rejects_incomplete_ballot(self):
        url = reverse('ballot_submit', kwargs={'assignment_id': self.assignment.pk})
        resp = self.client.post(
            url,
            data=json.dumps({'scores': {str(self.c1.pk): 5}, 'comment': 'API attempt'}),
            content_type='application/json',
            HTTP_AUTHORIZATION=f"Bearer {self.fx['judge_tok']}",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn('quality', resp.json()['detail'])
        self.assertFalse(Ballot.objects.filter(assignment=self.assignment).exists())

    def test_submit_counts_saved_draft_scores_and_records_audit(self):
        judging_services.save_ballot_draft(
            self.judge_actor,
            self.assignment.pk,
            {str(self.c1.pk): 4},
            comment='Half done',
        )
        ballot = judging_services.submit_ballot(
            self.judge_actor,
            self.assignment.pk,
            {str(self.c2.pk): 5},
            comment='Finished',
        )
        self.assertTrue(ballot.is_complete)
        self.assertEqual(ballot.scores.count(), 2)
        entry = AuditLogEntry.objects.filter(action='ballot.submit').order_by('-seq').first()
        self.assertIsNotNone(entry)
        self.assertEqual(entry.payload['scores'], {'functionality': '4.00', 'quality': '5.00'})
        self.assertEqual(entry.payload['scores_count'], 2)
        self.assertFalse(entry.payload['resubmission'])
        self.assertNotIn('previous_scores', entry.payload)

    def test_resubmission_audit_records_previous_and_new_scores(self):
        judging_services.submit_ballot(
            self.judge_actor,
            self.assignment.pk,
            {str(self.c1.pk): 3, str(self.c2.pk): 4},
            comment='First pass',
        )
        judging_services.submit_ballot(
            self.judge_actor,
            self.assignment.pk,
            {str(self.c1.pk): 5, str(self.c2.pk): 2},
            comment='Revised',
        )
        entry = AuditLogEntry.objects.filter(action='ballot.submit').order_by('-seq').first()
        self.assertTrue(entry.payload['resubmission'])
        self.assertEqual(entry.payload['previous_scores'], {'functionality': '3.00', 'quality': '4.00'})
        self.assertEqual(entry.payload['scores'], {'functionality': '5.00', 'quality': '2.00'})

    def test_submit_without_rubric_fails_cleanly(self):
        self.fx['rubric'].delete()
        with self.assertRaises(ValueError):
            judging_services.submit_ballot(self.judge_actor, self.assignment.pk, {}, comment='')


class PublishedStandingsTests(TestCase):
    def setUp(self):
        self.fx = _make_event_fixture('standings-feat')
        self.event = self.fx['event']
        self.org_actor = Actor(self.fx['organizer'], self.event)
        self.judge_actor = Actor(self.fx['judge'], self.event)
        self.client = Client()

        # Score one ballot with a recognizable private comment
        judging_services.submit_ballot(
            self.judge_actor,
            self.fx['assignment'].pk,
            {str(self.fx['c1'].pk): 4, str(self.fx['c2'].pk): 2},
            comment='CONFIDENTIAL_JUDGE_COMMENT_XYZ',
        )
        self.run1 = norm_services.run(self.org_actor)

    def test_unpublished_standings_shows_notice_and_no_scores(self):
        resp = self.client.get(reverse('public_standings', kwargs={'event_slug': self.event.slug}))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('not been published', html)
        self.assertNotIn('Orbital App', html)
        self.assertNotIn('Rocket Team', html)
        self.assertNotIn('CONFIDENTIAL_JUDGE_COMMENT_XYZ', html)
        self.assertNotIn('Secret Judge Name', html)

    def test_publish_standings_shows_only_public_fields_and_audits(self):
        resp = self.client.post(
            reverse('organizer_normalization_publish', kwargs={'run_id': self.run1.pk}),
            HTTP_AUTHORIZATION=f"Bearer {self.fx['org_tok']}",
        )
        self.assertEqual(resp.status_code, 302)
        self.run1.refresh_from_db()
        self.assertIsNotNone(self.run1.published_at)

        entry = AuditLogEntry.objects.filter(action='normalization.publish').order_by('-seq').first()
        self.assertIsNotNone(entry)
        self.assertEqual(entry.payload['run_id'], self.run1.pk)

        public_resp = self.client.get(reverse('public_standings', kwargs={'event_slug': self.event.slug}))
        self.assertEqual(public_resp.status_code, 200)
        html = public_resp.content.decode('utf-8')
        self.assertIn('Orbital App', html)
        self.assertIn('Rocket Team', html)
        self.assertIn('3.00', html)
        # Never leak judge names, external IDs, or comments
        self.assertNotIn('Secret Judge Name', html)
        self.assertNotIn(self.fx['judge'].external_id, html)
        self.assertNotIn(self.fx['judge'].email, html)
        self.assertNotIn('CONFIDENTIAL_JUDGE_COMMENT_XYZ', html)

    def test_rerun_does_not_change_published_standings_until_republished(self):
        norm_services.publish_run(self.org_actor, self.run1.pk)

        # Update ballot score and re-run normalization (do NOT publish run2 yet)
        judging_services.submit_ballot(
            self.judge_actor,
            self.fx['assignment'].pk,
            {str(self.fx['c1'].pk): 5, str(self.fx['c2'].pk): 5},
            comment='CONFIDENTIAL_UPDATED',
        )
        run2 = norm_services.run(self.org_actor)
        self.assertIsNone(run2.published_at)

        resp_before = self.client.get(reverse('public_standings', kwargs={'event_slug': self.event.slug}))
        self.assertIn('3.00', resp_before.content.decode('utf-8'))
        self.assertNotIn('5.00', resp_before.content.decode('utf-8'))

        # Publishing run2 atomically unpublishes run1 and updates the public page
        norm_services.publish_run(self.org_actor, run2.pk)
        self.run1.refresh_from_db()
        run2.refresh_from_db()
        self.assertIsNone(self.run1.published_at)
        self.assertIsNotNone(run2.published_at)

        resp_after = self.client.get(reverse('public_standings', kwargs={'event_slug': self.event.slug}))
        self.assertIn('5.00', resp_after.content.decode('utf-8'))

    def test_unpublish_hides_standings_and_audits(self):
        norm_services.publish_run(self.org_actor, self.run1.pk)
        resp = self.client.post(
            reverse('organizer_normalization_unpublish', kwargs={'run_id': self.run1.pk}),
            HTTP_AUTHORIZATION=f"Bearer {self.fx['org_tok']}",
        )
        self.assertEqual(resp.status_code, 302)
        self.run1.refresh_from_db()
        self.assertIsNone(self.run1.published_at)
        self.assertTrue(AuditLogEntry.objects.filter(action='normalization.unpublish').exists())

        pub_resp = self.client.get(reverse('public_standings', kwargs={'event_slug': self.event.slug}))
        self.assertIn('not been published', pub_resp.content.decode('utf-8'))
        self.assertNotIn('Orbital App', pub_resp.content.decode('utf-8'))

    def test_db_constraint_allows_only_one_published_run_per_event(self):
        run2 = norm_services.run(self.org_actor)
        now = timezone.now()
        NormalizationRun.objects.filter(pk=self.run1.pk).update(published_at=now)
        with self.assertRaises(IntegrityError), transaction.atomic():
            NormalizationRun.objects.filter(pk=run2.pk).update(published_at=now)

    def test_non_organizers_cannot_publish_or_unpublish(self):
        pub_url = reverse('organizer_normalization_publish', kwargs={'run_id': self.run1.pk})
        unpub_url = reverse('organizer_normalization_unpublish', kwargs={'run_id': self.run1.pk})

        self.assertEqual(self.client.post(pub_url).status_code, 401)
        self.assertEqual(self.client.post(unpub_url).status_code, 401)
        self.assertEqual(
            self.client.post(pub_url, HTTP_AUTHORIZATION=f"Bearer {self.fx['part_tok']}").status_code, 403
        )
        self.assertEqual(
            self.client.post(pub_url, HTTP_AUTHORIZATION=f"Bearer {self.fx['judge_tok']}").status_code, 403
        )

        # Cross-event organizer refused
        other_event = Event.objects.create(
            slug='other-standings-event',
            name='Other Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
        )
        other_org = User.objects.create_user(email='other-org@example.org', password='password123')
        EventMembership.objects.create(event=other_event, user=other_org, role=EventRole.ORGANIZER)
        with self.assertRaises(PermissionDenied):
            norm_services.publish_run(Actor(other_org, other_event), self.run1.pk)

    def test_unknown_event_standings_404(self):
        resp = self.client.get(reverse('public_standings', kwargs={'event_slug': 'does-not-exist'}))
        self.assertEqual(resp.status_code, 404)


class OfflinePasswordResetTests(TestCase):
    def setUp(self):
        self.fx = _make_event_fixture('reset-feat')
        self.event = self.fx['event']
        self.org_actor = Actor(self.fx['organizer'], self.event)
        self.client = Client()

    def test_create_reset_link_for_participant_and_judge_stores_hash_only(self):
        create_url = reverse('organizer_password_reset_create')
        for target_user in (self.fx['participant'], self.fx['judge']):
            resp = self.client.post(
                create_url,
                {'email': target_user.email},
                HTTP_AUTHORIZATION=f"Bearer {self.fx['org_tok']}",
            )
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode('utf-8')
            self.assertIn('/accounts/reset/', html)

            reset_obj = PasswordResetToken.objects.filter(user=target_user).latest('created_at')
            self.assertNotIn(reset_obj.token_hash, html)
            ttl = reset_obj.expires_at - reset_obj.created_at
            self.assertAlmostEqual(ttl.total_seconds(), 24 * 3600, delta=5)

            audit_entry = AuditLogEntry.objects.filter(action='password_reset.created', target_id=str(target_user.pk)).latest('seq')
            self.assertNotIn(reset_obj.token_hash, json.dumps(audit_entry.payload))

        # Raw token itself is never persisted in DB
        reset_obj, raw_token = accounts_services.create_password_reset_token(
            self.org_actor, self.event, self.fx['participant'].email,
        )
        self.assertNotEqual(reset_obj.token_hash, raw_token)
        self.assertEqual(reset_obj.token_hash, PasswordResetToken.hash_token(raw_token))

    def test_refuses_organizer_of_current_or_other_event_site_admin_and_outsider(self):
        # Current event organizer
        with self.assertRaises(ValueError):
            accounts_services.create_password_reset_token(self.org_actor, self.event, self.fx['organizer'].email)

        # User who is participant in current event BUT organizer in another event
        other_event = Event.objects.create(
            slug='other-reset-event',
            name='Other Reset Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
            is_current=False,
        )
        dual_user = User.objects.create_user(email='dual-org@example.org', password='password123')
        EventMembership.objects.create(event=self.event, user=dual_user, role=EventRole.PARTICIPANT)
        EventMembership.objects.create(event=other_event, user=dual_user, role=EventRole.ORGANIZER)
        with self.assertRaises(ValueError):
            accounts_services.create_password_reset_token(self.org_actor, self.event, dual_user.email)

        # Site admin without organizer membership
        site_admin = User.objects.create_user(email='admin@example.org', password='password123', is_site_admin=True)
        EventMembership.objects.create(event=self.event, user=site_admin, role=EventRole.JUDGE)
        with self.assertRaises(ValueError):
            accounts_services.create_password_reset_token(self.org_actor, self.event, site_admin.email)

        # Outsider (participant only in another event, not in current event)
        outsider = User.objects.create_user(email='outsider@example.org', password='password123')
        EventMembership.objects.create(event=other_event, user=outsider, role=EventRole.PARTICIPANT)
        with self.assertRaises(ValueError):
            accounts_services.create_password_reset_token(self.org_actor, self.event, outsider.email)

        # HTTP view shows error and returns 400 with no token created
        resp = self.client.post(
            reverse('organizer_password_reset_create'),
            {'email': dual_user.email},
            HTTP_AUTHORIZATION=f"Bearer {self.fx['org_tok']}",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn('organizers', resp.content.decode('utf-8').lower())
        self.assertEqual(PasswordResetToken.objects.count(), 0)

        # Non-organizers cannot call the endpoint
        self.assertEqual(
            self.client.post(reverse('organizer_password_reset_create'), {'email': self.fx['participant'].email}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                reverse('organizer_password_reset_create'),
                {'email': self.fx['participant'].email},
                HTTP_AUTHORIZATION=f"Bearer {self.fx['part_tok']}",
            ).status_code,
            403,
        )

    def test_consuming_reset_link_changes_password_revokes_sessions_and_is_one_time(self):
        user = self.fx['participant']
        self.assertTrue(AuthToken.objects.filter(user=user).exists())

        reset_obj, raw_token = accounts_services.create_password_reset_token(
            self.org_actor, self.event, user.email,
        )
        confirm_url = reverse('password_reset_confirm', kwargs={'token': raw_token})

        self.assertEqual(self.client.get(confirm_url).status_code, 200)

        # Mismatched passwords leave token unused
        mismatch = self.client.post(confirm_url, {'new_password': 'new-password-1', 'confirm_password': 'different-password'})
        self.assertEqual(mismatch.status_code, 400)
        reset_obj.refresh_from_db()
        self.assertIsNone(reset_obj.used_at)

        # Valid reset succeeds, revokes sessions, redirects to login
        ok = self.client.post(confirm_url, {'new_password': 'new-password-123', 'confirm_password': 'new-password-123'})
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(ok['Location'], '/login?reset=1')

        user.refresh_from_db()
        self.assertFalse(user.check_password('part-password-123'))
        self.assertTrue(user.check_password('new-password-123'))
        self.assertFalse(AuthToken.objects.filter(user=user).exists())
        self.assertTrue(AuditLogEntry.objects.filter(action='password_reset.used', target_id=str(user.pk)).exists())

        # Re-use refused
        reuse = self.client.post(confirm_url, {'new_password': 'another-password', 'confirm_password': 'another-password'})
        self.assertEqual(reuse.status_code, 400)

    def test_expired_invalid_and_promoted_organizer_tokens_refused(self):
        self.assertEqual(
            self.client.get(reverse('password_reset_confirm', kwargs={'token': 'bad-token'})).status_code,
            404,
        )
        reset_obj, raw_token = accounts_services.create_password_reset_token(
            self.org_actor, self.event, self.fx['judge'].email,
        )
        PasswordResetToken.objects.filter(pk=reset_obj.pk).update(
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.assertEqual(
            self.client.get(reverse('password_reset_confirm', kwargs={'token': raw_token})).status_code,
            400,
        )

        # Token refused if user becomes an organizer after issuance
        reset_obj2, raw_token2 = accounts_services.create_password_reset_token(
            self.org_actor, self.event, self.fx['participant'].email,
        )
        EventMembership.objects.create(event=self.event, user=self.fx['participant'], role=EventRole.ORGANIZER)
        with self.assertRaises(ValueError):
            accounts_services.use_password_reset_token(raw_token2, 'new-password-999')
        reset_obj2.refresh_from_db()
        self.assertIsNone(reset_obj2.used_at)

    def test_cli_reset_password_works_for_any_account_and_revokes_sessions(self):
        org = self.fx['organizer']
        out = io.StringIO()
        call_command(
            'reset_password',
            '--email', org.email,
            '--password', 'cli-new-password-123',
            stdout=out,
        )
        org.refresh_from_db()
        self.assertTrue(org.check_password('cli-new-password-123'))
        self.assertFalse(AuthToken.objects.filter(user=org).exists())
        self.assertTrue(AuditLogEntry.objects.filter(action='password_reset.cli', target_id=str(org.pk)).exists())

        with self.assertRaises(CommandError):
            call_command('reset_password', '--email', 'nonexistent@example.org', '--password', 'valid-pass-123', stdout=io.StringIO())
