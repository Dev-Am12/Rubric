"""
Account views: register, login, logout.
"""

from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from rubric.demo_mode import is_demo_mode
from services import accounts as accounts_service


def _get_cookie_secure():
    return getattr(settings, "RUBRIC_COOKIE_SECURE", False)


def _sanitize_next_url(request, next_url, default="/projects"):
    if not next_url:
        return default
    if url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return default


@require_http_methods(["GET", "POST"])
def register_view(request):
    """
    User registration view (/accounts/register).
    GET: renders registration form.
    POST: creates user, creates session token, sets session cookie.
    Enforces rate limit (10 attempts / 5 minutes per IP).
    """
    if request.method == "POST":
        allowed, err_msg = accounts_service.check_auth_rate_limit(request, action="register")
        if not allowed:
            if request.headers.get("Accept") == "application/json":
                return JsonResponse({"error": err_msg}, status=429)
            context = {
                "error": err_msg,
                "email": request.POST.get("email", ""),
                "display_name": request.POST.get("display_name", ""),
            }
            return render(request, "accounts/register.html", context, status=429)

        email = request.POST.get("email", "")
        password = request.POST.get("password", "")
        display_name = request.POST.get("display_name", "")

        try:
            user, raw_token = accounts_service.register(
                email=email,
                password=password,
                display_name=display_name,
            )
            raw_next = request.POST.get("next") or request.GET.get("next")
            next_url = _sanitize_next_url(request, raw_next, default="/projects")
            response = HttpResponseRedirect(next_url)
            response.set_cookie(
                "session",
                raw_token,
                httponly=True,
                samesite="Lax",
                secure=_get_cookie_secure(),
            )
            return response
        except ValueError as exc:
            context = {
                "error": str(exc),
                "email": email,
                "display_name": display_name,
            }
            return render(request, "accounts/register.html", context, status=400)

    return render(request, "accounts/register.html")


@require_http_methods(["GET", "POST"])
def login_view(request):
    """
    User login view (/login, /accounts/login).
    GET: renders login form.
    POST: validates credentials, sets session cookie.
    Failure must not reveal whether an email exists.
    Enforces rate limit (10 attempts / 5 minutes per IP).
    """
    if request.method == "POST":
        allowed, err_msg = accounts_service.check_auth_rate_limit(request, action="login")
        if not allowed:
            if request.headers.get("Accept") == "application/json":
                return JsonResponse({"error": err_msg}, status=429)
            context = {
                "error": err_msg,
                "email": request.POST.get("email", ""),
            }
            return render(request, "accounts/login.html", context, status=429)

        email = request.POST.get("email", "")
        password = request.POST.get("password", "")

        try:
            user, raw_token = accounts_service.login(email=email, password=password)
            raw_next = request.POST.get("next") or request.GET.get("next")
            if raw_next:
                next_url = _sanitize_next_url(request, raw_next, default="/projects")
            else:
                if user.is_site_admin or user.event_memberships.filter(role="ORGANIZER").exists():
                    next_url = "/organizer"
                else:
                    next_url = "/projects"

            response = HttpResponseRedirect(next_url)
            response.set_cookie(
                "session",
                raw_token,
                httponly=True,
                samesite="Lax",
                secure=_get_cookie_secure(),
            )
            return response
        except ValueError:
            context = {
                "error": accounts_service.GENERIC_LOGIN_ERROR,
                "email": email,
            }
            # Indistinguishable error response for unknown email and wrong password
            return render(request, "accounts/login.html", context, status=401)

    return render(request, "accounts/login.html")


@require_http_methods(["GET", "POST"])
def logout_view(request):
    """
    User logout view (/logout, /accounts/logout).
    Invalidates token server-side and clears session cookie.
    """
    raw_token = request.COOKIES.get("session")
    if raw_token:
        accounts_service.logout(raw_token)

    response = HttpResponseRedirect("/login")
    response.delete_cookie("session", samesite="Lax")
    return response


def demo_login_view(request, role):
    """Start a normal session for a demo persona (/demo/login/<role>).

    Returns 404 outside demo mode (or when rubric-demo is not active).
    Enforces POST, CSRF protection, and per-IP rate limiting.
    """
    if not is_demo_mode():
        raise Http404("Demo mode is disabled.")
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    allowed, err_msg = accounts_service.check_auth_rate_limit(request, action="demo_login")
    if not allowed:
        if request.headers.get("Accept") == "application/json":
            return JsonResponse({"error": err_msg}, status=429)
        return HttpResponse(err_msg, status=429, content_type="text/plain; charset=utf-8")

    try:
        _, raw_token, redirect_url = accounts_service.login_as_demo(role)
    except LookupError as exc:
        raise Http404(str(exc))

    response = HttpResponseRedirect(redirect_url)
    response.set_cookie(
        "session",
        raw_token,
        httponly=True,
        samesite="Lax",
        secure=_get_cookie_secure(),
    )
    return response


@require_http_methods(["GET", "POST"])
def password_reset_confirm_view(request, token):
    """Consume a one-time, 24-hour password reset link (/accounts/reset/<token>)."""
    reset_obj = accounts_service.get_password_reset_token(token)
    if reset_obj is None:
        return render(request, "accounts/password_reset.html", {
            "error_title": "Invalid Reset Link",
            "error_message": "This password reset link is invalid.",
        }, status=404)

    if reset_obj.is_used():
        return render(request, "accounts/password_reset.html", {
            "error_title": "Reset Link Already Used",
            "error_message": "This password reset link has already been used.",
        }, status=400)

    if reset_obj.is_expired():
        return render(request, "accounts/password_reset.html", {
            "error_title": "Reset Link Expired",
            "error_message": "This password reset link has expired (24-hour limit).",
        }, status=400)

    if request.method == "POST":
        new_password = request.POST.get("new_password", "")
        confirm_password = request.POST.get("confirm_password", "")
        if new_password != confirm_password:
            return render(request, "accounts/password_reset.html", {
                "token": token,
                "email": reset_obj.user.email,
                "form_error": "Passwords do not match.",
            }, status=400)
        try:
            accounts_service.use_password_reset_token(token, new_password)
        except ValueError as exc:
            return render(request, "accounts/password_reset.html", {
                "token": token,
                "email": reset_obj.user.email,
                "form_error": str(exc),
            }, status=400)

        response = HttpResponseRedirect("/login?reset=1")
        response.delete_cookie("session", samesite="Lax")
        return response

    return render(request, "accounts/password_reset.html", {
        "token": token,
        "email": reset_obj.user.email,
    })
