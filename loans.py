"""Negotiate loan terms, confirm a handover and retain the agreement timeline."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import json
from datetime import date

from flask import (
    Blueprint,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from accounts import login_required
from database import get_db, get_item
from security import can_trade, rate_limit
from trades import create_transaction, confirm_transaction, finish_loan

loans = Blueprint("loans", __name__)


def record_loan_event(db, transaction_id, action, detail):
    """Store events with server time and an actor derived from the session."""
    db.execute(
        "INSERT INTO loan_events (transaction_id, actor_id, action, detail) VALUES (?, ?, ?, ?)",
        (transaction_id, g.user["id"], action, detail),
    )


def get_loan_agreement(transaction_id):
    """Read the transaction and the agreed loan details as one database row."""
    return (
        get_db()
        .execute(
            """
                SELECT t.*,
                       a.*
                FROM transactions t
                JOIN loan_agreements a ON a.transaction_id = t.id
                WHERE t.id = ?
            """,
            (transaction_id,),
        )
        .fetchone()
    )


def is_item_reserved(item_id, excluding=None):
    """An accepted proposal reserves both goods until cancellation or return."""
    return (
        get_db()
        .execute(
            """
                SELECT t.id
                FROM transactions t
                JOIN loan_agreements a ON a.transaction_id = t.id
                WHERE (t.item_id = ?
                       OR a.exchange_item_id = ?)
                    AND t.state IN ('pending',
                                    'active')
                    AND a.accepted_at IS NOT NULL
                    AND t.id <> ?
                LIMIT 1
            """,
            (item_id, item_id, excluding or -1),
        )
        .fetchone()
        is not None
    )


def require_available_loan_item(item_id, owner_id, revision=None, excluding=None):
    """Reject a loan item with different ownership, revisions or availability."""
    item = get_item(item_id)
    if (
        not item
        or item["owner_id"] != owner_id
        or item["listing_type"] != "loan"
        or item["status"] != "available"
        or item["is_archived"]
        or not can_trade(item)
        or is_item_reserved(item_id, excluding)
        or (revision is not None and item["revision"] != revision)
    ):
        abort(
            409,
            "An item is unavailable or has changed. Reopen the listing and agree new terms.",
        )
    return item


def validate_agreement_items(record):
    """Check both participants and both goods immediately before changing a loan."""
    require_available_loan_item(
        record["item_id"], record["owner_id"], record["item_revision"], record["id"]
    )
    member = (
        get_db()
        .execute("SELECT is_suspended FROM users WHERE id = ?", (record["member_id"],))
        .fetchone()
    )
    if not member or member["is_suspended"]:
        abort(409, "The borrowing account is unavailable.")
    if record["exchange_item_id"]:
        require_available_loan_item(
            record["exchange_item_id"],
            record["member_id"],
            record["exchange_revision"],
            record["id"],
        )


def read_proposal_values(conversation, transaction_id=None):
    """Dates and ownership are checked again on the server under a write lock."""
    try:
        start = date.fromisoformat(request.form.get("start_date", ""))
        due = date.fromisoformat(request.form.get("due_date", ""))
    except ValueError:
        abort(400, "Choose valid collection and return dates.")
    if start < date.today() or due < start:
        abort(
            400,
            "Choose a collection date from today and a return date on or after collection.",
        )
    conditions = request.form.get("conditions", "").strip()
    collection = request.form.get("collection_details", "").strip()
    if not 10 <= len(conditions) <= 1000 or not 5 <= len(collection) <= 300:
        abort(
            400,
            "Use 10–1,000 characters for conditions and 5–300 for collection details.",
        )
    exchange_id = request.form.get("exchange_item_id", "").strip()
    exchange = None
    if exchange_id:
        if not exchange_id.isdecimal() or len(exchange_id) > 18:
            abort(400, "Choose an item owned by the borrower.")
        exchange = require_available_loan_item(
            int(exchange_id), conversation["member_id"], excluding=transaction_id
        )
        if exchange["id"] == conversation["item_id"]:
            abort(400)
    return start.isoformat(), due.isoformat(), conditions, collection, exchange


def get_participant_conversation(thread_id):
    """Return the thread only when the signed-in user is one of its participants."""
    row = (
        get_db()
        .execute(
            """
                SELECT m.*,
                       i.owner_id
                FROM message_threads m
                JOIN items i ON i.id = m.item_id
                WHERE m.id = ?
            """,
            (thread_id,),
        )
        .fetchone()
    )
    if not row or g.user["id"] not in (row["owner_id"], row["member_id"]):
        abort(404)
    return row


@loans.post("/messages/<int:thread_id>/proposal")
@login_required
def propose(thread_id):
    """Check the conversation, then create a pending transaction and proposal together."""
    rate_limit("loan-proposal", 20, 3600, str(g.user["id"]))
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        conversation = get_participant_conversation(thread_id)
        item = require_available_loan_item(
            conversation["item_id"], conversation["owner_id"]
        )
        # A conversation begins before either person submits a formal proposal.
        speakers = {
            r[0]
            for r in db.execute(
                "SELECT DISTINCT sender_id FROM messages WHERE thread_id = ?",
                (thread_id,),
            )
        }
        if not {conversation["member_id"], conversation["owner_id"]}.issubset(speakers):
            abort(
                409, "Exchange messages with the other person before proposing a loan."
            )
        existing = db.execute(
            """
                SELECT id
                FROM transactions
                WHERE item_id = ?
                    AND member_id = ?
                    AND state IN ('pending',
                                  'active')
            """,
            (item["id"], conversation["member_id"]),
        ).fetchone()
        if existing:
            abort(409, "Open your existing agreement from History to continue.")
        if request.form.get("listing_revision") != str(item["revision"]):
            abort(
                409,
                "The listing changed. Reload the conversation before proposing terms.",
            )
        start, due, conditions, collection, exchange = read_proposal_values(
            conversation
        )
        transaction_id = create_transaction(db, item, conversation["member_id"], "loan")
        people = {
            r["id"]: r
            for r in db.execute(
                "SELECT id, username, email FROM users WHERE id IN (?, ?)",
                (conversation["owner_id"], conversation["member_id"]),
            )
        }
        owner, member = (
            people[conversation["owner_id"]],
            people[conversation["member_id"]],
        )
        db.execute(
            "UPDATE transactions SET lending_conditions = ? WHERE id = ?",
            (conditions, transaction_id),
        )
        db.execute(
            ("""
                    INSERT INTO loan_agreements (transaction_id, thread_id, proposed_by, start_date, due_date, collection_details, exchange_item_id, exchange_item_name, exchange_revision, owner_username, member_username, owner_email, member_email)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """),
            (
                transaction_id,
                thread_id,
                g.user["id"],
                start,
                due,
                collection,
                exchange["id"] if exchange else None,
                exchange["name"] if exchange else "",
                exchange["revision"] if exchange else None,
                owner["username"],
                member["username"],
                owner["email"],
                member["email"],
            ),
        )
        save_proposal_event(db, transaction_id)
    return redirect(url_for("loans.detail", transaction_id=transaction_id), code=303)


def save_proposal_event(db, transaction_id):
    """Copy the displayed terms into the permanent activity timeline."""
    record = get_loan_agreement(transaction_id)
    snapshot = {
        key: record[key]
        for key in (
            "version",
            "start_date",
            "due_date",
            "lending_conditions",
            "collection_details",
            "exchange_item_id",
            "exchange_item_name",
            "item_name",
        )
    }
    record_loan_event(
        db,
        transaction_id,
        "Terms proposed",
        json.dumps(snapshot, ensure_ascii=False, indent=2),
    )


@loans.get("/loans/<int:transaction_id>")
@login_required
def detail(transaction_id):
    """Display a participant’s agreement, available exchange items and saved activity."""
    record = get_loan_agreement(transaction_id)
    if not record or g.user["id"] not in (record["owner_id"], record["member_id"]):
        abort(404)
    choices = (
        get_db()
        .execute(
            """
                SELECT id,
                       name
                FROM items
                WHERE owner_id = ?
                    AND listing_type = 'loan'
                    AND status = 'available'
                    AND is_archived = 0
                    AND is_removed = 0
            """,
            (record["member_id"],),
        )
        .fetchall()
    )
    events = (
        get_db()
        .execute(
            """
                SELECT e.*,
                       u.username
                FROM loan_events e
                LEFT JOIN users u ON u.id = e.actor_id
                WHERE transaction_id = ?
                ORDER BY e.id
            """,
            (transaction_id,),
        )
        .fetchall()
    )
    return render_template(
        "loan.html",
        record=record,
        choices=choices,
        events=events,
        today=date.today().isoformat(),
    )


# Agreement actions run inside the route’s single database transaction.


def revise_loan_terms(db, record):
    """Save a counterproposal and increase the version that the other person must accept."""
    transaction_id = record["id"]
    if record["state"] != "pending" or record["accepted_at"]:
        abort(
            409,
            "Cancel an accepted agreement before arranging a different loan.",
        )
    validate_agreement_items(record)
    start, due, conditions, collection, exchange = read_proposal_values(
        record, transaction_id
    )
    db.execute(
        "UPDATE transactions SET lending_conditions = ? WHERE id = ?",
        (conditions, transaction_id),
    )
    db.execute(
        ("""
                UPDATE loan_agreements
                SET VERSION = VERSION + 1,
                                        proposed_by = ?,
                                        start_date = ?,
                                        due_date = ?,
                                        collection_details = ?,
                                        exchange_item_id = ?,
                                        exchange_item_name = ?,
                                        exchange_revision = ?
                WHERE transaction_id = ?
            """),
        (
            g.user["id"],
            start,
            due,
            collection,
            exchange["id"] if exchange else None,
            exchange["name"] if exchange else "",
            exchange["revision"] if exchange else None,
            transaction_id,
        ),
    )
    save_proposal_event(db, transaction_id)


def accept_loan_terms(db, record):
    """Reserve the goods when the other participant accepts this exact proposal."""
    transaction_id = record["id"]
    if (
        record["state"] != "pending"
        or record["accepted_at"]
        or record["proposed_by"] == g.user["id"]
    ):
        abort(409, "Only the other participant can accept a pending proposal.")
    if request.form.get("agree") != "yes":
        abort(400, "Confirm that you agree to the displayed terms.")
    validate_agreement_items(record)
    if record["start_date"] < date.today().isoformat():
        abort(409, "The collection date has passed. Propose updated dates.")
    db.execute(
        "UPDATE loan_agreements SET accepted_at = CURRENT_TIMESTAMP WHERE transaction_id = ?",
        (transaction_id,),
    )
    record_loan_event(
        db,
        transaction_id,
        "Terms accepted",
        "Both participants agreed to proposal version " + str(record["version"]),
    )


def confirm_loan_collection(db, record):
    """Record one collection confirmation and start the loan after both confirmations."""
    transaction_id = record["id"]
    if record["state"] != "pending" or not record["accepted_at"]:
        abort(409, "Agree the terms before confirming collection.")
    validate_agreement_items(record)
    if not record["start_date"] <= date.today().isoformat() <= record["due_date"]:
        abort(409, "Confirm collection during the agreed loan dates.")
    field = (
        "owner_handover" if g.user["id"] == record["owner_id"] else "member_handover"
    )
    if record[field]:
        abort(409, "You already confirmed collection.")
    if request.form.get("confirm") != "yes":
        abort(400, "Confirm that the physical handover has happened.")
    db.execute(
        f"UPDATE loan_agreements SET {field} = 1 WHERE transaction_id = ?",
        (transaction_id,),
    )
    record_loan_event(
        db,
        transaction_id,
        "Collection confirmed",
        "Physical handover confirmed by this participant, including any exchange item.",
    )
    updated = get_loan_agreement(transaction_id)
    if updated["owner_handover"] and updated["member_handover"]:
        confirm_transaction(db, updated, updated["owner_id"])
        if updated["exchange_item_id"]:
            db.execute(
                "UPDATE items SET status = 'borrowed', borrower_id = ? WHERE id = ?",
                (updated["owner_id"], updated["exchange_item_id"]),
            )
            from trades import close_listing_requests

            close_listing_requests(db, updated["exchange_item_id"])
        record_loan_event(
            db,
            transaction_id,
            "Loan started",
            "Both participants confirmed collection.",
        )


def cancel_loan_agreement(db, record):
    """Release a pending agreement only before anyone reports a physical handover."""
    transaction_id = record["id"]
    if record["state"] != "pending":
        abort(409, "An active loan must use the return process.")
    if record["owner_handover"] or record["member_handover"]:
        abort(
            409,
            "A handover has been reported. Contact the other person or report an issue for admin review.",
        )
    db.execute(
        "UPDATE transactions SET state = 'cancelled' WHERE id = ?",
        (transaction_id,),
    )
    record_loan_event(
        db,
        transaction_id,
        "Cancelled",
        "Cancelled before collection. Reservations released.",
    )


def report_loan_issue(db, record):
    """Pause an agreement and save the participant’s explanation for admin review."""
    transaction_id = record["id"]
    if record["state"] not in ("pending", "active") or record["dispute_open"]:
        abort(409, "This agreement cannot open another issue.")
    reason = request.form.get("reason", "").strip()
    if not 10 <= len(reason) <= 1000:
        abort(400, "Describe the problem in 10–1,000 characters.")
    db.execute(
        "UPDATE loan_agreements SET dispute_open = 1 WHERE transaction_id = ?",
        (transaction_id,),
    )
    record_loan_event(db, transaction_id, "Issue reported", reason)


@loans.post("/loans/<int:transaction_id>/<action>")
@login_required
def act(transaction_id, action):
    """Check the caller and form version, then run one action in a database transaction."""
    rate_limit("loan-action", 40, 3600, str(g.user["id"]))
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        record = get_loan_agreement(transaction_id)
        if not record or g.user["id"] not in (record["owner_id"], record["member_id"]):
            abort(404)
        if request.form.get("version") != str(record["version"]):
            abort(
                409, "These terms have changed. Reload and review the latest proposal."
            )
        if record["dispute_open"] and action in ("accept", "handover", "revise"):
            abort(409, "Wait for the admin to review the reported issue.")
        # Each action has one function, so its checks can be read together.
        if action == "revise":
            revise_loan_terms(db, record)
        elif action == "accept":
            accept_loan_terms(db, record)
        elif action == "handover":
            confirm_loan_collection(db, record)
        elif action == "cancel":
            cancel_loan_agreement(db, record)
        elif action == "return":
            finish_loan(db, record, g.user["id"])
        elif action == "issue":
            report_loan_issue(db, record)
        else:
            abort(404)
    flash("Loan agreement updated.", "success")
    return redirect(url_for("loans.detail", transaction_id=transaction_id), code=303)
