"""Shared helpers for RUBRIC_DEMO_MODE checks and service-level refusals."""

from django.conf import settings

DEMO_EVENT_SLUG = "rubric-demo"

DEMO_ACCOUNTS = {
    "organizer": ("organizer-demo@example.com", "/organizer"),
    "judge": ("judge-demo@example.com", "/judge/queue"),
    "participant": ("participant-demo@example.com", "/my/submissions"),
}


def is_demo_mode() -> bool:
    """Return True when RUBRIC_DEMO_MODE is enabled."""
    return bool(getattr(settings, "RUBRIC_DEMO_MODE", False))


def refuse_in_demo(action: str) -> None:
    """Raise ValueError with a clear message when an action is disabled in demo mode."""
    if is_demo_mode():
        raise ValueError(f"{action} is disabled in demo mode.")
