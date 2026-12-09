"""Deliver optional, expiring password-reset links. Registration sends no email."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import hashlib
import smtplib
import ssl
import time
from email.message import EmailMessage
from pathlib import Path
from secrets import token_urlsafe

from flask import current_app, request, url_for
from database import get_db


def token_digest(token):
    """Hash a recovery token so the usable token is not saved in the database."""
    return hashlib.sha256(token.encode()).hexdigest()


def find_token(token, purpose):
    """Find an unused, unexpired recovery token for an active account."""
    if purpose != "reset" or not 20 <= len(token) <= 100:
        return None
    return (
        get_db()
        .execute(
            """
            SELECT t.*
            FROM account_tokens AS t
            JOIN users AS u ON u.id = t.user_id
            WHERE t.token_hash = ?
                AND t.purpose = ?
                AND t.used_at IS NULL
                AND t.expires_at > ?
                AND t.email = u.email
                AND t.session_version = u.session_version
                AND u.is_suspended = 0
        """,
            (token_digest(token), purpose, int(time.time())),
        )
        .fetchone()
    )


def deliver_email(email, purpose, title, text, **test_fields):
    """Test and local mailboxes are unavailable as production delivery fallbacks."""
    try:
        backend = current_app.config["MAIL_BACKEND"]
        if backend == "test":
            current_app.config["TEST_MAIL"].append(
                {"to": email, "purpose": purpose, **test_fields}
            )
        elif backend == "file" and not current_app.config["PRODUCTION"]:
            directory = Path(current_app.config["PRIVATE_DIR"]) / "dev-outbox"
            directory.mkdir(exist_ok=True, mode=0o700)
            path = directory / f"{time.time_ns()}-{purpose}.txt"
            path.write_text(
                f"To: {email}\nSubject: {title}\n\n{text}", encoding="utf-8"
            )
            path.chmod(0o600)
        elif backend == "smtp":
            message = EmailMessage()
            message["From"] = current_app.config["SMTP_FROM"]
            message["To"] = email
            message["Subject"] = title
            message.set_content(text)
            smtp_class = (
                smtplib.SMTP_SSL
                if current_app.config["SMTP_TLS"] == "ssl"
                else smtplib.SMTP
            )
            kwargs = {"timeout": 10}
            if smtp_class is smtplib.SMTP_SSL:
                kwargs["context"] = ssl.create_default_context()
            with smtp_class(
                current_app.config["SMTP_HOST"],
                current_app.config["SMTP_PORT"],
                **kwargs,
            ) as smtp:
                if current_app.config["SMTP_TLS"] == "starttls":
                    smtp.starttls(context=ssl.create_default_context())
                if current_app.config["SMTP_USERNAME"]:
                    smtp.login(
                        current_app.config["SMTP_USERNAME"],
                        current_app.config["SMTP_PASSWORD"],
                    )
                smtp.send_message(message)
        else:
            raise RuntimeError("Email delivery is not configured.")
    except (OSError, smtplib.SMTPException, RuntimeError):
        # Never log codes, reset URLs, addresses, credentials or message bodies.
        current_app.logger.error("Account email delivery failed")
        return False
    return True


def send_account_link(user, purpose):
    """Password recovery keeps its separate long, single-use reset token."""
    if purpose != "reset":
        raise ValueError("Only password-reset emails are supported.")
    db = get_db()
    token = token_urlsafe(32)
    digest = token_digest(token)
    origin = current_app.config["PUBLIC_URL"] or request.url_root.rstrip("/")
    link = origin + url_for("accounts.reset", token=token)
    text = (
        f"Reset your ShareLoop password\n\nOpen this link and complete the form within 15 minutes.\n{link}\n\n"
        "If you did not request this, ignore it. Never share the link.\n"
    )
    with db:
        db.execute(
            "DELETE FROM account_tokens WHERE user_id = ? AND purpose = 'reset'",
            (user["id"],),
        )
        db.execute(
            "DELETE FROM account_tokens WHERE expires_at < ?",
            (int(time.time()) - 86400,),
        )
        db.execute(
            """
                INSERT INTO account_tokens (token_hash, user_id, purpose, email, session_version, expires_at)
                VALUES (?, ?, 'reset', ?, ?, ?)
            """,
            (
                digest,
                user["id"],
                user["email"],
                user["session_version"],
                int(time.time()) + 900,
            ),
        )
    delivered = deliver_email(
        user["email"], "reset", "Reset your ShareLoop password", text, link=link
    )
    if not delivered:
        with db:
            db.execute("DELETE FROM account_tokens WHERE token_hash = ?", (digest,))
    return delivered
