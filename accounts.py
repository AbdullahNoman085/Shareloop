"""Username-and-password accounts, recovery and revocable sessions."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import re
import sqlite3
import time
from functools import wraps

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database import get_db
from mailers import find_token, send_account_link
from security import rate_limit

accounts = Blueprint("accounts", __name__)
DUMMY_HASH = generate_password_hash("unused-password-for-timing-checks")


def clean_email(value):
    """Support ordinary ASCII email addresses without display names."""
    value = value.strip().lower()
    if len(value) > 254 or not re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_{|}~+-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+",
        value,
    ):
        return None
    local, _domain = value.rsplit("@", 1)
    if len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    return value


def password_error(password):
    """Return a helpful message when a proposed password fails the password rules."""
    if not 15 <= len(password) <= 128:
        return "Use a passphrase with 15 to 128 characters."
    if len(set(password)) < 5 or password.lower() in (
        "password123456789",
        "123456789012345",
        "qwertyuiop123456",
        "shareloop123456789",
    ):
        return "Choose a less predictable passphrase."
    return None


@accounts.before_app_request
def load_user():
    """A suspension or password reset invalidates every earlier session."""
    g.user = None
    # Old pending-code cookies never become authenticated sessions on upgrade.
    if session.get("pending_user_id") is not None:
        session.clear()
    user_id = session.get("user_id")
    if user_id is not None:
        user = (
            get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        )
        age = time.time() - session.get("authenticated_at", 0)
        if (
            user
            and not user["is_suspended"]
            and session.get("session_version") == user["session_version"]
            and 0 <= age <= 12 * 3600
        ):
            g.user = user
        else:
            session.clear()
    if g.user and request.method == "POST":
        rate_limit("account-write", 60, 60, str(g.user["id"]))


def login_required(view):
    """Wrap a route so signed-out visitors must log in before using it."""

    @wraps(view)
    def protected_view(*args, **kwargs):
        """Run the wrapped route only after the current request has a signed-in user."""
        if g.user is None:
            return redirect(url_for("accounts.login"), code=303)
        return view(*args, **kwargs)

    return protected_view


def sign_in(user):
    """Start a full session after registration or a correct password."""
    session.clear()
    session["user_id"] = user["id"]
    session["session_version"] = user["session_version"]
    session["authenticated_at"] = int(time.time())
    session.permanent = True
    return redirect(url_for("profiles.mine"), code=303)


def account_form(registering, username="", error=None, email=""):
    """Render the shared login or registration page with any validation message."""
    return render_template(
        "account.html",
        registering=registering,
        username=username,
        email=email,
        error=error,
    ), (400 if error else 200)


@accounts.route("/register", methods=["GET", "POST"])
def register():
    """Validate the registration form, save a password hash and start a session."""
    if request.method == "GET":
        return account_form(True)
    rate_limit("register", 5, 3600)
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    email = clean_email(request.form.get("email", ""))
    error = password_error(password)
    if not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username):
        error = "Use 3 to 30 letters, numbers or underscores for your username."
    if not email:
        error = "Enter a valid email address you can access."
    if error:
        return account_form(True, username, error, request.form.get("email", ""))
    db = get_db()
    try:
        with db:
            result = db.execute(
                "INSERT INTO users (username, password_hash, email) VALUES (?, ?, ?)",
                (username, generate_password_hash(password), email),
            )
    except sqlite3.IntegrityError:
        return account_form(
            True,
            username,
            "That username or email is unavailable. Try signing in or recovering your password.",
            email,
        )
    user = db.execute(
        "SELECT * FROM users WHERE id = ?", (result.lastrowid,)
    ).fetchone()
    return sign_in(user)


@accounts.route("/login", methods=["GET", "POST"])
def login():
    """Check the submitted password and start a session for an active account."""
    if request.method == "GET":
        return account_form(False)
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    rate_limit("login-ip", 30, 900)
    rate_limit("login-account", 5, 900, username.lower()[:30])
    user = None
    if 1 <= len(username) <= 30:
        user = (
            get_db()
            .execute("SELECT * FROM users WHERE username = ?", (username,))
            .fetchone()
        )
    valid = 1 <= len(password) <= 128 and check_password_hash(
        user["password_hash"] if user else DUMMY_HASH, password
    )
    if valid and user and not user["is_suspended"]:
        return sign_in(user)
    return account_form(
        False,
        username,
        "Username or password is incorrect, or the account is unavailable.",
    )


@accounts.post("/logout")
def logout():
    """Clear the current browser session and return to Browse."""
    session.clear()
    return redirect(url_for("browse"), code=303)


@accounts.route("/account/security", methods=["GET", "POST"])
@login_required
def security():
    """Require the current password before saving a replacement password."""
    error = None
    if request.method == "POST":
        rate_limit("security-change", 5, 900, str(g.user["id"]))
        password = request.form.get("password", "")
        if len(password) > 128 or not check_password_hash(
            g.user["password_hash"], password
        ):
            error = "Your current password is incorrect."
        elif request.form.get("action") != "password":
            abort(400, "Choose a supported account-security action.")
        else:
            new_password = request.form.get("new_password", "")
            error = password_error(new_password)
            if not error:
                db = get_db()
                with db:
                    db.execute(
                        "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
                        (generate_password_hash(new_password), g.user["id"]),
                    )
                    db.execute(
                        "DELETE FROM account_tokens WHERE user_id = ?", (g.user["id"],)
                    )
                session.clear()
                flash(
                    "Password changed. Sign in again. All earlier sessions have been signed out.",
                    "success",
                )
                return redirect(url_for("accounts.login"), code=303)
    return render_template("security.html", error=error), 400 if error else 200


@accounts.route("/account/verify", defaults={"token": None}, methods=["GET", "POST"])
@accounts.route("/account/verify/<path:token>", methods=["GET", "POST"])
def obsolete_verification(token):
    # Bookmarks and old codes are retired; they cannot sign anyone in.
    """Explain that this older account-verification address is retired."""
    abort(
        410,
        "Email verification has been removed. Sign in with your username and password.",
    )


@accounts.route("/account/forgot-password", methods=["GET", "POST"])
def forgot():
    """Request a single-use recovery link without revealing whether an account exists."""
    mail_enabled = current_app.config["MAIL_BACKEND"] in ("smtp", "file", "test")
    if request.method == "POST":
        if not mail_enabled:
            abort(
                503,
                "Password recovery email is not configured. Contact the site owner.",
            )
        rate_limit("reset-ip", 5, 900)
        email = clean_email(request.form.get("email", ""))
        rate_limit("reset-email", 3, 900, email or "invalid")
        user = (
            get_db()
            .execute(
                "SELECT * FROM users WHERE email = ? AND is_suspended = 0", (email,)
            )
            .fetchone()
        )
        if user:
            send_account_link(user, "reset")
        flash(
            "If an eligible account matches, a password reset email has been sent.",
            "success",
        )
        return redirect(url_for("accounts.forgot"), code=303)
    return render_template("forgot.html", mail_enabled=mail_enabled)


@accounts.route("/account/reset/<token>", methods=["GET", "POST"])
def reset(token):
    """Validate a recovery token before replacing the password and revoking sessions."""
    db = get_db()
    if find_token(token, "reset") is None:
        abort(
            400, "This reset link expired or has already been used. Request a new one."
        )
    error = None
    if request.method == "POST":
        rate_limit("reset-submit", 10, 900)
        password = request.form.get("password", "")
        error = password_error(password)
        if not error:
            password_hash = generate_password_hash(password)
            with db:
                db.execute("BEGIN IMMEDIATE")
                saved = find_token(token, "reset")
                if saved is None:
                    abort(
                        400, "This reset link has already been used or is unavailable."
                    )
                db.execute(
                    "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
                    (password_hash, saved["user_id"]),
                )
                db.execute(
                    "DELETE FROM account_tokens WHERE user_id = ?", (saved["user_id"],)
                )
            session.clear()
            flash("Password reset. Sign in using your new password.", "success")
            return redirect(url_for("accounts.login"), code=303)
    return render_template("reset.html", error=error), 400 if error else 200
