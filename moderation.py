"""Owner-operated moderation with reauthentication and a retained action log."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import re
import sqlite3
import time
from functools import wraps
from pathlib import Path

import click
from flask import (
    Blueprint,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from accounts import clean_email, login_required, password_error
from database import get_db, get_item
from security import may_view_item, rate_limit
from trades import close_listing_requests

moderation = Blueprint("moderation", __name__)


def admin_required(view):
    """Require both an administrator account and recent password reauthentication."""

    @wraps(view)
    @login_required
    def protected(*args, **kwargs):
        """Apply the account and admin checks before calling an admin route."""
        if not g.user["is_admin"]:
            abort(403)
        if session.get("admin_until", 0) < time.time():
            return redirect(url_for("moderation.unlock"), code=303)
        return view(*args, **kwargs)

    return protected


def checked_reason():
    """Read and validate the explanation required for a moderation action."""
    reason = request.form.get("reason", "").strip()
    if not 10 <= len(reason) <= 1000:
        abort(400, "Give a reason of 10 to 1,000 characters.")
    return reason


@moderation.route("/admin/unlock", methods=["GET", "POST"])
@login_required
def unlock():
    """Recheck the admin password before opening a short admin-access session."""
    if not g.user["is_admin"]:
        abort(403)
    error = None
    if request.method == "POST":
        rate_limit("admin-unlock", 5, 900, str(g.user["id"]))
        password = request.form.get("password", "")
        if len(password) <= 128 and check_password_hash(
            g.user["password_hash"], password
        ):
            session["admin_until"] = int(time.time()) + 900
            return redirect(url_for("moderation.dashboard"), code=303)
        error = "Your password is incorrect."
    return render_template("admin_unlock.html", error=error), 400 if error else 200


@moderation.get("/admin")
@admin_required
def dashboard():
    """Fetch a page of posts, accounts, reports and moderation activity."""
    db = get_db()
    page = max(1, request.args.get("page", 1, type=int))
    offset = (page - 1) * 25
    items = db.execute(
        """
            SELECT i.*,
                   u.username
            FROM items AS i
            LEFT JOIN users AS u ON u.id = i.owner_id
            ORDER BY i.id DESC
            LIMIT 25
            OFFSET ?
        """,
        (offset,),
    ).fetchall()
    users = db.execute(
        """
                           SELECT id,
                                  username,
                                  email_verified,
                                  is_admin,
                                  is_suspended
                           FROM users
                           ORDER BY id DESC
                           LIMIT 25
                           OFFSET ?
                       """,
        (offset,),
    ).fetchall()
    reports = db.execute(
        """
            SELECT r.*,
                   i.name,
                   u.username
            FROM reports AS r
            JOIN items AS i ON i.id = r.item_id
            JOIN users AS u ON u.id = r.reporter_id
            WHERE r.state = 'open'
            ORDER BY r.id
            LIMIT 25
            OFFSET ?
        """,
        (offset,),
    ).fetchall()
    log = db.execute(
        """
            SELECT m.*,
                   u.username
            FROM moderation_log AS m
            JOIN users AS u ON u.id = m.admin_id
            ORDER BY m.id DESC
            LIMIT 25
            OFFSET ?
        """,
        (offset,),
    ).fetchall()
    return render_template(
        "admin.html", items=items, users=users, reports=reports, log=log, page=page
    )


@moderation.post("/admin/items/<int:item_id>")
@admin_required
def item_action(item_id):
    """Remove or restore a post and record who made the decision and why."""
    action = request.form.get("action")
    if action not in ("remove", "restore"):
        abort(400)
    reason = checked_reason()
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        item = get_item(item_id)
        if item is None:
            abort(404)
        removed = int(action == "remove")
        if item["is_removed"] == removed:
            abort(409, "This moderation action has already been applied.")
        db.execute(
            """
                UPDATE items
                SET is_removed = ?,
                    moderation_reason = ?,
                    revision = revision + 1
                WHERE id = ?
            """,
            (removed, reason, item_id),
        )
        close_listing_requests(db, item_id)
        db.execute(
            "INSERT INTO moderation_log (admin_id, action, item_id, reason) VALUES (?, ?, ?, ?)",
            (g.user["id"], action + "_post", item_id, reason),
        )
        if removed:
            db.execute(
                "UPDATE reports SET state = 'resolved' WHERE item_id = ? AND state = 'open'",
                (item_id,),
            )
    flash("Post moderation saved. Trading records have been retained.", "success")
    return redirect(url_for("moderation.dashboard"), code=303)


@moderation.post("/admin/users/<int:user_id>")
@admin_required
def user_action(user_id):
    """Suspend or restore an account while retaining its transaction records."""
    action = request.form.get("action")
    if action not in ("suspend", "restore"):
        abort(400)
    reason = checked_reason()
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None:
            abort(404)
        if user["is_admin"] or user_id == g.user["id"]:
            abort(403, "Admin accounts must be managed by the server operator.")
        suspended = int(action == "suspend")
        if user["is_suspended"] == suspended:
            abort(409)
        db.execute(
            "UPDATE users SET is_suspended = ?, session_version = session_version + 1 WHERE id = ?",
            (suspended, user_id),
        )
        db.execute("DELETE FROM account_tokens WHERE user_id = ?", (user_id,))
        if suspended:
            from loans import record_loan_event

            pending = db.execute(
                """
                                     SELECT t.id
                                     FROM transactions t
                                     LEFT JOIN loan_agreements a ON a.transaction_id = t.id
                                     WHERE t.state = 'pending'
                                         AND (t.owner_id = ?
                                              OR t.member_id = ?)
                                         AND COALESCE(a.owner_handover, 0) = 0
                                         AND COALESCE(a.member_handover, 0) = 0
                                 """,
                (user_id, user_id),
            ).fetchall()
            for row in pending:
                db.execute(
                    "UPDATE transactions SET state = 'cancelled' WHERE id = ?",
                    (row["id"],),
                )
                record_loan_event(db, row["id"], "Account suspended", reason)
            db.execute(
                """
                    UPDATE offers
                    SET status = 'closed'
                    WHERE status IN ('pending',
                                     'accepted',
                                     'countered')
                        AND (buyer_id = ?
                             OR item_id IN
                                 (SELECT id
                                  FROM items
                                  WHERE owner_id = ?))
                """,
                (user_id, user_id),
            )
        db.execute(
            "INSERT INTO moderation_log (admin_id, action, user_id, reason) VALUES (?, ?, ?, ?)",
            (g.user["id"], action + "_account", user_id, reason),
        )
    flash("Account moderation saved.", "success")
    return redirect(url_for("moderation.dashboard"), code=303)


@moderation.post("/admin/reports/<int:report_id>/dismiss")
@admin_required
def dismiss_report(report_id):
    """Close one open report and save the admin’s review reason."""
    reason = checked_reason()
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        report = db.execute(
            "SELECT * FROM reports WHERE id = ? AND state = 'open'", (report_id,)
        ).fetchone()
        if report is None:
            abort(404)
        db.execute("UPDATE reports SET state = 'dismissed' WHERE id = ?", (report_id,))
        db.execute(
            """
                       INSERT INTO moderation_log (admin_id, action, item_id, reason)
                       VALUES (?, 'dismiss_report', ?, ?)
                   """,
            (g.user["id"], report["item_id"], reason),
        )
    return redirect(url_for("moderation.dashboard"), code=303)


@moderation.route("/items/<int:item_id>/report", methods=["GET", "POST"])
@login_required
def report(item_id):
    """Allow a member to report a visible listing for admin review."""
    item = get_item(item_id)
    if item is None or not may_view_item(item) or item["owner_id"] == g.user["id"]:
        abort(404)
    reason = request.form.get("reason", "").strip()
    error = None
    if request.method == "POST":
        rate_limit("report", 10, 3600, str(g.user["id"]))
        if not 10 <= len(reason) <= 1000:
            error = "Explain the problem in 10 to 1,000 characters."
        else:
            db = get_db()
            try:
                with db:
                    db.execute(
                        "INSERT INTO reports (item_id, reporter_id, reason) VALUES (?, ?, ?)",
                        (item_id, g.user["id"], reason),
                    )
            except sqlite3.IntegrityError:
                error = "You already have an open report for this post."
            if not error:
                flash("Report sent to the admin for review.", "success")
                return redirect(url_for("profiles.mine"), code=303)
    return render_template("report.html", item=item, reason=reason, error=error), (
        400 if error else 200
    )


def init_cli(app):
    """Register trusted terminal commands for admin creation and database backups."""

    @app.cli.command("backup-db")
    @click.option(
        "--destination", type=click.Path(dir_okay=False, path_type=Path), required=True
    )
    def backup_database(destination):
        """Create a consistent SQLite backup, including committed WAL data."""
        if destination.exists():
            raise click.ClickException(
                "Choose a new backup filename. Existing files are not overwritten."
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(destination) as backup:
            get_db().backup(backup)
        destination.chmod(0o600)
        click.echo("Database backup saved. Keep it private.")

    @app.cli.command("create-admin")
    @click.option("--username", prompt=True)
    @click.option("--email", prompt=True)
    @click.password_option()
    def create_admin(username, email, password):
        """Run only from the trusted server terminal. No web role promotion exists."""
        email = clean_email(email)
        if (
            not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username)
            or not email
            or password_error(password)
        ):
            raise click.ClickException(
                "Use a valid username, email and a strong passphrase of at least 15 characters."
            )
        db = get_db()
        try:
            with db:
                db.execute(
                    """
                               INSERT INTO users (username, email, password_hash, email_verified, is_admin)
                               VALUES (?, ?, ?, 0, 1)
                           """,
                    (username, email, generate_password_hash(password)),
                )
        except sqlite3.IntegrityError:
            raise click.ClickException(
                "That username or email already exists. Choose a separate admin account."
            ) from None
        click.echo(
            "Admin created. Log in with your username and password, then open My profile and select Admin panel."
        )


@moderation.get("/admin/activity")
@admin_required
def activity():
    """Search all retained transactions, including older sales and loans."""
    query = request.args.get("q", "").strip()[:100]
    state = request.args.get("state", "")
    if state not in ("pending", "active", "completed", "cancelled", "declined"):
        state = ""
    day = request.args.get("day", "")[:10]
    page = max(1, request.args.get("page", 1, type=int))
    rows = (
        get_db()
        .execute(
            """
            SELECT t.*,
                   o.username AS owner_name,
                   m.username AS member_name,
                   a.dispute_open,
                   a.due_date
            FROM transactions t
            JOIN users o ON o.id = t.owner_id
            JOIN users m ON m.id = t.member_id
            LEFT JOIN loan_agreements a ON a.transaction_id = t.id
            WHERE (? = ''
                   OR instr(lower(t.item_name || ' ' || o.username || ' ' || m.username), lower(?)) > 0)
                AND (? = ''
                     OR t.state = ?)
                AND (? = ''
                     OR date(t.created_at) = ?)
            ORDER BY t.created_at DESC,
                     t.id DESC
            LIMIT 26
            OFFSET ?
        """,
            (query, query, state, state, day, day, (page - 1) * 25),
        )
        .fetchall()
    )
    return render_template(
        "admin_activity.html",
        records=rows[:25],
        has_next=len(rows) > 25,
        page=page,
        query=query,
        state=state,
        day=day,
    )


@moderation.get("/admin/activity/<int:transaction_id>")
@admin_required
def activity_detail(transaction_id):
    """Show one retained transaction and its dated loan events to an admin."""
    from loans import get_loan_agreement

    db = get_db()
    record = db.execute(
        """
                            SELECT t.*,
                                   o.username AS owner_name,
                                   m.username AS member_name
                            FROM transactions t
                            JOIN users o ON o.id = t.owner_id
                            JOIN users m ON m.id = t.member_id
                            WHERE t.id = ?
                        """,
        (transaction_id,),
    ).fetchone()
    if not record:
        abort(404)
    events = db.execute(
        """
                            SELECT e.*,
                                   u.username
                            FROM loan_events e
                            LEFT JOIN users u ON u.id = e.actor_id
                            WHERE transaction_id = ?
                            ORDER BY e.id
                        """,
        (transaction_id,),
    ).fetchall()
    return render_template(
        "admin_record.html",
        record=record,
        loan=get_loan_agreement(transaction_id),
        events=events,
    )


@moderation.post("/admin/activity/<int:transaction_id>/resolve")
@admin_required
def resolve_loan(transaction_id):
    """An admin records a review outcome without inventing a physical return."""
    from loans import get_loan_agreement, record_loan_event

    reason = checked_reason()
    resolution = request.form.get("resolution")
    if resolution not in ("resume", "cancel"):
        abort(400)
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        record = get_loan_agreement(transaction_id)
        if not record or not record["dispute_open"]:
            abort(409, "This issue has already been resolved.")
        if resolution == "cancel":
            if record["state"] != "pending":
                abort(409, "An active loan must complete the recorded return process.")
            db.execute(
                "UPDATE transactions SET state = 'cancelled' WHERE id = ?",
                (transaction_id,),
            )
        db.execute(
            "UPDATE loan_agreements SET dispute_open = 0 WHERE transaction_id = ?",
            (transaction_id,),
        )
        record_loan_event(
            db, transaction_id, "Admin review completed", resolution + " — " + reason
        )
        db.execute(
            """
                       INSERT INTO moderation_log (admin_id, action, item_id, reason)
                       VALUES (?, 'resolve_loan_issue', ?, ?)
                   """,
            (g.user["id"], record["item_id"], reason),
        )
    flash("Review recorded.", "success")
    return redirect(
        url_for("moderation.activity_detail", transaction_id=transaction_id), code=303
    )
