"""Template context processors for Rubric."""

from django.urls import reverse

from events.services import current_event
from judging.models import NormalizationRun
from rubric.demo_mode import is_demo_mode
from services.voting import _closed_for_public_results, voting_is_open
from teams.models import TeamMembership


def _is_current_path(current_path: str, target_url: str) -> bool:
    if target_url in ("/", "/organizer", "/projects"):
        return current_path == target_url
    return current_path == target_url or current_path.startswith(target_url + "/")


def navigation(request):
    """Build role-based navigation links and auth state for base.html.

    Matches DESIGN.md:
      - Visitor: Projects, Standings (when published), Sign in
      - Participant: Projects, My submissions, Team, Standings
      - Judge: My queue, Projects
      - Organizer: Dashboard, Judges, Assignments, Rubric, Normalization,
                   Events, Audit log, Projects
      - Vote appears only while voting is open; community results only after close.
      - Users with multiple roles see the combined, de-duplicated set.
    """
    actor = getattr(request, "actor", None)
    is_authenticated = bool(actor and not actor.is_anonymous)
    event = getattr(actor, "event", None) if actor else None
    if event is None:
        event = current_event()

    standings_published = False
    vote_open = False
    results_open = False
    standings_url = None
    vote_url = None
    results_url = None

    if event is not None:
        standings_published = NormalizationRun.objects.filter(
            event=event, published_at__isnull=False,
        ).exists()
        standings_url = reverse("public_standings", kwargs={"event_slug": event.slug})
        vote_open = voting_is_open(event)
        if vote_open:
            vote_url = reverse("voting_ballot", kwargs={"event_slug": event.slug})
        results_open = _closed_for_public_results(event)
        if results_open:
            results_url = reverse("voting_results", kwargs={"event_slug": event.slug})

    raw_links = []

    def add(label: str, url: str, link_id: str):
        if url:
            raw_links.append((label, url, link_id))

    if not is_authenticated:
        add("Projects", reverse("gallery"), "nav-gallery")
        if standings_published and standings_url:
            add("Standings", standings_url, "nav-standings")
    else:
        has_role = False
        if actor.is_organizer:
            has_role = True
            add("Dashboard", reverse("organizer_dashboard"), "nav-organizer-dashboard")
            add("Judges", reverse("organizer_judges"), "nav-organizer-judges")
            add("Assignments", reverse("organizer_assignments"), "nav-organizer-assignments")
            add("Scoring rubric", reverse("organizer_rubric"), "nav-organizer-rubric")
            add("Normalization", reverse("organizer_normalization"), "nav-organizer-normalization")
            add("Events", reverse("organizer_events"), "nav-organizer-events")
            add("Audit log", reverse("organizer_audit_log_page"), "nav-organizer-audit")
            add("Projects", reverse("gallery"), "nav-gallery")
        if actor.is_judge:
            has_role = True
            add("My queue", reverse("judge_queue"), "nav-judge-queue")
            add("Projects", reverse("gallery"), "nav-gallery")
        if actor.is_participant:
            has_role = True
            add("Projects", reverse("gallery"), "nav-gallery")
            add("My submissions", reverse("my_submissions"), "nav-my-submissions")
            team_url = reverse("team_create")
            if event is not None:
                membership = (
                    TeamMembership.objects.filter(user=actor.user, team__event=event)
                    .select_related("team")
                    .first()
                )
                if membership is not None:
                    team_url = reverse("team_detail", kwargs={"id": membership.team_id})
            add("Team", team_url, "nav-team")
            if standings_published and standings_url:
                add("Standings", standings_url, "nav-standings")
        if not has_role:
            add("Projects", reverse("gallery"), "nav-gallery")
            if standings_published and standings_url:
                add("Standings", standings_url, "nav-standings")

    if vote_open and vote_url:
        add("Vote", vote_url, "nav-vote")
    if results_open and results_url:
        add("Results", results_url, "nav-voting-results")

    # De-duplicate by URL, preserving order
    seen_urls = set()
    nav_items = []
    current_path = request.path or "/"
    for label, url, link_id in raw_links:
        if url in seen_urls:
            continue
        seen_urls.add(url)
        nav_items.append({
            "label": label,
            "url": url,
            "id": link_id,
            "is_current": _is_current_path(current_path, url),
        })

    account_name = None
    if is_authenticated:
        account_name = actor.user.display_name or actor.user.email

    theme = request.COOKIES.get("rubric_theme", "system")
    if theme not in ("system", "light", "dark"):
        theme = "system"

    return {
        "nav_items": nav_items,
        "nav_authenticated": is_authenticated,
        "nav_account_name": account_name,
        "nav_login_current": _is_current_path(current_path, reverse("login")),
        "theme_preference": theme,
        "html_theme_attr": theme if theme in ("light", "dark") else "",
        "demo_mode": is_demo_mode(),
    }
