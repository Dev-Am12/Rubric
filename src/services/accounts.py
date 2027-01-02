"""
services.accounts: domain service entrypoint for user accounts and authentication.
Re-exports from accounts.services.
"""

from accounts.services import (
    register,
    login,
    logout,
    login_as_demo,
    GENERIC_LOGIN_ERROR,
    check_auth_rate_limit,
    hash_ip,
    get_client_ip,
    create_password_reset_token,
    get_password_reset_token,
    use_password_reset_token,
    reset_user_password,
    PASSWORD_RESET_TTL,
    MIN_PASSWORD_LENGTH,
    AUTH_RATE_LIMIT_ATTEMPTS,
    AUTH_RATE_LIMIT_WINDOW,
    AUTH_RATE_LIMIT_MESSAGE,
)

__all__ = [
    "register",
    "login",
    "logout",
    "login_as_demo",
    "GENERIC_LOGIN_ERROR",
    "check_auth_rate_limit",
    "hash_ip",
    "get_client_ip",
    "create_password_reset_token",
    "get_password_reset_token",
    "use_password_reset_token",
    "reset_user_password",
    "PASSWORD_RESET_TTL",
    "MIN_PASSWORD_LENGTH",
    "AUTH_RATE_LIMIT_ATTEMPTS",
    "AUTH_RATE_LIMIT_WINDOW",
    "AUTH_RATE_LIMIT_MESSAGE",
]
