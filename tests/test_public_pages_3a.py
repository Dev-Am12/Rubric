"""Tests for Phase 3a public pages, theme switch, /how-scoring-works, and Scoring rubric rename."""

import re
from datetime import timedelta

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.actors import Actor
from accounts.models import AuthToken, EventMembership, EventRole, User
from events.models import Event, Prize, Track
from judging.models import (
    AssignmentStatus,
    JudgeAssignment,
    Rubric,
    RubricCriterion,
)
from services import judging as judging_services
from services import normalization as norm_services
from submissions.models import Project, ProjectStatus
from teams.models import Team


class PublicPagesPhase3aTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.event = Event.objects.create(
            slug='public-3a-event',
            name='Public 3a Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
            is_current=True,
        )
        self.track = Track.objects.create(event=self.event, name='Systems')
        Prize.objects.create(event=self.event, rank_label='First place', description='Grand prize')

        self.org = User.objects.create_user(email='org3a@example.org', password='password123', display_name='Org')
        EventMembership.objects.create(event=self.event, user=self.org, role=EventRole.ORGANIZER)
        _, self.org_tok = AuthToken.create_token(self.org, label='org3a')

        self.judge = User.objects.create_user(
            email='judge3a@example.org',
            password='password123',
            display_name='Hidden Judge Alpha',
            external_id='jdg_hidden_3a',
        )
        EventMembership.objects.create(event=self.event, user=self.judge, role=EventRole.JUDGE)

        rubric = Rubric.objects.create(event=self.event, name='Rubric')
        crit = RubricCriterion.objects.create(rubric=rubric, name='quality', weight=1, max_score=5)

        self.projects = []
        for idx in range(1, 7):
            team = Team.objects.create(event=self.event, name=f'Team {idx}', invite_code=f'p3a-{idx}')
            project = Project.objects.create(
                event=self.event,
                team=team,
                track=self.track,
                title=f'Project {idx}',
                summary=f'Summary {idx}',
                status=ProjectStatus.SUBMITTED,
                submitted_at=timezone.now(),
            )
            assignment = JudgeAssignment.objects.create(
                event=self.event, judge=self.judge, project=project, status=AssignmentStatus.PENDING,
            )
            score_val = 5 if idx <= 3 else (4 if idx <= 5 else 2)
            judging_services.submit_ballot(
                Actor(self.judge, self.event), assignment.pk, {str(crit.pk): score_val}, comment=f'SECRET_CMT_{idx}',
            )
            self.projects.append(project)

        self.org_actor = Actor(self.org, self.event)
        self.norm_run = norm_services.run(self.org_actor)

    def _assert_clean_markup(self, html):
        body = html.split('<main', 1)[1].split('</main>', 1)[0]
        self.assertNotIn('style="', body)
        self.assertNotRegex(body, r'#[0-9a-fA-F]{3,8}\b')
        for old_cls in ('project-grid', 'project-card', 'detail-section', 'detail-layout', 'form-card', 'filter-bar'):
            self.assertNotIn(f'class="{old_cls}', body)

    def test_landing_omits_chart_when_unpublished_and_shows_top_5_when_published(self):
        unpub = self.client.get('/')
        self.assertEqual(unpub.status_code, 200)
        html_u = unpub.content.decode('utf-8')
        self.assertIn('Judges differ.', html_u)
        self.assertIn("Results shouldn't.", html_u)
        self.assertIn('Browse projects', html_u)
        self.assertIn('Sign in', html_u)
        self.assertIn('Create account', html_u)
        self.assertIn('/how-scoring-works', html_u)
        self.assertNotIn('shift-svg', html_u)
        self._assert_clean_markup(html_u)

        norm_services.publish_run(self.org_actor, self.norm_run.pk)
        pub = self.client.get('/')
        self.assertEqual(pub.status_code, 200)
        html_p = pub.content.decode('utf-8')
        self.assertEqual(len(re.findall(r'class="shift-row"', html_p)), 5)
        self.assertNotIn('Hidden Judge Alpha', html_p)
        self.assertNotIn('SECRET_CMT_', html_p)
        self.assertNotIn('jdg_hidden_3a', html_p)
        self._assert_clean_markup(html_p)

    def test_standings_gallery_detail_and_how_scoring_works(self):
        how_unpub = self.client.get(reverse('how_scoring_works'))
        self.assertEqual(how_unpub.status_code, 200)
        hu_html = how_unpub.content.decode('utf-8')
        self.assertIn('term-app', hu_html)
        self.assertIn('term-rubric', hu_html)
        self.assertIn('term-key', hu_html)
        self.assertNotIn('View standings', hu_html)

        norm_services.publish_run(self.org_actor, self.norm_run.pk)

        standings_resp = self.client.get(reverse('public_standings', kwargs={'event_slug': self.event.slug}))
        self.assertEqual(standings_resp.status_code, 200)
        s_html = standings_resp.content.decode('utf-8')
        self.assertEqual(len(re.findall(r'class="shift-svg"', s_html)), 6)
        self.assertIn('standings-raw-mobile', s_html)
        self.assertIn('Team 1', s_html)
        self.assertIn('/how-scoring-works', s_html)
        self.assertNotIn('Hidden Judge Alpha', s_html)
        self.assertNotIn('SECRET_CMT_', s_html)
        self._assert_clean_markup(s_html)

        gallery_resp = self.client.get(reverse('gallery'))
        self.assertEqual(gallery_resp.status_code, 200)
        g_html = gallery_resp.content.decode('utf-8')
        self.assertIn('project-list', g_html)
        self.assertIn('project-row', g_html)
        self._assert_clean_markup(g_html)

        detail_resp = self.client.get(reverse('project_detail', kwargs={'id': self.projects[0].pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self._assert_clean_markup(detail_resp.content.decode('utf-8'))

        how_resp = self.client.get(reverse('how_scoring_works'))
        self.assertEqual(how_resp.status_code, 200)
        h_html = how_resp.content.decode('utf-8')
        self.assertIn('3.5758', h_html)
        self.assertIn('0.2246', h_html)
        self.assertIn('0.5115', h_html)
        self.assertIn('Limits to keep in mind', h_html)
        self.assertIn('View standings', h_html)
        self._assert_clean_markup(h_html)

    def test_theme_switch_cookie_and_server_side_data_theme(self):
        resp_dark = self.client.post(reverse('set_theme'), {'theme': 'dark', 'next': '/projects'})
        self.assertEqual(resp_dark.status_code, 302)
        self.assertEqual(resp_dark['Location'], '/projects')
        self.assertEqual(resp_dark.cookies['rubric_theme'].value, 'dark')

        page_dark = self.client.get('/projects')
        self.assertContains(page_dark, '<html lang="en" data-theme="dark">')

        resp_light = self.client.post(reverse('set_theme'), {'theme': 'light', 'next': 'https://evil.example/x'})
        self.assertEqual(resp_light['Location'], '/')
        page_light = self.client.get('/projects')
        self.assertContains(page_light, '<html lang="en" data-theme="light">')

        resp_sys = self.client.post(reverse('set_theme'), {'theme': 'system', 'next': '/projects'})
        self.assertEqual(resp_sys.cookies['rubric_theme'].value, '')
        page_sys = self.client.get('/projects')
        self.assertContains(page_sys, '<html lang="en">')

    def test_organizer_nav_uses_scoring_rubric_label(self):
        resp = self.client.get('/organizer', HTTP_AUTHORIZATION=f'Bearer {self.org_tok}')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('>Scoring rubric</a>', html)
        self.assertNotIn('>Rubric</a>', html.split('class="nav-links"', 1)[1].split('</ul>', 1)[0])
