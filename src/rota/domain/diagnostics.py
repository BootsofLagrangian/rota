"""Account diagnostics from safe error kinds; raw endpoint errors never reach the board."""

import re
from datetime import datetime

MESSAGES = {
    "token_expired": "Access token expired; renewal is deferred or failed. Refresh, or sign in again with n.",
    "relogin_required": "Login expired or revoked. Press n to sign in again and update this saved account.",
    "dead_login": "Login rejected. Press n to sign in again and update this saved account.",
    "quarantined": "This login is quarantined after an authentication failure. Sign in again with n.",
    "no_credentials": "No saved credentials are available. Sign in again with n.",
    "no_login": "No saved login is available. Sign in again with n.",
    "keychain_unavailable": "The keychain could not be read. Unlock it and refresh.",
    "foreign_credential": "The live credential belongs to a different account. Sign in again before switching.",
}
ERRORS = {
    "http-401": "Authentication rejected (HTTP 401). Refresh, or sign in again with n.",
    "http-403": "Usage request denied (HTTP 403). This does not establish that the login expired. Check the account with its CLI or sign in again with n.",
    "http-429": "Usage requests are rate limited (HTTP 429). rota backs off: each failure waits longer "
    "(the server's Retry-After when it sends one), at most 75 min, so retrying never extends the block. "
    "Quota shows the last reading meanwhile.",
    "invalid_grant": "The refresh token was rejected. Sign in again with n.",
    "no_refresh_token": "No refresh token is available. Sign in again with n.",
    "timeout": "The usage request timed out. Refresh to retry.",
    "network": "The usage request failed to connect. Refresh to retry.",
    "consume-busy": "Another refresh is in progress for this account. Retry shortly.",
    "store-unmirrored": "The secure-storage directory is redirected; token renewal is deferred.",
    "stash-unreadable": "A saved successor token could not be read. Check storage access and refresh.",
}


def diagnostic(status, error=None, retry_at=None):
    if status in MESSAGES:
        return MESSAGES[status]
    if error in ERRORS:
        text = ERRORS[error]
        if error == "http-429" and retry_at:
            text += f" Next try {datetime.fromtimestamp(retry_at):%H:%M}."
        return text
    if isinstance(error, str) and re.fullmatch(r"http-\d{3}", error):
        return f"Usage request failed (HTTP {error[5:]}). Refresh to retry."
    if status not in {"ok", "api_key"}:
        return "Usage is unavailable. Refresh to retry or sign in again with n."
    return ""


def credential_time(value, *, milliseconds=False):
    from .models import number

    value = number(value)
    if value is None:
        return None
    value = value / 1000 if milliseconds else value
    return value if 946684800 <= value <= 4102444800 else None
