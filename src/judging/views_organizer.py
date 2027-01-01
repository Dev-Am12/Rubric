"""
Organizer views for Rubric:
- /organizer (dashboard): Live progress, track under-coverage, graph health, flags.
- /organizer/assignments: Trigger runs, run history, connectivity report.
- /organizer/normalization: Trigger runs, Normalization Proof table with rank changes.
"""

from collections import defaultdict

from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.actors import PermissionDenied, require
from accounts.models import EventMembership, EventRole
from events.models import Event, Track
from events.services import current_event
from judging.models import AssignmentRun, AssignmentStatus, JudgeAssignment, NormalizationRun, JudgeInvite
from services import accounts as accounts_services
from services import assignment as assignment_services
from services import judging as judging_services
from services import normalization as norm_services
from services import submissions as submission_services
from services import voting as voting_services
from submissions.models import Project, ProjectStatus


_AUDIT_KEY_LABELS = {
    'event_id': 'Event ID',
    'project_id': 'Project ID',
    'comment_id': 'Comment ID',
    'attempt_id': 'Attempt ID',
    'ballot_id': 'Ballot ID',
    'assignment_id': 'Assignment ID',
    'user_id': 'User ID',
    'run_id': 'Run ID',
    'voter_fingerprint_hash': 'Voter hash',
    'body_length': 'Comment length',
    'scores_count': 'Scores count',
    'previous_scores': 'Previous scores',
    'weight_changes': 'Weight changes',
    'is_duplicate_of': 'Duplicate of',
    'external_id': 'External ID',
    'voting_opens_at': 'Voting opens (UTC)',
    'voting_closes_at': 'Voting closes (UTC)',
    'submissions_open_at': 'Submissions open (UTC)',
    'submissions_close_at': 'Submissions close (UTC)',
}

_FLAG_LABELS = {
    'thin_batch': 'Fewer reviews than target',
    'constant_judge': 'Constant-score judge',
    'duplicate': 'Duplicate submission',
}


def _humanize_key(key):
    raw = str(key)
    if raw in _AUDIT_KEY_LABELS:
        return _AUDIT_KEY_LABELS[raw]
    words = raw.replace('_', ' ').strip().split()
    if not words:
        return raw
    return ' '.join(
        'ID' if w.lower() == 'id' else (w.capitalize() if idx == 0 else w.lower())
        for idx, w in enumerate(words)
    )


def _format_audit_scalar(value):
    if value is None:
        return 'None'
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    return str(value)


def _format_audit_details(payload):
    if not isinstance(payload, dict):
        return [{'label': 'Value', 'value': _format_audit_scalar(payload), 'pairs': []}] if payload else []
    rows = []
    for key, value in payload.items():
        label = _humanize_key(key)
        if isinstance(value, dict):
            pairs = [{'label': _humanize_key(k), 'value': _format_audit_scalar(v)} for k, v in value.items()]
            rows.append({'label': label, 'value': '' if pairs else 'None', 'pairs': pairs})
        elif isinstance(value, list):
            if not value:
                rows.append({'label': label, 'value': 'None', 'pairs': []})
            elif all(not isinstance(item, (dict, list)) for item in value):
                rows.append({'label': label, 'value': ', '.join(_format_audit_scalar(item) for item in value), 'pairs': []})
            else:
                formatted_items = []
                for item in value:
                    if isinstance(item, dict):
                        formatted_items.append(', '.join(f'{_humanize_key(k)}: {_format_audit_scalar(v)}' for k, v in item.items()))
                    else:
                        formatted_items.append(_format_audit_scalar(item))
                rows.append({'label': label, 'value': '; '.join(formatted_items), 'pairs': []})
        else:
            rows.append({'label': label, 'value': _format_audit_scalar(value), 'pairs': []})
    return rows


def _humanize_flag_type(flag_type):
    if flag_type in _FLAG_LABELS:
        return _FLAG_LABELS[flag_type]
    return str(flag_type).replace('_', ' ').strip().capitalize()


@require_http_methods(['GET', 'POST'])
def organizer_dashboard_view(request):
    """
    Organizer dashboard (/organizer):
    Live progress, track under-coverage, graph health, flags.
    """
    if not request.actor.is_organizer:
        raise PermissionDenied

    event = request.actor.event

    # Handle duplicate restore action via POST
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'restore_duplicate':
            project_id = request.POST.get('project_id')
            try:
                submission_services.restore_duplicate(request.actor, project_id)
                # Re-run normalization so flags and rankings update immediately
                norm_services.run(request.actor)
            except (Project.DoesNotExist, ValueError):
                pass
            return redirect('organizer_dashboard')

    # Get latest normalization run, or compute if not yet run
    norm_run = NormalizationRun.objects.filter(event=event).order_by('-computed_at', '-id').first()
    if norm_run is None:
        norm_run = norm_services.run(request.actor)

    params = norm_run.parameters
    target_k = params.get('target_k', 3)
    review_counts = params.get('project_review_counts', {})
    project_flags_map = params.get('project_flags', {})
    judge_flags = params.get('judge_flags', [])

    # 1. Live progress
    all_projects = list(
        Project.objects.filter(event=event, status=ProjectStatus.SUBMITTED)
        .select_related('track', 'team')
        .order_by('pk')
    )
    total_projects = len(all_projects)
    projects_meeting_target = [
        p for p in all_projects
        if review_counts.get(p.external_id or f'project:{p.pk}', 0) >= target_k
    ]
    target_met_count = len(projects_meeting_target)
    progress_pct = int(target_met_count / total_projects * 100) if total_projects else 0

    # 2. Under-coverage by track
    under_covered_tracks = []
    total_short_reviews = 0
    tracks = list(Track.objects.filter(event=event).order_by('name'))
    for track in tracks:
        track_projects = [p for p in all_projects if p.track_id == track.pk and p.is_duplicate_of_id is None]
        short_count = 0
        short_proj_keys = []
        for p in track_projects:
            pkey = p.external_id or f'project:{p.pk}'
            cnt = review_counts.get(pkey, 0)
            if cnt < target_k:
                short_count += (target_k - cnt)
                short_proj_keys.append(pkey)
        if short_count > 0:
            total_short_reviews += short_count
            under_covered_tracks.append({
                'track': track,
                'short_count': short_count,
                'projects': short_proj_keys,
            })

    # 3. Graph health
    latest_assignment = AssignmentRun.objects.filter(event=event).order_by('-run_at', '-id').first()
    if latest_assignment and latest_assignment.connectivity_report:
        report = latest_assignment.connectivity_report
    else:
        report = assignment_services.compute_graph_health(event)

    n_components = report.get('n_components', 1)
    component_sizes = report.get('component_sizes', [30])
    total_judges = sum(component_sizes)
    fiedler_val = report.get('fiedler_value_global')
    if fiedler_val is None:
        fiedler_val = 0.0

    # 4. Flags
    # Constant-score judge flags
    constant_judges = [f for f in judge_flags if f.get('type') == 'constant_judge']

    # Thin-review-count projects
    thin_projects = []
    compound_flagged_projects = []
    for p in all_projects:
        pkey = p.external_id or f'project:{p.pk}'
        pflags = project_flags_map.get(pkey, [])
        flag_types = {f.get('type') for f in pflags}
        if 'thin_batch' in flag_types:
            thin_projects.append(p)
            if 'constant_judge' in flag_types:
                compound_flagged_projects.append(pkey)

    # Duplicate submissions
    duplicates = []
    for p in all_projects:
        if p.is_duplicate_of_id is not None:
            canonical = p.is_duplicate_of
            canonical_key = canonical.external_id or f'project:{canonical.pk}'
            team_label = (p.team.external_id or p.team.name) if p.team else 'Unknown team'
            duplicates.append({
                'project': p,
                'project_key': p.external_id or f'project:{p.pk}',
                'canonical_key': canonical_key,
                'team_name': team_label,
            })

    # Judge progress including who hasn't started
    judge_memberships = list(
        EventMembership.objects.filter(event=event, role=EventRole.JUDGE)
        .select_related('user')
        .order_by('user__display_name', 'user__email')
    )
    judge_map = {}
    for m in judge_memberships:
        u = m.user
        judge_map[u.pk] = {
            'user': u,
            'name': u.display_name or u.email,
            'external_id': u.external_id or '',
            'assigned': 0,
            'completed': 0,
        }
    for assignment_row in JudgeAssignment.objects.filter(event=event).select_related('judge'):
        u = assignment_row.judge
        entry = judge_map.setdefault(u.pk, {
            'user': u,
            'name': u.display_name or u.email,
            'external_id': u.external_id or '',
            'assigned': 0,
            'completed': 0,
        })
        entry['assigned'] += 1
        if assignment_row.status == AssignmentStatus.COMPLETED:
            entry['completed'] += 1

    judge_progress_rows = []
    for entry in judge_map.values():
        assigned = entry['assigned']
        completed = entry['completed']
        if completed == 0:
            status_key = 'not_started'
            status_label = 'Not started'
            sort_order = 0
        elif assigned > 0 and completed >= assigned:
            status_key = 'done'
            status_label = 'Done'
            sort_order = 2
        else:
            status_key = 'in_progress'
            status_label = 'In progress'
            sort_order = 1
        pct = int(completed / assigned * 100) if assigned else 0
        judge_progress_rows.append({
            'name': entry['name'],
            'external_id': entry['external_id'],
            'assigned': assigned,
            'completed': completed,
            'percent': pct,
            'status_key': status_key,
            'status_label': status_label,
            '_sort': (sort_order, entry['name'].lower()),
        })
    judge_progress_rows.sort(key=lambda r: r['_sort'])
    unfinished_judges = [r for r in judge_progress_rows if r['status_key'] != 'done']
    finished_judges = [r for r in judge_progress_rows if r['status_key'] == 'done']
    judges_not_started = [r for r in unfinished_judges if r['status_key'] == 'not_started']
    judges_in_progress_count = sum(1 for r in unfinished_judges if r['status_key'] == 'in_progress')
    judges_done_count = len(finished_judges)

    if total_judges == 0:
        connectivity_summary = 'No judges are assigned yet.'
    elif n_components == 1:
        connectivity_summary = (
            f'All {total_judges} judges are connected in 1 group, so scores can be fairly '
            f'compared across the whole event.'
        )
    else:
        sizes_label = ', '.join(str(s) for s in component_sizes)
        connectivity_summary = (
            f'Judges are split into {n_components} separate groups ({sizes_label} judges). '
            f'Scores cannot be compared across separate groups until an assignment connects them.'
        )

    has_attention_items = bool(constant_judges or thin_projects or duplicates or n_components > 1)
    # Show each page action link once across the dashboard.
    assignments_link_in_attention = bool(n_components > 1 or thin_projects or under_covered_tracks)
    normalization_link_in_attention = bool(constant_judges)

    context = {
        'total_projects': total_projects,
        'target_met_count': target_met_count,
        'target_k': target_k,
        'progress_pct': progress_pct,
        'under_covered_tracks': under_covered_tracks,
        'total_short_reviews': total_short_reviews,
        'n_components': n_components,
        'component_sizes': component_sizes,
        'total_judges': total_judges,
        'fiedler_value': fiedler_val,
        'connectivity_summary': connectivity_summary,
        'constant_judges': constant_judges,
        'thin_projects': thin_projects,
        'thin_count': len(thin_projects),
        'compound_flagged_projects': compound_flagged_projects,
        'duplicates': duplicates,
        'has_attention_items': has_attention_items,
        'assignments_link_in_attention': assignments_link_in_attention,
        'normalization_link_in_attention': normalization_link_in_attention,
        'judge_progress_rows': judge_progress_rows,
        'unfinished_judges': unfinished_judges,
        'finished_judges': finished_judges,
        'judges_not_started': judges_not_started,
        'judges_not_started_count': len(judges_not_started),
        'judges_in_progress_count': judges_in_progress_count,
        'judges_done_count': judges_done_count,
        'latest_norm_run': norm_run,
        'latest_assignment_run': latest_assignment,
        'voting_summary': voting_services.integrity_summary(request.actor, event),
    }
    return render(request, 'organizer/dashboard.html', context)


@require_http_methods(['GET', 'POST'])
def organizer_assignments_view(request):
    """
    Organizer assignments view (/organizer/assignments).
    Trigger a run via services.assignment.run(), show AssignmentRun history and connectivity report.
    """
    if not request.actor.is_organizer:
        raise PermissionDenied

    event = request.actor.event

    if request.method == 'POST':
        target_k = request.POST.get('target_k', '3').strip() or '3'
        seed_val = request.POST.get('seed', '').strip()
        seed = int(seed_val) if seed_val else None
        try:
            assignment_services.run(request.actor, k=int(target_k), seed=seed)
        except (ValueError, TypeError):
            pass
        return redirect('organizer_assignments')

    # GET
    runs = list(AssignmentRun.objects.filter(event=event).order_by('-run_at', '-id'))
    latest_run = runs[0] if runs else None

    # Current connectivity report (latest run or live calculation)
    if latest_run and latest_run.connectivity_report:
        connectivity = latest_run.connectivity_report
    else:
        connectivity = assignment_services.compute_graph_health(event)

    context = {
        'runs': runs,
        'latest_run': latest_run,
        'connectivity': connectivity,
        'n_components': connectivity.get('n_components', 1),
        'component_sizes': connectivity.get('component_sizes', []),
        'fiedler_global': connectivity.get('fiedler_value_global', 0.0),
        'fiedler_per_component': connectivity.get('fiedler_value_per_component', []),
    }
    return render(request, 'organizer/assignments.html', context)


@require_http_methods(['GET', 'POST'])
def organizer_normalization_view(request):
    """
    Organizer normalization view (/organizer/normalization).
    Trigger a run via services.normalization.run(), show the raw/normalized/rank-change table (Normalization Proof artifact).
    """
    if not request.actor.is_organizer:
        raise PermissionDenied

    event = request.actor.event

    if request.method == 'POST':
        norm_services.run(request.actor)
        return redirect('organizer_normalization')

    # Support downloading the raw proof artifact CSV
    if request.GET.get('format') == 'csv':
        latest_run = NormalizationRun.objects.filter(event=event).order_by('-computed_at', '-id').first()
        if latest_run is None:
            latest_run = norm_services.run(request.actor)
        csv_bytes = norm_services.build_proof_artifact(latest_run)
        response = HttpResponse(csv_bytes, content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="normalization_proof_run_{latest_run.pk}.csv"'
        return response

    latest_run = NormalizationRun.objects.filter(event=event).order_by('-computed_at', '-id').first()
    if latest_run is None:
        latest_run = norm_services.run(request.actor)

    params = latest_run.parameters
    flags_map = params.get('project_flags', {})
    review_counts = params.get('project_review_counts', {})

    score_rows = list(
        latest_run.scores.select_related('project', 'project__track', 'project__team')
        .order_by('project_id')
    )

    # Compute raw ranks within ranking scopes
    raw_rank_groups = defaultdict(list)
    for row in score_rows:
        if row.rank is None or row.raw_mean is None or row.normalized_mean is None:
            continue
        scope = 0 if params.get('ranking_scope') == 'global' else row.judge_graph_component_id
        raw_rank_groups[scope].append(row)
    raw_ranks = {}
    for scope, rows in raw_rank_groups.items():
        ordered = sorted(
            rows,
            key=lambda row: (
                -float(row.raw_mean),
                (0, row.project.external_id) if row.project.external_id else (1, f'{row.project.pk:020d}')
            ),
        )
        raw_ranks.update({row.project_id: rank for rank, row in enumerate(ordered, start=1)})

    table_rows = []
    for row in score_rows:
        project_key = row.project.external_id or f'project:{row.project.pk}'
        raw_rank = raw_ranks.get(row.project_id)
        rank_change = (raw_rank - row.rank) if (raw_rank is not None and row.rank is not None) else None
        pflags = [
            {**f, 'display_label': _humanize_flag_type(f.get('type', ''))}
            for f in flags_map.get(project_key, [])
        ]
        table_rows.append({
            'project': row.project,
            'project_key': project_key,
            'raw_mean': row.raw_mean,
            'normalized_mean': row.normalized_mean,
            'raw_rank': raw_rank,
            'normalized_rank': row.rank,
            'rank_change': rank_change,
            'review_count': review_counts.get(project_key, 0),
            'flags': pflags,
            'is_duplicate': row.project.is_duplicate_of_id is not None,
        })

    # Sort: ranked items by normalized_rank ascending, then unranked
    table_rows.sort(
        key=lambda item: (0, item['normalized_rank']) if item['normalized_rank'] is not None else (1, item['project_key'])
    )

    calibration_evidence = norm_services.compute_judge_calibration_evidence(latest_run)
    synthetic_evidence = norm_services.synthetic_validation(seed=2026)
    synthetic_sweep = norm_services.synthetic_validation_sweep(seeds=range(100))
    all_runs = list(NormalizationRun.objects.filter(event=event).order_by('-computed_at', '-id'))
    published_run = next((r for r in all_runs if r.published_at is not None), None)

    method_labels = {
        'empirical_bayes_shrinkage_v1': 'Shrinkage (v1)',
    }
    method_display = method_labels.get(
        latest_run.method_name,
        str(latest_run.method_name).replace('_', ' ').strip().capitalize(),
    )

    context = {
        'event': event,
        'latest_run': latest_run,
        'method_display': method_display,
        'published_run': published_run,
        'all_runs': all_runs,
        'params': params,
        'table_rows': table_rows,
        'total_scores': len(table_rows),
        'ranked_scores': sum(1 for r in table_rows if r['normalized_rank'] is not None),
        'excluded_scores': sum(1 for r in table_rows if r['normalized_rank'] is None),
        'calibration_evidence': calibration_evidence,
        'synthetic_evidence': synthetic_evidence,
        'synthetic_sweep': synthetic_sweep,
    }
    return render(request, 'organizer/normalization.html', context)


@require_POST
def organizer_normalization_publish_view(request, run_id):
    """Publish a normalization run for its event (organizer-only)."""
    try:
        norm_services.publish_run(request.actor, run_id)
    except ValueError as exc:
        if 'does not exist' in str(exc):
            raise Http404(str(exc))
        return HttpResponse(str(exc), status=400, content_type='text/plain; charset=utf-8')
    return redirect('organizer_normalization')


@require_POST
def organizer_normalization_unpublish_view(request, run_id):
    """Unpublish a normalization run for its event (organizer-only)."""
    try:
        norm_services.unpublish_run(request.actor, run_id)
    except ValueError as exc:
        raise Http404(str(exc))
    return redirect('organizer_normalization')


@require_GET
def public_standings_view(request, event_slug):
    """Public standings page (/standings/<event_slug>)."""
    try:
        standings = norm_services.get_published_standings(event_slug)
    except Event.DoesNotExist:
        raise Http404("Event not found.")
    return render(request, 'judging/standings.html', standings)


@require_http_methods(['GET'])
def organizer_audit_log_page_view(request):
    """
    HTML viewer for organizer audit log (/organizer/audit-log).
    Displays the chain, head hash, Verify button, and Export download.
    """
    if not (request.actor.is_organizer or getattr(request.actor, 'is_site_admin', False)):
        raise PermissionDenied

    from audit.models import AuditChainHead
    from services import audit as audit_services

    page_raw = request.GET.get('page', 1)
    page_size_raw = request.GET.get('page_size', 25)
    try:
        page = max(1, int(page_raw))
    except (ValueError, TypeError):
        page = 1
    try:
        page_size = max(1, min(int(page_size_raw), 200))
    except (ValueError, TypeError):
        page_size = 25

    log_data = audit_services.list(request.actor, page=page, page_size=page_size)
    head = AuditChainHead.objects.filter(pk=1).first()

    verified = False
    is_valid = False
    first_bad_seq = None
    if request.GET.get('verify'):
        verified = True
        is_valid, first_bad_seq, _ = audit_services.verify(request.actor)

    formatted_entries = []
    for entry in log_data['results']:
        action = entry.action if hasattr(entry, 'action') else entry.get('action', '')
        target_type = entry.target_type if hasattr(entry, 'target_type') else entry.get('target_type', '')
        target_id = entry.target_id if hasattr(entry, 'target_id') else entry.get('target_id', '')
        payload = entry.payload if hasattr(entry, 'payload') else entry.get('payload', {})
        seq = entry.seq if hasattr(entry, 'seq') else entry.get('seq')
        created_at = entry.created_at if hasattr(entry, 'created_at') else entry.get('created_at')
        actor_label = entry.actor_label if hasattr(entry, 'actor_label') else entry.get('actor_label', '')
        actor_user = entry.actor_user if hasattr(entry, 'actor_user') else entry.get('actor_user')
        created_str = created_at.strftime('%Y-%m-%d %H:%M:%S') if hasattr(created_at, 'strftime') else str(created_at or '')[:19]
        formatted_entries.append({
            'seq': seq,
            'created_at': created_str,
            'actor_label': actor_label,
            'actor_user': actor_user,
            'action': action,
            'action_label': str(action).replace('.', ' · ').replace('_', ' ').capitalize(),
            'target_label': f"{str(target_type).split('.')[-1].replace('_', ' ').capitalize()} #{target_id}",
            'detail_rows': _format_audit_details(payload),
        })

    context = {
        'entries': formatted_entries,
        'page': log_data['page'],
        'pages': log_data['pages'],
        'total': log_data['total'],
        'has_prev': log_data['page'] > 1,
        'has_next': log_data['page'] < log_data['pages'],
        'prev_page': log_data['page'] - 1,
        'next_page': log_data['page'] + 1,
        'head_seq': head.seq if head else 0,
        'head_hash': head.head_hash if head else audit_services.GENESIS_HASH,
        'verified': verified,
        'is_valid': is_valid,
        'first_bad_seq': first_bad_seq,
    }
    return render(request, 'organizer/audit_log.html', context)


@require_http_methods(['GET', 'POST'])
def organizer_rubric_view(request):
    """
    Organizer view to inspect and configure rubric criteria and weights (/organizer/rubric).
    """
    if not (request.actor.is_organizer or getattr(request.actor, 'is_site_admin', False)):
        raise PermissionDenied

    from services import judging as judging_services

    rubric = judging_services.get_rubric(request.actor)
    error = None
    saved = bool(request.GET.get('saved'))

    if request.method == 'POST':
        import json
        if request.content_type == 'application/json':
            payload = json.loads(request.body or '{}')
            criteria = payload.get('criteria', [])
        else:
            names = request.POST.getlist('name')
            weights = request.POST.getlist('weight')
            max_scores = request.POST.getlist('max_score')
            orders = request.POST.getlist('order')
            criteria = []
            for i in range(len(names)):
                clean_name = names[i].strip()
                if clean_name:
                    criteria.append({
                        'name': clean_name,
                        'weight': weights[i] if i < len(weights) else '1.0',
                        'max_score': max_scores[i] if i < len(max_scores) else '5.0',
                        'order': orders[i] if i < len(orders) else i,
                    })

        try:
            judging_services.configure_rubric(request.actor, criteria)
            return redirect('/organizer/rubric?saved=1')
        except ValueError as exc:
            error = str(exc)

    criteria_list = []
    if rubric:
        for c in rubric.criteria.all():
            score_count = c.ballot_scores.count()
            criteria_list.append({
                'id': c.pk,
                'name': c.name,
                'weight': c.weight,
                'max_score': c.max_score,
                'order': c.order,
                'is_scored': score_count > 0,
                'score_count': score_count,
            })

    context = {
        'rubric': rubric,
        'criteria': criteria_list,
        'error': error,
        'saved': saved,
        'has_scored_criteria': any(c['is_scored'] for c in criteria_list),
    }
    status_code = 400 if error else 200
    return render(request, 'organizer/rubric.html', context, status=status_code)


def _judges_page_context(event, **extra):
    invites = list(
        JudgeInvite.objects.filter(event=event)
        .select_related('created_by')
        .prefetch_related('tracks')
        .order_by('-created_at')
    )
    accepted_judges = list(
        EventMembership.objects.filter(event=event, role=EventRole.JUDGE)
        .select_related('user')
        .prefetch_related('track_eligibilities__track')
        .order_by('user__email')
    )
    tracks = list(event.tracks.all().order_by('name'))
    context = {
        'event': event,
        'invites': invites,
        'accepted_judges': accepted_judges,
        'tracks': tracks,
    }
    context.update(extra)
    return context


@require_http_methods(['GET', 'POST'])
def organizer_judges_view(request):
    """
    Organizer judges management page (/organizer/judges).
    Lists invited and accepted judges for the active event.
    Provides a form to invite a judge by email + tracks.
    Shows the generated invite link ONCE upon creation.
    """
    if not (request.actor.is_organizer or getattr(request.actor, 'is_site_admin', False)):
        raise PermissionDenied

    event = getattr(request.actor, 'event', None) or current_event()
    if not event:
        raise Http404("No active event found.")

    new_invite_url = None
    new_invite_email = None
    error_message = None

    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        track_ids = request.POST.getlist('tracks')

        try:
            invite, raw_token = judging_services.create_judge_invite(
                actor=request.actor,
                event=event,
                email=email,
                track_ids=track_ids,
            )
            new_invite_url = request.build_absolute_uri(
                reverse('judge_invite_accept', args=[raw_token])
            )
            new_invite_email = email
        except ValueError as exc:
            error_message = str(exc)

    context = _judges_page_context(
        event,
        new_invite_url=new_invite_url,
        new_invite_email=new_invite_email,
        error_message=error_message,
    )
    return render(request, 'organizer/judges.html', context)


@require_POST
def organizer_password_reset_create_view(request):
    """Generate a one-time, 24-hour password reset link from /organizer/judges."""
    if not (request.actor.is_organizer or getattr(request.actor, 'is_site_admin', False)):
        raise PermissionDenied

    event = getattr(request.actor, 'event', None) or current_event()
    if not event:
        raise Http404("No active event found.")

    email = request.POST.get('email', '').strip()
    new_reset_url = None
    new_reset_email = None
    reset_error_message = None
    status_code = 200

    try:
        reset_obj, raw_token = accounts_services.create_password_reset_token(
            actor=request.actor,
            event=event,
            email=email,
        )
        new_reset_url = request.build_absolute_uri(
            reverse('password_reset_confirm', args=[raw_token])
        )
        new_reset_email = reset_obj.user.email
    except ValueError as exc:
        reset_error_message = str(exc)
        status_code = 400

    context = _judges_page_context(
        event,
        new_reset_url=new_reset_url,
        new_reset_email=new_reset_email,
        reset_error_message=reset_error_message,
    )
    return render(request, 'organizer/judges.html', context, status=status_code)


@require_http_methods(['GET', 'POST'])
def judge_invite_accept_view(request, token):
    """
    Accept flow for judge invitations (/invite/judge/<token>).
    1. If anonymous: redirects to /login?next=/invite/judge/<token> (or register).
    2. Verifies token validity, event matching, expiry, and already-used state.
    3. Requires logged-in user whose email matches the invitation email.
    4. Upon acceptance, creates EventMembership(JUDGE) and JudgeTrackEligibility rows,
       audit-logs the acceptance, and redirects to /judge/queue.
    """
    if request.actor.is_anonymous:
        login_url = reverse('login')
        next_path = reverse('judge_invite_accept', args=[token])
        return redirect(f"{login_url}?next={next_path}")

    invite = judging_services.get_judge_invite(token)
    if not invite:
        return render(request, 'judging/invite_error.html', {
            'error_title': 'Invalid Invitation Link',
            'error_message': 'The judge invitation token is invalid or has been corrupted.',
        }, status=404)

    curr_event = current_event()
    if curr_event and invite.event_id != curr_event.pk:
        return render(request, 'judging/invite_error.html', {
            'error_title': 'Cross-Event Invitation',
            'error_message': 'This judge invitation is for a different event than the currently active event.',
        }, status=400)

    if invite.is_expired():
        return render(request, 'judging/invite_error.html', {
            'error_title': 'Invitation Expired',
            'error_message': 'This judge invitation has expired (exceeded 14-day validity).',
        }, status=400)

    if invite.is_accepted():
        return render(request, 'judging/invite_error.html', {
            'error_title': 'Already Accepted',
            'error_message': f'This judge invitation was already accepted on {invite.accepted_at.strftime("%Y-%m-%d %H:%M UTC")}.',
        }, status=400)

    # Check email match
    user_email = request.actor.user.email.strip().lower()
    invite_email = invite.email.strip().lower()
    if user_email != invite_email:
        return render(request, 'judging/invite_error.html', {
            'error_title': 'Email Mismatch',
            'error_message': (
                f"This invitation was issued to '{invite.email}', but you are logged in as "
                f"'{request.actor.user.email}'. Please log out and log in or register with "
                f"'{invite.email}' to accept this invitation."
            ),
        }, status=403)

    # Accept the invite
    try:
        judging_services.accept_judge_invite(request.actor, token)
        return redirect(f"{reverse('judge_queue')}?accepted=1")
    except (ValueError, PermissionDenied) as exc:
        return render(request, 'judging/invite_error.html', {
            'error_title': 'Error Accepting Invitation',
            'error_message': str(exc),
        }, status=400)


