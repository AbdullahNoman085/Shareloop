"""Handle the private negotiations between buyers and sellers."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

from decimal import Decimal, InvalidOperation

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
from trades import confirm_transaction, create_transaction, pending_purchase
from security import can_trade, rate_limit

offers = Blueprint("offers", __name__)
REPLY_STATUSES = {"accept": "accepted", "decline": "declined", "counter": "countered"}


# Listing prices and offers use the same rules for pounds and pence.
def parse_pence(value):
    """Convert a valid pounds string to whole pence, returning None for invalid input."""
    try:
        amount = Decimal(value)
        if (
            amount.is_finite()
            and Decimal("0.01") <= amount <= 1_000_000
            and amount == amount.quantize(Decimal("0.01"))
        ):
            return int(amount * 100)
    except InvalidOperation:
        pass
    return None


def insert_offer(db, item_id, buyer_id, author_id):
    """Validate the amount and note, then add a proposal to the conversation."""
    price_pence = parse_pence(request.form.get("amount", ""))
    note = request.form.get("note", "").strip()
    if price_pence is None:
        abort(400, "Enter £0.01 to £1,000,000 with up to two decimal places.")
    if len(note) > 300:
        abort(400, "Keep the note to 300 characters.")

    db.execute(
        """
            INSERT INTO offers (item_id, buyer_id, proposed_by, price_pence, note)
            VALUES (?, ?, ?, ?, ?)
        """,
        (item_id, buyer_id, author_id, price_pence, note),
    )


@offers.after_request
def prevent_offer_caching(response):
    """Ask browsers to keep private conversations out of their cache."""
    response.headers["Cache-Control"] = "no-store"
    return response


# My offers shows the latest proposal from each conversation involving this user.
@offers.get("/offers")
@login_required
def dashboard():
    """List the latest buying and selling conversations for the current account."""
    user_id = g.user["id"]
    conversations = (
        get_db()
        .execute(
            """
            SELECT o.*,
                   i.name AS item_name,
                   u.username AS buyer_name
            FROM offers AS o
            JOIN items AS i ON i.id = o.item_id
            JOIN users AS u ON u.id = o.buyer_id
            WHERE (i.owner_id = ?
                   OR o.buyer_id = ?)
                AND o.id =
                    (SELECT MAX(history.id)
                     FROM offers AS history
                     WHERE history.item_id = o.item_id
                         AND history.buyer_id = o.buyer_id)
            ORDER BY o.id DESC
        """,
            (user_id, user_id),
        )
        .fetchall()
    )
    return render_template("offers.html", conversations=conversations)


# A buyer starts from an available sale listing owned by another account.
@offers.post("/items/<int:item_id>/offer")
@login_required
def start(item_id):
    """Create the buyer’s first proposal for a currently available sale listing."""
    buyer_id = g.user["id"]
    db = get_db()
    rate_limit("offer", 20, 60, str(buyer_id))

    with db:
        db.execute("BEGIN IMMEDIATE")
        item = get_item(item_id)
        if item is None:
            abort(404)
        if (
            item["listing_type"] != "sale"
            or item["status"] != "available"
            or item["is_archived"]
            or not can_trade(item)
            or pending_purchase(item_id) is not None
        ):
            abort(409, "This item is unavailable for sale.")
        if item["owner_id"] is None or item["owner_id"] == buyer_id:
            abort(403, "Choose a sale listing posted by another account.")
        if request.form.get("listing_revision") != str(item["revision"]):
            abort(409, "The listing changed. Reload it before making an offer.")

        pending = db.execute(
            "SELECT id FROM offers WHERE item_id = ? AND buyer_id = ? AND status = 'pending'",
            (item_id, buyer_id),
        ).fetchone()
        if pending is None:
            insert_offer(db, item_id, buyer_id, buyer_id)
            flash("Offer sent to the seller.", "success")

    return redirect(
        url_for("offers.thread", item_id=item_id, buyer_id=buyer_id), code=303
    )


@offers.route("/items/<int:item_id>/offers/<int:buyer_id>", methods=["GET", "POST"])
@login_required
def thread(item_id, buyer_id):
    """Display offer history or process an authorised reply to the latest offer."""
    user_id = g.user["id"]
    db = get_db()
    if request.method == "POST":
        rate_limit("offer", 20, 60, str(user_id))

    with db:
        if request.method == "POST":
            # Take the write lock before reading the current offer.
            db.execute("BEGIN IMMEDIATE")

        # Restrict the conversation to the buyer and the listing owner.
        item = get_item(item_id)
        if item is None or user_id not in (item["owner_id"], buyer_id):
            abort(404)

        history = db.execute(
            """
                SELECT o.*,
                       u.username AS author_name
                FROM offers AS o
                JOIN users AS u ON u.id = o.proposed_by
                WHERE o.item_id = ?
                    AND o.buyer_id = ?
                ORDER BY o.id
            """,
            (item_id, buyer_id),
        ).fetchall()
        if not history:
            abort(404)

        latest = history[-1]
        can_reply = (
            item["status"] == "available"
            and not item["is_archived"]
            and can_trade(item)
            and pending_purchase(item_id) is None
            and latest["status"] == "pending"
            and latest["proposed_by"] != user_id
        )
        if request.method == "GET":
            sale_record = db.execute(
                "SELECT state FROM transactions WHERE offer_id = ?", (latest["id"],)
            ).fetchone()
            return render_template(
                "offer_thread.html",
                item=item,
                buyer_id=buyer_id,
                history=history,
                latest=latest,
                can_reply=can_reply,
                sale_record=sale_record,
            )

        # A form from an old tab must never accept a newer offer at another price.
        if not can_reply or request.form.get("offer_id") != str(latest["id"]):
            abort(409, "The offer changed or is unavailable. Reopen it from My offers.")

        decision = request.form.get("decision")
        if decision not in REPLY_STATUSES:
            abort(400, "Choose accept, decline or counteroffer.")

        db.execute(
            "UPDATE offers SET status = ? WHERE id = ?",
            (REPLY_STATUSES[decision], latest["id"]),
        )
        if decision == "counter":
            insert_offer(db, item_id, buyer_id, user_id)
        elif decision == "accept":
            # A seller accepting a buyer's offer gives the owner's permission now.
            # A buyer accepting a counteroffer leaves final confirmation to the seller.
            transaction_id = create_transaction(
                db, item, buyer_id, "sale", latest["price_pence"], latest["id"]
            )
            if user_id == item["owner_id"]:
                transaction = db.execute(
                    "SELECT * FROM transactions WHERE id = ?", (transaction_id,)
                ).fetchone()
                confirm_transaction(db, transaction, user_id)
            else:
                flash(
                    "Price agreed. The seller can confirm this sale from History.",
                    "success",
                )
            db.execute(
                "UPDATE offers SET status = 'closed' WHERE item_id = ? AND status = 'pending'",
                (item_id,),
            )

    flash("Offer updated.", "success")
    return redirect(
        url_for("offers.thread", item_id=item_id, buyer_id=buyer_id), code=303
    )
