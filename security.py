"""Deployment settings, request limits and listing visibility checks."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import hashlib
import hmac
import logging
import os
import re
import time
from datetime import timedelta
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlsplit

from flask import abort, current_app, g, request
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import TooManyRequests

from database import get_db


def configure(app, overrides):
    """Production requires a secure URL and key. Recovery email is optional."""
    production = os.environ.get("SHARELOOP_ENV") == "production"
    data_dir = Path(os.environ.get("SHARELOOP_DATA_DIR", app.root_path))
    app.config.from_mapping(
        PRODUCTION=production,
        DATABASE=data_dir / "marketplace.db",
        PRIVATE_DIR=data_dir / "instance",
        SECRET_KEY=os.environ.get("SHARELOOP_SECRET_KEY"),
        PUBLIC_URL=(
            os.environ.get("SHARELOOP_PUBLIC_URL")
            or os.environ.get("RENDER_EXTERNAL_URL", "")
        ).rstrip("/"),
        MAIL_BACKEND=os.environ.get(
            "SHARELOOP_MAIL_BACKEND",
            (
                "smtp"
                if os.environ.get("SMTP_HOST")
                else ("disabled" if production else "file")
            ),
        ),
        SMTP_HOST=os.environ.get("SMTP_HOST", ""),
        SMTP_PORT=int(os.environ.get("SMTP_PORT", "587")),
        SMTP_USERNAME=os.environ.get("SMTP_USERNAME", ""),
        SMTP_PASSWORD=os.environ.get("SMTP_PASSWORD", ""),
        SMTP_FROM=os.environ.get("SMTP_FROM", ""),
        SMTP_TLS=os.environ.get("SMTP_TLS", "starttls"),
        TRUST_PROXY=os.environ.get("SHARELOOP_TRUST_PROXY") == "1",
        RATE_LIMITS_ENABLED=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=production,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        # Photos have no application file-size rule. File streams spool to disk.
        MAX_CONTENT_LENGTH=None,
        # The multipart decoder reads 64 KB chunks, including file data.
        # A lower setting rejects ordinary photos before validation can run.
        MAX_FORM_MEMORY_SIZE=512 * 1024,
        MAX_FORM_PARTS=40,
    )
    if overrides:
        app.config.update(overrides)
    app.config["DATABASE"] = Path(app.config["DATABASE"])
    if app.testing:
        app.config["PRIVATE_DIR"] = app.config["DATABASE"].parent / "instance"
        app.config.setdefault("TEST_MAIL", [])
        app.config["MAIL_BACKEND"] = "test"
        app.config["SECRET_KEY"] = app.config["SECRET_KEY"] or token_hex(32)
    private = Path(app.config["PRIVATE_DIR"])
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    app.config["DATABASE"].parent.mkdir(parents=True, exist_ok=True)

    public_url = app.config["PUBLIC_URL"]
    parsed = urlsplit(public_url)
    if app.config["PRODUCTION"]:
        app.config.update(
            SESSION_COOKIE_SECURE=True,
            SESSION_COOKIE_HTTPONLY=True,
            SESSION_COOKIE_SAMESITE="Lax",
        )
        if (
            not app.config["SECRET_KEY"]
            or len(app.config["SECRET_KEY"]) < 32
            or app.config["SECRET_KEY"].startswith(("REPLACE_", "CHANGE_", "YOUR_"))
        ):
            raise RuntimeError(
                "Set SHARELOOP_SECRET_KEY to a persistent random key of at least 32 characters."
            )
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError(
                "Set SHARELOOP_PUBLIC_URL to the site's HTTPS origin, without a path."
            )
        if app.config["MAIL_BACKEND"] not in ("smtp", "disabled"):
            raise RuntimeError(
                "Use smtp or disabled for production password recovery email."
            )
        if app.config["MAIL_BACKEND"] == "smtp" and (
            not app.config["SMTP_HOST"]
            or not app.config["SMTP_FROM"]
            or app.config["SMTP_TLS"] not in ("starttls", "ssl")
        ):
            raise RuntimeError(
                "Configure TLS SMTP delivery, or disable optional recovery email."
            )
    # Local keys are private runtime data. Never package them or regenerate on restart.
    if not app.config["SECRET_KEY"]:
        key_path = private / "secret.key"
        try:
            # Exclusive creation also works on Windows volumes without hard links.
            with key_path.open("x", encoding="ascii") as file:
                file.write(token_hex(32))
            key_path.chmod(0o600)
        except FileExistsError:
            pass
        for _ in range(25):
            key = key_path.read_text(encoding="ascii").strip()
            if len(key) == 64:
                break
            time.sleep(0.02)
        else:
            raise RuntimeError(
                "The local instance/secret.key is incomplete. Restore it from a backup before restarting."
            )
        app.config["SECRET_KEY"] = key
    app.config["TRUSTED_HOSTS"] = (
        [parsed.hostname] if parsed.hostname else ["localhost", "127.0.0.1", "[::1]"]
    )
    if app.config["TRUST_PROXY"]:
        # Enable only behind exactly one trusted ingress. Never trust forwarded Host.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0)


def rate_limit(scope, maximum, seconds, identity=None):
    """Count an attempt atomically, including attempts handled by another worker."""
    if not current_app.config["RATE_LIMITS_ENABLED"]:
        return
    now = int(time.time())
    bucket = now // seconds
    identity = identity if identity is not None else (request.remote_addr or "unknown")
    message = f"{scope}|{identity}|{bucket}".encode()
    key = hmac.new(current_app.secret_key.encode(), message, hashlib.sha256).hexdigest()
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM rate_limits WHERE expires_at < ?", (now - 3600,))
        db.execute(
            """
                INSERT INTO rate_limits (KEY, attempts, expires_at)
                VALUES (?, 1, ?) ON CONFLICT(KEY) DO
                UPDATE
                SET attempts = attempts + 1
            """,
            (key, (bucket + 1) * seconds),
        )
        row = db.execute(
            "SELECT attempts, expires_at FROM rate_limits WHERE key = ?", (key,)
        ).fetchone()
    if row["attempts"] > maximum:
        raise TooManyRequests(
            "Too many attempts. Please wait and try again.",
            retry_after=row["expires_at"] - now,
        )


def may_view_item(item):
    """A removed post is visible only to its owner, admin and recorded participants."""
    if not item["is_removed"] and not item["owner_suspended"]:
        return True
    if not g.user:
        return False
    if g.user["is_admin"] or g.user["id"] == item["owner_id"]:
        return True
    return (
        get_db()
        .execute(
            """
            SELECT 1
            FROM transactions t
            LEFT JOIN loan_agreements a ON a.transaction_id = t.id
            WHERE (t.item_id = ?
                   AND t.member_id = ?)
                OR (a.exchange_item_id = ?
                    AND t.owner_id = ?)
            LIMIT 1
        """,
            (item["id"], g.user["id"], item["id"], g.user["id"]),
        )
        .fetchone()
        is not None
    )


def can_trade(item):
    """Return whether an owned listing is eligible for new trading activity."""
    return bool(
        item["owner_account_id"]
        and not item["owner_suspended"]
        and not item["is_removed"]
    )


def install_headers(app):
    """Register HTTPS checks, response protections and sensitive-link log redaction."""

    class RedactAccountLinks(logging.Filter):
        def filter(self, record):
            """Remove account-token values from request log messages."""
            message = record.getMessage()
            record.msg = re.sub(
                r"/account/(verify|reset)/[A-Za-z0-9_-]+",
                r"/account/\1/[redacted]",
                message,
            )
            record.args = ()
            return True

    logging.getLogger("werkzeug").addFilter(RedactAccountLinks())
    app.logger.addFilter(RedactAccountLinks())

    @app.before_request
    def require_tls():
        """Reject insecure application requests when production mode is enabled."""
        if (
            app.config["PRODUCTION"]
            and not request.is_secure
            and request.path != "/health"
        ):
            abort(400, "This website requires HTTPS.")

    @app.after_request
    def security_headers(response):
        """Attach the privacy and browser-security headers to the response."""
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self'; script-src 'self'; style-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()"
        )
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        if app.config["PRODUCTION"]:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response
