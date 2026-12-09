"""Let borrowers and lenders contact each other through private conversations."""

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
from datetime import date

messages = Blueprint("messages", __name__)
MAX_MESSAGE_LENGTH = 1500


def message_error(body):
    """Keep a blank or oversized message out of the saved conversation."""
    if not 1 <= len(body) <= MAX_MESSAGE_LENGTH:
        return "Write a message of 1 to 1,500 characters."
    return None


def conversation_history(thread_id):
    """Fetch this conversation’s messages in the order they were sent."""
    return (
        get_db()
        .execute(
            """
            SELECT m.*,
                   u.username AS author_name
            FROM messages AS m
            JOIN users AS u ON u.id = m.sender_id
            WHERE m.thread_id = ?
            ORDER BY m.id
        """,
            (thread_id,),
        )
        .fetchall()
    )


@messages.after_request
def prevent_message_caching(response):
    """Keep private messages out of the browser's page cache."""
    response.headers["Cache-Control"] = "no-store"
    return response


# Show conversations only when the current user is their lender or borrower.
@messages.get("/messages")
@login_required
def inbox():
    """List only conversations involving the signed-in lender or borrower."""
    user_id = g.user["id"]
    threads = (
        get_db()
        .execute(
            """
            SELECT t.id,
                   i.name AS item_name,
                   last.body,
                   last.created_at,
                   CASE
                       WHEN i.owner_id = ? THEN member.username
                       ELSE owner.username
                   END AS other_name
            FROM message_threads AS t
            JOIN items AS i ON i.id = t.item_id
            JOIN users AS OWNER ON owner.id = i.owner_id
            JOIN users AS member ON member.id = t.member_id
            JOIN messages AS LAST ON last.id =
                (SELECT MAX(id)
                 FROM messages
                 WHERE thread_id = t.id)
            WHERE i.owner_id = ?
                OR t.member_id = ?
            ORDER BY last.id DESC
        """,
            (user_id, user_id, user_id),
        )
        .fetchall()
    )
    return render_template("messages.html", threads=threads)


# A borrower can ask about a listing before borrowing it.
@messages.route("/items/<int:item_id>/contact", methods=["GET", "POST"])
@login_required
def contact(item_id):
    """Show or create the borrower’s private conversation about a loan listing."""
    item = get_item(item_id)
    if (
        item is None
        or item["listing_type"] != "loan"
        or item["owner_id"] is None
        or item["owner_id"] == g.user["id"]
    ):
        abort(404)

    db = get_db()
    thread = db.execute(
        "SELECT id FROM message_threads WHERE item_id = ? AND member_id = ?",
        (item_id, g.user["id"]),
    ).fetchone()
    participant = db.execute(
        """
                                 SELECT 1
                                 FROM transactions
                                 WHERE item_id = ?
                                     AND member_id = ?
                                     AND state IN ('active',
                                                   'completed')
                                 LIMIT 1
                             """,
        (item_id, g.user["id"]),
    ).fetchone()
    if (
        thread is None
        and not participant
        and (
            not can_trade(item) or item["is_archived"] or item["status"] != "available"
        )
    ):
        abort(404)
    if thread is not None and request.method == "GET":
        return redirect(url_for("messages.thread", thread_id=thread["id"]), code=303)

    body = request.form.get("body", "").strip()
    if request.method == "POST":
        rate_limit("message", 30, 60, str(g.user["id"]))
    error = message_error(body) if request.method == "POST" else None
    if request.method == "GET" or error:
        return render_template(
            "conversation.html",
            item=item,
            other_name=item["owner_name"],
            other_id=item["owner_id"],
            history=[],
            thread_id=None,
            body=body,
            error=error,
            loan_records=[],
            choices=[],
            today=date.today().isoformat(),
        ), (400 if error else 200)

    # Creating the conversation and its first message succeeds or fails together.
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = get_item(item_id)
        if (
            thread is None
            and not participant
            and (
                not can_trade(current)
                or current["is_archived"]
                or current["status"] != "available"
            )
        ):
            abort(409, "This listing is no longer available for new conversations.")
        db.execute(
            """
                INSERT INTO message_threads (item_id, member_id)
                VALUES (?, ?) ON CONFLICT (item_id, member_id) DO NOTHING
            """,
            (item_id, g.user["id"]),
        )
        thread = db.execute(
            "SELECT id FROM message_threads WHERE item_id = ? AND member_id = ?",
            (item_id, g.user["id"]),
        ).fetchone()
        db.execute(
            "INSERT INTO messages (thread_id, sender_id, body) VALUES (?, ?, ?)",
            (thread["id"], g.user["id"], body),
        )

    flash("Message sent to the lender.", "success")
    return redirect(url_for("messages.thread", thread_id=thread["id"]), code=303)


@messages.route("/messages/<int:thread_id>", methods=["GET", "POST"])
@login_required
def thread(thread_id):
    """Check participant access, save valid replies and show the loan proposals."""
    db = get_db()
    if request.method == "POST":
        rate_limit("message", 30, 60, str(g.user["id"]))
    conversation = db.execute(
        """
            SELECT t.*,
                   i.owner_id,
                   owner.username AS owner_name,
                   member.username AS member_name
            FROM message_threads AS t
            JOIN items AS i ON i.id = t.item_id
            JOIN users AS OWNER ON owner.id = i.owner_id
            JOIN users AS member ON member.id = t.member_id
            WHERE t.id = ?
        """,
        (thread_id,),
    ).fetchone()

    # Guessing a conversation URL gives no access to its contents or reply action.
    if conversation is None or g.user["id"] not in (
        conversation["owner_id"],
        conversation["member_id"],
    ):
        abort(404)

    body = request.form.get("body", "").strip()
    error = message_error(body) if request.method == "POST" else None
    if request.method == "POST" and error is None:
        with db:
            db.execute(
                "INSERT INTO messages (thread_id, sender_id, body) VALUES (?, ?, ?)",
                (thread_id, g.user["id"], body),
            )
        return redirect(url_for("messages.thread", thread_id=thread_id), code=303)

    other_name = conversation["owner_name"]
    other_id = conversation["owner_id"]
    if g.user["id"] == conversation["owner_id"]:
        other_name = conversation["member_name"]
        other_id = conversation["member_id"]
    return (
        render_template(
            "conversation.html",
            item=get_item(conversation["item_id"]),
            other_name=other_name,
            other_id=other_id,
            history=conversation_history(thread_id),
            thread_id=thread_id,
            body=body,
            error=error,
            loan_records=db.execute(
                """
                                    SELECT t.id,
                                           t.state,
                                           a.accepted_at
                                    FROM transactions t
                                    JOIN loan_agreements a ON a.transaction_id = t.id
                                    WHERE t.item_id = ?
                                        AND t.member_id = ?
                                    ORDER BY t.id DESC
                                """,
                (conversation["item_id"], conversation["member_id"]),
            ).fetchall(),
            choices=db.execute(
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
                (conversation["member_id"],),
            ).fetchall(),
            today=date.today().isoformat(),
        ),
        400 if error else 200,
    )
