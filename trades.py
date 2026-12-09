"""Record activity and require the listing owner's permission before a handover."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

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

trades = Blueprint("trades", __name__)


def pending_purchase(item_id):
    """Find the sale waiting for the seller’s final confirmation."""
    return (
        get_db()
        .execute(
            "SELECT id FROM transactions WHERE item_id = ? AND kind = 'sale' AND state = 'pending'",
            (item_id,),
        )
        .fetchone()
    )


def create_transaction(db, item, member_id, kind, price_pence=None, offer_id=None):
    """Save the agreed item details instead of relying on an editable listing."""
    result = db.execute(
        """
            INSERT INTO transactions (item_id, owner_id, member_id, kind, price_pence, offer_id, item_name, lending_conditions, item_revision)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item["id"],
            item["owner_id"],
            member_id,
            kind,
            price_pence,
            offer_id,
            item["name"],
            item["lending_conditions"],
            item["revision"],
        ),
    )
    return result.lastrowid


def confirm_transaction(db, transaction, actor_id):
    """Run inside a write transaction after checking the owner's permission."""
    if actor_id != transaction["owner_id"]:
        abort(403)
    if transaction["state"] != "pending":
        abort(409, "This request has already been handled.")

    if transaction["kind"] == "loan":
        from loans import get_loan_agreement

        agreed = get_loan_agreement(transaction["id"])
        if (
            not agreed
            or not agreed["accepted_at"]
            or not agreed["owner_handover"]
            or not agreed["member_handover"]
            or agreed["dispute_open"]
        ):
            abort(
                409,
                "Open the loan agreement. Both people must agree and confirm collection first.",
            )

    item = get_item(transaction["item_id"])
    if (
        item["status"] != "available"
        or item["is_archived"]
        or not can_trade(item)
        or item["revision"] != transaction["item_revision"]
    ):
        abort(
            409,
            "The listing has changed or is unavailable. Reopen it before continuing.",
        )
    member = db.execute(
        "SELECT is_suspended FROM users WHERE id = ?", (transaction["member_id"],)
    ).fetchone()
    if not member or member["is_suspended"]:
        abort(409, "The requesting account is unavailable.")

    if transaction["kind"] == "sale":
        db.execute("UPDATE items SET status = 'sold' WHERE id = ?", (item["id"],))
        db.execute(
            """
                UPDATE transactions
                SET state = 'completed',
                    confirmed_at = CURRENT_TIMESTAMP,
                                   completed_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """,
            (transaction["id"],),
        )
    else:
        db.execute(
            "UPDATE items SET status = 'borrowed', borrower_id = ? WHERE id = ?",
            (transaction["member_id"], item["id"]),
        )
        db.execute(
            "UPDATE transactions SET state = 'active', confirmed_at = CURRENT_TIMESTAMP WHERE id = ?",
            (transaction["id"],),
        )

    # Competing requests close in the same transaction as the owner's approval.
    if transaction["kind"] == "loan":
        from loans import record_loan_event

        for competing in db.execute(
            "SELECT id FROM transactions WHERE item_id = ? AND state = 'pending'",
            (item["id"],),
        ).fetchall():
            record_loan_event(
                db,
                competing["id"],
                "Proposal declined",
                "The item was collected under another agreement.",
            )
    db.execute(
        "UPDATE transactions SET state = 'declined' WHERE item_id = ? AND state = 'pending'",
        (item["id"],),
    )
    db.execute(
        "UPDATE offers SET status = 'closed' WHERE item_id = ? AND status = 'pending'",
        (item["id"],),
    )


def close_listing_requests(db, item_id):
    """Close outdated proposals and preserve any reported physical handover."""
    from loans import record_loan_event

    pending = db.execute(
        """
                             SELECT t.id
                             FROM transactions t
                             LEFT JOIN loan_agreements a ON a.transaction_id = t.id
                             WHERE (t.item_id = ?
                                    OR a.exchange_item_id = ?)
                                 AND t.state = 'pending'
                                 AND COALESCE(a.owner_handover, 0) = 0
                                 AND COALESCE(a.member_handover, 0) = 0
                         """,
        (item_id, item_id),
    ).fetchall()
    for row in pending:
        db.execute(
            "UPDATE transactions SET state = 'cancelled' WHERE id = ?", (row["id"],)
        )
        record_loan_event(
            db,
            row["id"],
            "Proposal closed",
            "A linked listing changed or became unavailable.",
        )
    db.execute(
        """
                   UPDATE offers
                   SET status = 'closed'
                   WHERE item_id = ?
                       AND status IN ('pending',
                                      'countered',
                                      'accepted')
               """,
        (item_id,),
    )


def request_loan(item_id):
    """Old Borrow submissions now open the private conversation without changing a loan."""
    item = get_item(item_id)
    if not item or item["listing_type"] != "loan" or item["owner_id"] == g.user["id"]:
        abort(404)
    if item["status"] != "available" or item["is_archived"] or not can_trade(item):
        abort(409, "This item is unavailable.")
    return redirect(url_for("messages.contact", item_id=item_id), code=303)


def finish_loan(db, transaction, actor_id):
    """A borrower reports a return. Only the lender confirms physical receipt."""
    if actor_id not in (transaction["owner_id"], transaction["member_id"]):
        abort(404)
    if transaction["kind"] != "loan" or transaction["state"] != "active":
        abort(409, "This loan has already been returned or is unavailable.")
    from loans import get_loan_agreement, record_loan_event

    agreed = get_loan_agreement(transaction["id"])
    if agreed and agreed["dispute_open"]:
        abort(
            409,
            "An admin must resolve the reported issue before completing the return.",
        )
    if transaction["return_requested"] and actor_id == transaction["member_id"]:
        abort(409, "You already reported this return.")
    if (
        agreed
        and actor_id == transaction["owner_id"]
        and not transaction["return_requested"]
    ):
        abort(
            409, "Wait for the borrower to report the return before confirming receipt."
        )
    if agreed:
        record_loan_event(
            db,
            transaction["id"],
            (
                "Return reported"
                if actor_id == transaction["member_id"]
                else "Return confirmed"
            ),
            "Includes the main item and any exchange item in the agreement.",
        )
    if actor_id == transaction["member_id"]:
        db.execute(
            "UPDATE transactions SET return_requested = 1 WHERE id = ?",
            (transaction["id"],),
        )
        return
    result = db.execute(
        """
            UPDATE items
            SET status = 'available',
                borrower_id = NULL
            WHERE id = ?
                AND status = 'borrowed'
                AND borrower_id = ?
        """,
        (transaction["item_id"], transaction["member_id"]),
    )
    if result.rowcount != 1:
        abort(409, "The current loan has changed. Reopen History.")
    if agreed and agreed["exchange_item_id"]:
        result = db.execute(
            """
                                UPDATE items
                                SET status = 'available',
                                    borrower_id = NULL
                                WHERE id = ?
                                    AND status = 'borrowed'
                                    AND borrower_id = ?
                            """,
            (agreed["exchange_item_id"], transaction["owner_id"]),
        )
        if result.rowcount != 1:
            abort(
                409,
                "The exchange item has changed. Ask the admin to review the agreement.",
            )
    db.execute(
        """
            UPDATE transactions
            SET state = 'completed',
                completed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
        (transaction["id"],),
    )


def return_loan_by_item(item_id):
    """Find the current loan for a listing and apply its return rules."""
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        transaction = db.execute(
            "SELECT * FROM transactions WHERE item_id = ? AND kind = 'loan' AND state = 'active'",
            (item_id,),
        ).fetchone()
        if transaction is None:
            abort(409, "There is no active loan for this item.")
        finish_loan(db, transaction, g.user["id"])
    flash(
        "Return updated. The lender must confirm receipt before the item becomes available again.",
        "success",
    )
    return redirect(url_for("trades.history"), code=303)


@trades.get("/history")
@login_required
def history():
    """Display transaction snapshots involving the signed-in account."""
    records = (
        get_db()
        .execute(
            """
            SELECT t.*,
                   owner.username AS owner_name,
                   member.username AS member_name,
                   EXISTS
                (SELECT 1
                 FROM loan_agreements
                 WHERE transaction_id = t.id) AS has_agreement,
                          EXISTS
                (SELECT 1
                 FROM ratings
                 WHERE transaction_id = t.id
                     AND reviewer_id = ?) AS already_rated
            FROM transactions AS t
            JOIN users AS OWNER ON owner.id = t.owner_id
            JOIN users AS member ON member.id = t.member_id
            WHERE t.owner_id = ?
                OR t.member_id = ?
            ORDER BY t.id DESC
        """,
            (g.user["id"], g.user["id"], g.user["id"]),
        )
        .fetchall()
    )
    return render_template("history.html", records=records)


@trades.post("/history/<int:transaction_id>/<action>")
@login_required
def manage(transaction_id, action):
    """Apply an authorised sale or return action to an existing transaction."""
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        transaction = db.execute(
            "SELECT * FROM transactions WHERE id = ?", (transaction_id,)
        ).fetchone()
        if transaction is None or g.user["id"] not in (
            transaction["owner_id"],
            transaction["member_id"],
        ):
            abort(404)

        from loans import get_loan_agreement

        if transaction["kind"] == "loan" and action in ("approve", "decline", "cancel"):
            abort(409, "Open the loan agreement to manage its terms and collection.")

        if action == "return":
            finish_loan(db, transaction, g.user["id"])
        elif action == "receive":
            if transaction["member_id"] != g.user["id"]:
                abort(403)
            if (
                transaction["kind"] != "sale"
                or transaction["state"] != "completed"
                or transaction["member_confirmed"]
            ):
                abort(
                    409,
                    "Receipt has already been confirmed or this sale is unavailable.",
                )
            db.execute(
                "UPDATE transactions SET member_confirmed = 1 WHERE id = ?",
                (transaction_id,),
            )
        elif action == "approve":
            confirm_transaction(db, transaction, g.user["id"])
        elif action in ("decline", "cancel"):
            expected_actor = (
                transaction["owner_id"]
                if action == "decline"
                else transaction["member_id"]
            )
            if g.user["id"] != expected_actor:
                abort(403)
            if transaction["state"] != "pending":
                abort(409, "This request has already been handled.")
            state = "declined" if action == "decline" else "cancelled"
            db.execute(
                "UPDATE transactions SET state = ? WHERE id = ?",
                (state, transaction_id),
            )
            if transaction["offer_id"] is not None:
                db.execute(
                    "UPDATE offers SET status = 'closed' WHERE id = ?",
                    (transaction["offer_id"],),
                )
        else:
            abort(404)

    flash("Activity updated.", "success")
    return redirect(url_for("trades.history"), code=303)
