"""
Seed the Rubric Demo Hackathon event (slug: rubric-demo) from demo/demo_data.json.

Creates no passwords and no fixed AuthTokens. Leaves fixtures.json untouched.
Dates are computed relative to now: submissions closed, voting open.
Runs normalization and publishes the standings through the services.
"""

from datetime import timedelta
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from accounts.actors import Actor
from accounts.models import EventMembership, EventRole, JudgeTrackEligibility, User
from events.models import Event, Prize, Track
from judging.models import (
    AssignmentStatus,
    Ballot,
    BallotScore,
    JudgeAssignment,
    Rubric,
    RubricCriterion,
)
from services import audit as audit_services
from services import normalization as norm_services
from submissions.models import Project, ProjectStatus
from submissions.services import detect_duplicates_for_event
from teams.models import Team, TeamMembership


DEMO_EVENT_SLUG = 'rubric-demo'


def find_demo_data_file():
    candidates = [
        Path.cwd() / 'demo' / 'demo_data.json',
        Path(settings.BASE_DIR).parent / 'demo' / 'demo_data.json',
        Path(settings.BASE_DIR) / 'demo' / 'demo_data.json',
        Path('/app/demo/demo_data.json'),
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(
        'Could not find demo/demo_data.json. Looked at: '
        + ', '.join(str(p) for p in candidates)
    )


def _get_or_create_passwordless_user(email, display_name, external_id=None):
    defaults = {
        'display_name': display_name,
        'is_site_admin': False,
    }
    if external_id:
        defaults['external_id'] = external_id
        user, created = User.objects.update_or_create(
            external_id=external_id,
            defaults={'email': email, 'display_name': display_name, 'is_site_admin': False},
        )
    else:
        user, created = User.objects.update_or_create(
            email=email,
            defaults=defaults,
        )
    if created or user.has_usable_password():
        user.set_unusable_password()
        user.save(update_fields=['password'])
    return user


class Command(BaseCommand):
    help = (
        'Seed the public demo dataset (Rubric Demo Hackathon, slug rubric-demo) '
        'from demo/demo_data.json with no passwords or fixed tokens.'
    )

    def handle(self, *args, **options):
        demo_path = find_demo_data_file()
        with open(demo_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        now = timezone.now()

        with transaction.atomic():
            org_spec = data['organizer']
            organizer_user = _get_or_create_passwordless_user(
                email=org_spec['email'],
                display_name=org_spec['display_name'],
            )

            evt_data = data['event']
            Event.objects.exclude(slug=evt_data['slug']).filter(is_current=True).update(is_current=False)
            event, _ = Event.objects.update_or_create(
                slug=evt_data['slug'],
                defaults={
                    'external_id': evt_data['external_id'],
                    'name': evt_data['name'],
                    'submissions_open_at': now + timedelta(days=evt_data['submissions_open_offset_days']),
                    'submissions_close_at': now + timedelta(days=evt_data['submissions_close_offset_days']),
                    'voting_opens_at': now + timedelta(days=evt_data['voting_opens_offset_days']),
                    'voting_closes_at': now + timedelta(days=evt_data['voting_closes_offset_days']),
                    'voting_access': evt_data.get('voting_access', 'OPEN'),
                    'votes_per_voter': evt_data.get('votes_per_voter'),
                    'created_by': organizer_user,
                    'is_current': True,
                },
            )
            EventMembership.objects.get_or_create(
                event=event,
                user=organizer_user,
                role=EventRole.ORGANIZER,
            )

            track_map = {}
            for t in data['tracks']:
                track, _ = Track.objects.update_or_create(
                    external_id=t['id'],
                    defaults={'event': event, 'name': t['name']},
                )
                track_map[t['id']] = track

            for p in data['prizes']:
                Prize.objects.update_or_create(
                    event=event,
                    rank_label=p['rank_label'],
                    defaults={'description': p.get('description', '')},
                )

            judge_map = {}
            for j in data['judges']:
                judge_user = _get_or_create_passwordless_user(
                    email=j['email'],
                    display_name=j['name'],
                    external_id=j['id'],
                )
                membership, _ = EventMembership.objects.get_or_create(
                    event=event,
                    user=judge_user,
                    role=EventRole.JUDGE,
                )
                for track_ext_id in j.get('tracks', []):
                    track = track_map.get(track_ext_id)
                    if track:
                        JudgeTrackEligibility.objects.get_or_create(
                            event_membership=membership,
                            track=track,
                        )
                judge_map[j['id']] = judge_user

            team_map = {}
            for t in data['teams']:
                team, _ = Team.objects.update_or_create(
                    external_id=t['id'],
                    defaults={
                        'event': event,
                        'name': t['name'],
                        'invite_code': f"invite-{t['id']}",
                    },
                )
                team_map[t['id']] = team
                for member_email in t.get('members', []):
                    display_name = member_email.split('@')[0].replace('.', ' ').replace('-', ' ').title()
                    member_user = _get_or_create_passwordless_user(
                        email=member_email,
                        display_name=display_name,
                    )
                    TeamMembership.objects.get_or_create(team=team, user=member_user)
                    EventMembership.objects.get_or_create(
                        event=event,
                        user=member_user,
                        role=EventRole.PARTICIPANT,
                    )

            project_map = {}
            for p in data['projects']:
                submitted_at = now + timedelta(hours=p.get('submitted_offset_hours', -24))
                proj, _ = Project.objects.update_or_create(
                    external_id=p['id'],
                    defaults={
                        'event': event,
                        'team': team_map[p['team']],
                        'track': track_map[p['track']],
                        'title': p['title'],
                        'summary': p['summary'],
                        'description': p['description'],
                        'repo_url': p.get('repo_url', ''),
                        'live_url': p.get('live_url', ''),
                        'demo_video_url': p.get('demo_video_url', ''),
                        'tech_tags': p.get('tech_tags', []),
                        'status': ProjectStatus.SUBMITTED,
                        'submitted_at': submitted_at,
                    },
                )
                project_map[p['id']] = proj

            detect_duplicates_for_event(event)

            rubric, _ = Rubric.objects.update_or_create(
                event=event,
                defaults={'name': 'Demo Rubric'},
            )
            criteria_map = {}
            for order, name in enumerate(('functionality', 'quality', 'innovation')):
                crit, _ = RubricCriterion.objects.update_or_create(
                    rubric=rubric,
                    name=name,
                    defaults={'weight': 1, 'max_score': 5, 'order': order},
                )
                criteria_map[name] = crit

            for row in data['scores']:
                judge = judge_map[row['judge']]
                project = project_map[row['project']]
                assignment, _ = JudgeAssignment.objects.update_or_create(
                    judge=judge,
                    project=project,
                    defaults={'event': event, 'status': AssignmentStatus.COMPLETED},
                )
                ballot, _ = Ballot.objects.update_or_create(
                    assignment=assignment,
                    defaults={
                        'comment': row.get('comment', ''),
                        'is_complete': True,
                        'submitted_at': now - timedelta(hours=6),
                    },
                )
                for crit_name, val in row['criteria'].items():
                    BallotScore.objects.update_or_create(
                        ballot=ballot,
                        criterion=criteria_map[crit_name],
                        defaults={'value': val},
                    )

            for pending in data.get('pending_assignments', []):
                JudgeAssignment.objects.update_or_create(
                    judge=judge_map[pending['judge']],
                    project=project_map[pending['project']],
                    defaults={'event': event, 'status': AssignmentStatus.PENDING},
                )

            audit_services.record(
                actor='seed_demo',
                action='demo.seed',
                target=event,
                payload={
                    'event_slug': event.slug,
                    'tracks_count': len(track_map),
                    'prizes_count': len(data['prizes']),
                    'judges_count': len(judge_map),
                    'projects_count': len(project_map),
                    'scores_count': len(data['scores']),
                    'pending_assignments_count': len(data.get('pending_assignments', [])),
                },
            )

        org_actor = Actor(user=organizer_user, event=event)
        norm_run = norm_services.run(org_actor)
        norm_services.publish_run(org_actor, norm_run.pk)

        self.stdout.write(
            f"Seeded '{event.name}' ({event.slug}): "
            f"{len(track_map)} tracks, {len(data['prizes'])} prizes, "
            f"{len(judge_map)} judges, {len(project_map)} projects, "
            f"{len(data['scores'])} completed ballots, "
            f"{len(data.get('pending_assignments', []))} pending ballots. "
            f"Published normalization run #{norm_run.pk}."
        )
