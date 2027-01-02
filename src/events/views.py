from django.conf import settings
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from events.services import current_event
from rubric.demo_mode import DEMO_EVENT_SLUG, is_demo_mode
from services import normalization as norm_services


def landing_page_view(request):
    """
    Public landing page (/).
    Displays headline, current event dates/tracks/prizes, top-5 published
    score-shift chart (when published), and links to projects and auth.
    """
    event = current_event()
    now = timezone.now()

    submissions_status = "Not scheduled"
    submissions_open = False
    voting_status = "Not scheduled"
    voting_open = False
    tracks = []
    prizes = []
    top_standings = []
    published_run = None

    if event is not None:
        tracks = list(event.tracks.all().order_by("name"))
        prizes = list(event.prizes.all().order_by("id"))

        # Submissions status
        if event.submissions_close_at and now > event.submissions_close_at:
            submissions_status = "Closed"
            submissions_open = False
        elif event.submissions_open_at and now < event.submissions_open_at:
            submissions_status = "Opens soon"
            submissions_open = False
        elif event.submissions_close_at:
            submissions_status = "Open"
            submissions_open = True

        # Voting status
        if event.voting_closes_at and now > event.voting_closes_at:
            voting_status = "Closed"
            voting_open = False
        elif event.voting_opens_at and now < event.voting_opens_at:
            voting_status = "Opens soon"
            voting_open = False
        elif event.voting_opens_at and (not event.voting_closes_at or now <= event.voting_closes_at):
            voting_status = "Open"
            voting_open = True

        standings = norm_services.get_published_standings(event.slug)
        published_run = standings["published_run"]
        if published_run is not None:
            top_rows = standings["rows"][:5]
            top_standings = norm_services._annotate_score_shifts(top_rows)

    context = {
        "event": event,
        "tracks": tracks,
        "prizes": prizes,
        "submissions_status": submissions_status,
        "submissions_open": submissions_open,
        "voting_status": voting_status,
        "voting_open": voting_open,
        "published_run": published_run,
        "top_standings": top_standings,
        "actor": request.actor,
        "demo_mode_active": bool(is_demo_mode() and event is not None and event.slug == DEMO_EVENT_SLUG),
    }
    return render(request, "landing.html", context)


@require_GET
def how_scoring_works_view(request):
    """Public explanation of cross-judge score normalization (/how-scoring-works)."""
    from judging.models import NormalizationRun

    event = current_event()
    standings_published = bool(
        event
        and NormalizationRun.objects.filter(event=event, published_at__isnull=False).exists()
    )
    return render(
        request,
        "how_scoring_works.html",
        {"event": event, "standings_published": standings_published},
    )


@require_POST
def set_theme_view(request):
    """Save the user's System / Light / Dark theme choice in a cookie and redirect back."""
    theme = request.POST.get("theme", "system").strip().lower()
    if theme not in ("system", "light", "dark"):
        theme = "system"

    target = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    if not url_has_allowed_host_and_scheme(
        url=target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        target = "/"

    response = HttpResponseRedirect(target)
    if theme == "system":
        response.delete_cookie("rubric_theme", path="/", samesite="Lax")
    else:
        response.set_cookie(
            "rubric_theme",
            theme,
            max_age=365 * 24 * 3600,
            path="/",
            samesite="Lax",
            httponly=True,
            secure=getattr(settings, "RUBRIC_COOKIE_SECURE", False),
        )
    return response
