from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.actors import Actor
from accounts.models import EventMembership, EventRole, User
from events.models import Event, Track
from judging.models import (
    AssignmentStatus,
    Ballot,
    BallotScore,
    JudgeAssignment,
    Rubric,
    RubricCriterion,
)
from services import normalization as norm_services
from submissions.models import Project, ProjectStatus
from teams.models import Team


class NormalizationDynamicMaxScoreTests(TestCase):
    def _build_event_with_criteria(self, slug, criteria_specs, project_scores):
        """Create an event, criteria [(name, weight, max_score)], and scored projects.

        project_scores: list of (title, {judge_idx: {crit_name: val}})
        """
        event = Event.objects.create(
            name=f'Event {slug}',
            slug=slug,
            submissions_close_at=timezone.now() - timedelta(days=1),
            is_current=True,
        )
        Event.objects.exclude(pk=event.pk).update(is_current=False)
        track = Track.objects.create(event=event, name='General')
        org = User.objects.create_user(
            email=f'org-{slug}@example.org',
            password='safe-password-123',
            display_name='Org',
        )
        EventMembership.objects.create(event=event, user=org, role=EventRole.ORGANIZER)
        org_actor = Actor(user=org, event=event)

        rubric = Rubric.objects.create(event=event, name='Test Rubric')
        crit_map = {}
        for idx, (cname, weight, max_score) in enumerate(criteria_specs):
            crit_map[cname] = RubricCriterion.objects.create(
                rubric=rubric,
                name=cname,
                weight=Decimal(str(weight)),
                max_score=Decimal(str(max_score)),
                order=idx,
            )

        judges = {}
        for p_idx, (title, judge_scores) in enumerate(project_scores):
            team = Team.objects.create(event=event, name=f'Team {slug} {p_idx}', invite_code=f'inv-{slug}-{p_idx}')
            project = Project.objects.create(
                event=event,
                team=team,
                track=track,
                title=title,
                summary='Summary',
                status=ProjectStatus.SUBMITTED,
                submitted_at=timezone.now() - timedelta(days=2),
            )
            for j_idx, cvals in judge_scores.items():
                if j_idx not in judges:
                    ju = User.objects.create_user(
                        email=f'j{j_idx}-{slug}@example.org',
                        password='safe-password-123',
                        display_name=f'Judge {j_idx}',
                        external_id=f'jdg_{slug}_{j_idx:02d}',
                    )
                    EventMembership.objects.create(event=event, user=ju, role=EventRole.JUDGE)
                    judges[j_idx] = ju
                assignment = JudgeAssignment.objects.create(
                    event=event,
                    judge=judges[j_idx],
                    project=project,
                    status=AssignmentStatus.COMPLETED,
                )
                ballot = Ballot.objects.create(
                    assignment=assignment,
                    is_complete=True,
                    submitted_at=timezone.now() - timedelta(days=1),
                )
                for cname, val in cvals.items():
                    BallotScore.objects.create(
                        ballot=ballot,
                        criterion=crit_map[cname],
                        value=Decimal(str(val)),
                    )

        return event, org_actor

    def test_max_10_rubric_does_not_clip_at_5_and_scales_chart(self):
        event, org_actor = self._build_event_with_criteria(
            'max10',
            [('craft', 1, 10), ('impact', 1, 10)],
            [
                ('Top Ten', {1: {'craft': 10, 'impact': 10}, 2: {'craft': 9, 'impact': 10}}),
                ('Strong Nine', {1: {'craft': 9, 'impact': 9}, 2: {'craft': 8, 'impact': 9}}),
                ('Mid Six', {1: {'craft': 6, 'impact': 6}, 2: {'craft': 6, 'impact': 7}}),
                ('Low Two', {1: {'craft': 2, 'impact': 2}, 2: {'craft': 2, 'impact': 3}}),
            ],
        )
        run = norm_services.run(org_actor)
        self.assertEqual(run.parameters['score_max'], 10.0)

        scores = {
            s.project.title: (float(s.normalized_mean), s.rank)
            for s in run.scores.select_related('project')
        }
        # Top projects remain distinct above 5.0 (no artificial tie at 5.0).
        self.assertGreater(scores['Top Ten'][0], 5.0)
        self.assertGreater(scores['Strong Nine'][0], 5.0)
        self.assertGreater(scores['Top Ten'][0], scores['Strong Nine'][0])
        self.assertEqual(scores['Top Ten'][1], 1)
        self.assertEqual(scores['Strong Nine'][1], 2)
        self.assertLessEqual(scores['Top Ten'][0], 10.0)

        norm_services.publish_run(org_actor, run.pk)
        standings = norm_services.get_published_standings(event.slug)
        rows_by_title = {r['project_title']: r for r in standings['rows']}
        top_x = rows_by_title['Top Ten']['shift']['adj_x']
        nine_x = rows_by_title['Strong Nine']['shift']['adj_x']
        low_x = rows_by_title['Low Two']['shift']['adj_x']
        # Chart scale extends beyond 5 so Top Ten and Strong Nine do not collapse to the same point.
        self.assertGreater(float(rows_by_title['Top Ten']['shift']['scale_max']), 5.0)
        self.assertGreater(top_x, nine_x)
        self.assertGreater(nine_x, low_x)

        # Landing page top-5 chart uses the same dynamic scale.
        landing = self.client.get('/')
        self.assertEqual(landing.status_code, 200)
        self.assertContains(landing, 'Top Ten')

    def test_mixed_maxima_uses_weighted_max_upper_bound(self):
        # Weighted max = (1 * 5 + 3 * 10) / (1 + 3) = 8.75
        event, org_actor = self._build_event_with_criteria(
            'mixedmax',
            [('clarity', 1, 5), ('depth', 3, 10)],
            [
                ('Near Ceiling', {1: {'clarity': 5, 'depth': 10}, 2: {'clarity': 5, 'depth': 10}}),
                ('High Project', {1: {'clarity': 4, 'depth': 9}, 2: {'clarity': 4, 'depth': 9}}),
                ('Mid Project', {1: {'clarity': 3, 'depth': 6}, 2: {'clarity': 3, 'depth': 6}}),
                ('Low Project', {1: {'clarity': 1, 'depth': 2}, 2: {'clarity': 1, 'depth': 2}}),
            ],
        )
        run = norm_services.run(org_actor)
        self.assertAlmostEqual(run.parameters['score_max'], 8.75, places=6)

        scores = {
            s.project.title: (float(s.normalized_mean), s.rank)
            for s in run.scores.select_related('project')
        }
        self.assertGreater(scores['Near Ceiling'][0], 5.0)
        self.assertLessEqual(scores['Near Ceiling'][0], 8.75)
        self.assertGreater(scores['Near Ceiling'][0], scores['High Project'][0])
        self.assertEqual(scores['Near Ceiling'][1], 1)
        self.assertEqual(scores['High Project'][1], 2)

        # Score shift coordinates respect 8.75 upper bound.
        norm_services.publish_run(org_actor, run.pk)
        standings = norm_services.get_published_standings(event.slug)
        scale_max = float(standings['rows'][0]['shift']['scale_max'])
        self.assertLessEqual(scale_max, 8.75)
        self.assertGreater(scale_max, 5.0)

    def test_standard_1_to_5_rubric_keeps_5_0_upper_bound(self):
        event, org_actor = self._build_event_with_criteria(
            'five',
            [('functionality', 1, 5), ('quality', 1, 5), ('innovation', 1, 5)],
            [
                ('Great', {1: {'functionality': 5, 'quality': 5, 'innovation': 5}, 2: {'functionality': 5, 'quality': 5, 'innovation': 5}}),
                ('Average', {1: {'functionality': 3, 'quality': 3, 'innovation': 3}, 2: {'functionality': 3, 'quality': 3, 'innovation': 3}}),
                ('Weak', {1: {'functionality': 1, 'quality': 1, 'innovation': 1}, 2: {'functionality': 1, 'quality': 1, 'innovation': 1}}),
            ],
        )
        run = norm_services.run(org_actor)
        self.assertEqual(run.parameters['score_max'], 5.0)
        for s in run.scores.all():
            self.assertGreaterEqual(float(s.normalized_mean), 1.0)
            self.assertLessEqual(float(s.normalized_mean), 5.0)

    def test_how_scoring_works_avoids_hardcoded_1_to_5_clipping_claim(self):
        resp = self.client.get(reverse('how_scoring_works'))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'clipped to 1–5')
        self.assertContains(resp, 'highest possible weighted ballot value')

    def test_css_prevents_grid_table_overflow_on_390px(self):
        css = (Path(settings.BASE_DIR) / 'static' / 'css' / 'rubric.css').read_text(encoding='utf-8')
        self.assertIn('.evidence-grid > *', css)
        self.assertIn('.stat-grid > *', css)
        self.assertIn('min-width: 0;', css)
        self.assertIn('overflow-wrap: anywhere;', css)
