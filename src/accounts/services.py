"""
Account domain service layer.

Provides user registration, credential validation, token session management,
and audit logging for account operations.
"""

import hashlib
import hmac
import ipaddress
import secrets
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.actors import require_event_role
from accounts.models import AuthAttempt, AuthToken, EventMembership, EventRole, PasswordResetToken, User
from events.models import Event
from events.services import current_event
from rubric.demo_mode import DEMO_ACCOUNTS, DEMO_EVENT_SLUG, is_demo_mode, refuse_in_demo
from services import audit


AUTH_RATE_LIMIT_ATTEMPTS = 10
AUTH_RATE_LIMIT_WINDOW = timedelta(minutes=5)
AUTH_RATE_LIMIT_MESSAGE = "Too many authentication attempts. Please try again in 5 minutes."


GENERIC_LOGIN_ERROR = "Invalid email or password."


def register(email, password, display_name="", event=None):
    """
    Register a new user account.

    Validates inputs, hashes password using Django's hasher, creates the user,
    associates event participant membership, creates a session token, and records
    an audit log entry.
    """
    refuse_in_demo("Registration")
    if not email or not isinstance(email, str) or not email.strip():
        raise ValueError("A valid email address is required.")
    email = email.strip().lower()

    if not password or not isinstance(password, str) or len(password) < 6:
        raise ValueError("Password must be at least 6 characters long.")

    if User.objects.filter(email__iexact=email).exists():
        raise ValueError("A user with this email already exists.")

    display_name = (display_name or "").strip() or email.split("@")[0]

    with transaction.atomic():
        user = User.objects.create_user(
            email=email,
            password=password,
            display_name=display_name,
        )

        target_event = event or current_event()
        if target_event is not None:
            EventMembership.objects.get_or_create(
                user=user,
                event=target_event,
                defaults={"role": EventRole.PARTICIPANT},
            )

        token_obj, raw_token = AuthToken.create_token(user=user, label="session")

        audit.record(
            user,
            "user.register",
            user,
            {
                "email": user.email,
                "display_name": user.display_name,
            },
        )

    return user, raw_token


def login(email, password):
    """
    Authenticate user credentials and create a session token.

    Failure must never reveal whether an email exists in the system.
    Successful logins are audit-logged.
    """
    if not email or not password:
        raise ValueError(GENERIC_LOGIN_ERROR)

    email = email.strip().lower()
    try:
        user = User.objects.get(email__iexact=email)
    except User.DoesNotExist:
        # Prevent timing-based user enumeration by running check_password against dummy
        User().set_password(password)
        raise ValueError(GENERIC_LOGIN_ERROR)

    if not user.has_usable_password() or not user.check_password(password):
        raise ValueError(GENERIC_LOGIN_ERROR)

    with transaction.atomic():
        token_obj, raw_token = AuthToken.create_token(user=user, label="session")

        audit.record(
            user,
            "user.login",
            user,
            {
                "email": user.email,
            },
        )

    return user, raw_token


def login_as_demo(role, event=None):
    """Create a normal session token for a pre-seeded demo persona.

    Raises LookupError unless RUBRIC_DEMO_MODE is enabled, the current event is
    rubric-demo, and the requested persona exists (and is not a site admin).
    """
    if not is_demo_mode():
        raise LookupError("Demo login is not available.")

    curr = event or current_event()
    if curr is None or curr.slug != DEMO_EVENT_SLUG:
        raise LookupError("Demo event is not active.")

    account_spec = DEMO_ACCOUNTS.get(role)
    if account_spec is None:
        raise LookupError("Unknown demo role.")

    email, redirect_url = account_spec
    user = User.objects.filter(email__iexact=email).first()
    if user is None or user.is_site_admin:
        raise LookupError("Demo account is unavailable.")

    with transaction.atomic():
        _, raw_token = AuthToken.create_token(user=user, label="session")
        audit.record(
            user,
            "user.demo_login",
            user,
            {
                "role": role,
                "email": user.email,
                "event_slug": curr.slug,
            },
        )

    return user, raw_token, redirect_url


def logout(raw_token):
    """
    Invalidate an active session token server-side.
    """
    if not raw_token:
        return False

    token_hash = AuthToken.hash_token(raw_token)
    deleted_count, _ = AuthToken.objects.filter(token_hash=token_hash).delete()
    return deleted_count > 0


def get_client_ip(request) -> str:
    """Extract client IP from request.

    In production mode:
      - If RUBRIC_CLIENT_IP_HEADER is set (e.g. CF-Connecting-IP on Render) and
        contains a valid IP address, return that IP.
      - Otherwise, use the last entry of X-Forwarded-For when present.
    Outside production mode (or if proxy headers are absent/invalid), use REMOTE_ADDR.
    """
    if getattr(settings, "RUBRIC_PRODUCTION", False):
        header_name = (getattr(settings, "RUBRIC_CLIENT_IP_HEADER", "") or "").strip()
        if header_name:
            meta_key = "HTTP_" + header_name.upper().replace("-", "_")
            raw_value = (request.META.get(meta_key, "") or "").strip()
            if raw_value:
                try:
                    return str(ipaddress.ip_address(raw_value))
                except ValueError:
                    pass
        xff = request.META.get("HTTP_X_FORWARDED_FOR", "") or ""
        if xff:
            last = xff.split(",")[-1].strip()
            if last:
                return last
    return request.META.get("REMOTE_ADDR", "") or ""


def hash_ip(ip: str) -> str:
    """Compute keyed HMAC-SHA256 hash of IP to prevent storing raw IPs."""
    key = getattr(settings, "SECRET_KEY", "rubric-default-secret-key").encode("utf-8")
    return hmac.new(key, (ip or "").encode("utf-8"), hashlib.sha256).hexdigest()


def check_auth_rate_limit(request, action: str = "auth") -> tuple[bool, str | None]:
    """
    Check if the client IP has exceeded the auth rate limit (10 attempts / 5 minutes).
    If within budget, records the attempt and returns (True, None).
    If exceeded, returns (False, AUTH_RATE_LIMIT_MESSAGE).
    """
    ip = get_client_ip(request)
    ip_h = hash_ip(ip)
    cutoff = timezone.now() - AUTH_RATE_LIMIT_WINDOW

    count = AuthAttempt.objects.filter(
        ip_hash=ip_h,
        action=action,
        created_at__gte=cutoff,
    ).count()

    if count >= AUTH_RATE_LIMIT_ATTEMPTS:
        return False, AUTH_RATE_LIMIT_MESSAGE

    AuthAttempt.objects.create(
        ip_hash=ip_h,
        action=action,
    )
    return True, None


PASSWORD_RESET_TTL = timedelta(hours=24)
MIN_PASSWORD_LENGTH = 6


def _is_organizer_anywhere(user) -> bool:
    return bool(user.is_site_admin) or EventMembership.objects.filter(
        user=user, role=EventRole.ORGANIZER,
    ).exists()


def create_password_reset_token(actor, event, email):
    """Create a one-time, 24-hour password reset token for a participant or judge of the current event.

    Refuses anyone who is an organizer of any event (or a site admin), and anyone
    without a PARTICIPANT or JUDGE membership in the current event.
    Stores only the SHA-256 hash of the raw token; never logs the raw token or hash.
    """
    require_event_role(actor, event, EventRole.ORGANIZER)
    refuse_in_demo("Password reset links")

    email = (email or "").strip().lower()
    if not email or "@" not in email:
        raise ValueError("A valid email address is required.")

    curr = current_event()
    if curr is None or event is None or event.pk != curr.pk:
        raise ValueError("Password reset links can only be generated for the current event.")

    target_user = User.objects.filter(email__iexact=email).first()
    if target_user is None:
        raise ValueError("No account found with that email address.")

    if _is_organizer_anywhere(target_user):
        raise ValueError(
            "Password reset links cannot be created for organizers. Use manage.py reset_password instead."
        )

    is_current_participant_or_judge = EventMembership.objects.filter(
        user=target_user,
        event=event,
        role__in=(EventRole.PARTICIPANT, EventRole.JUDGE),
    ).exists()
    if not is_current_participant_or_judge:
        raise ValueError(
            "Password reset links are only allowed for participants and judges of the current event."
        )

    raw_token = secrets.token_urlsafe(32)
    token_hash = PasswordResetToken.hash_token(raw_token)
    expires_at = timezone.now() + PASSWORD_RESET_TTL

    with transaction.atomic():
        reset_obj = PasswordResetToken.objects.create(
            user=target_user,
            event=event,
            token_hash=token_hash,
            created_by=actor.user,
            expires_at=expires_at,
        )
        audit.record(
            actor=actor,
            action="password_reset.created",
            target=target_user,
            payload={
                "email": target_user.email,
                "event_id": event.pk,
                "event_slug": event.slug,
                "reset_token_id": reset_obj.pk,
                "expires_at": expires_at.isoformat(),
            },
        )

    return reset_obj, raw_token


def get_password_reset_token(raw_token):
    """Retrieve a PasswordResetToken by raw token using constant-time hash comparison."""
    if not raw_token or not isinstance(raw_token, str):
        return None
    token_hash = PasswordResetToken.hash_token(raw_token)
    try:
        reset_obj = PasswordResetToken.objects.select_related("user", "event").get(
            token_hash=token_hash,
        )
    except PasswordResetToken.DoesNotExist:
        return None
    if not hmac.compare_digest(reset_obj.token_hash, token_hash):
        return None
    return reset_obj


def use_password_reset_token(raw_token, new_password):
    """Consume a one-time reset token, set the user's new password, and revoke all existing sessions."""
    refuse_in_demo("Password reset links")
    if not new_password or not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")
    if not raw_token or not isinstance(raw_token, str):
        raise ValueError("Invalid password reset link.")

    token_hash = PasswordResetToken.hash_token(raw_token)
    with transaction.atomic():
        try:
            reset_obj = (
                PasswordResetToken.objects.select_for_update(of=("self",))
                .select_related("user")
                .get(token_hash=token_hash)
            )
        except PasswordResetToken.DoesNotExist:
            raise ValueError("Invalid password reset link.")

        if not hmac.compare_digest(reset_obj.token_hash, token_hash):
            raise ValueError("Invalid password reset link.")
        if reset_obj.is_used():
            raise ValueError("This password reset link has already been used.")
        if reset_obj.is_expired():
            raise ValueError("This password reset link has expired.")

        user = reset_obj.user
        if _is_organizer_anywhere(user):
            raise ValueError(
                "Password reset links cannot be used for organizers. Use manage.py reset_password instead."
            )

        user.set_password(new_password)
        user.save(update_fields=["password"])

        now = timezone.now()
        reset_obj.used_at = now
        reset_obj.save(update_fields=["used_at"])

        revoked_count, _ = AuthToken.objects.filter(user=user).delete()

        audit.record(
            actor=user,
            action="password_reset.used",
            target=user,
            payload={
                "email": user.email,
                "reset_token_id": reset_obj.pk,
                "sessions_revoked": revoked_count,
            },
        )

    return user


def reset_user_password(email, new_password, actor_label="manage.py reset_password"):
    """Reset the password for any account (CLI command), revoking all existing sessions and open reset links."""
    email = (email or "").strip().lower()
    if not email:
        raise ValueError("A valid email address is required.")
    if not new_password or not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")

    user = User.objects.filter(email__iexact=email).first()
    if user is None:
        raise ValueError(f"No account found with email '{email}'.")

    with transaction.atomic():
        user.set_password(new_password)
        user.save(update_fields=["password"])

        revoked_count, _ = AuthToken.objects.filter(user=user).delete()
        PasswordResetToken.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())

        audit.record(
            actor=actor_label,
            action="password_reset.cli",
            target=user,
            payload={
                "email": user.email,
                "sessions_revoked": revoked_count,
            },
        )

    return user, revoked_count
