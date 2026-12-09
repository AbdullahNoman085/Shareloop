"""Public account profiles and ratings tied to completed transactions."""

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
from database import get_db

profiles = Blueprint("profiles", __name__)


@profiles.get("/profile")
@login_required
def mine():
    """Open the public profile page belonging to the current account."""
    return redirect(url_for("profiles.view", user_id=g.user["id"]), code=303)


@profiles.get("/profiles/<int:user_id>")
def view(user_id):
    """Display public profile details, visible posts and transaction-based reviews."""
    db = get_db()
    account = db.execute(
        "SELECT id, username, bio, email_verified, is_admin, is_suspended FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if account is None or (
        account["is_suspended"] and not (g.user and g.user["is_admin"])
    ):
        abort(404)
    summary = db.execute(
        "SELECT AVG(stars) AS average, COUNT(*) AS count FROM ratings WHERE reviewee_id = ?",
        (user_id,),
    ).fetchone()
    reviews = db.execute(
        """
            SELECT r.*,
                   u.username AS reviewer_name,
                   t.item_name,
                   t.kind,
                   t.owner_id
            FROM ratings AS r
            JOIN users AS u ON u.id = r.reviewer_id
            JOIN transactions AS t ON t.id = r.transaction_id
            WHERE r.reviewee_id = ?
            ORDER BY r.id DESC
        """,
        (user_id,),
    ).fetchall()
    items = db.execute(
        """
            SELECT i.*,
                   EXISTS
                (SELECT 1
                 FROM listing_photos
                 WHERE item_id = i.id
                     AND POSITION = 1) AS has_photo
            FROM items AS i
            WHERE i.owner_id = ?
                AND i.status = 'available'
                AND i.is_archived = 0
                AND i.is_removed = 0
                AND EXISTS
                    (SELECT 1
                     FROM users
                     WHERE id = i.owner_id
                         AND is_suspended = 0)
            ORDER BY i.id DESC
        """,
        (user_id,),
    ).fetchall()
    return render_template(
        "profile.html", account=account, summary=summary, reviews=reviews, items=items
    )


@profiles.route("/profile/edit", methods=["GET", "POST"])
@login_required
def edit():
    """Validate and update the current account’s public biography."""
    db = get_db()
    account = db.execute(
        "SELECT bio FROM users WHERE id = ?", (g.user["id"],)
    ).fetchone()
    bio = account["bio"]
    error = None
    if request.method == "POST":
        bio = request.form.get("bio", "").strip()
        if len(bio) > 500:
            error = "Keep your profile description to 500 characters."
        else:
            with db:
                db.execute("UPDATE users SET bio = ? WHERE id = ?", (bio, g.user["id"]))
            flash("Profile saved.", "success")
            return redirect(url_for("profiles.view", user_id=g.user["id"]), code=303)
    return render_template("profile_form.html", bio=bio, error=error), (
        400 if error else 200
    )


@profiles.route("/history/<int:transaction_id>/rate", methods=["GET", "POST"])
@login_required
def rate(transaction_id):
    """Allow each eligible participant to review the other person once."""
    db = get_db()
    transaction = db.execute(
        "SELECT * FROM transactions WHERE id = ?", (transaction_id,)
    ).fetchone()
    if transaction is None or g.user["id"] not in (
        transaction["owner_id"],
        transaction["member_id"],
    ):
        abort(404)
    if transaction["state"] != "completed" or (
        transaction["kind"] == "sale" and not transaction["member_confirmed"]
    ):
        abort(
            409,
            "Ratings open after the buyer confirms receipt or the lender confirms the returned item.",
        )

    # The transaction supplies the other person's ID, regardless of any posted fields.
    target_id = transaction["owner_id"]
    if g.user["id"] == target_id:
        target_id = transaction["member_id"]
    target = db.execute(
        "SELECT id, username FROM users WHERE id = ?", (target_id,)
    ).fetchone()
    existing = db.execute(
        "SELECT id FROM ratings WHERE transaction_id = ? AND reviewer_id = ?",
        (transaction_id, g.user["id"]),
    ).fetchone()
    if existing is not None:
        abort(409, "You have already rated this transaction.")

    error = None
    comment = request.form.get("comment", "").strip()
    stars = request.form.get("stars", "")
    if request.method == "POST":
        if stars not in ("1", "2", "3", "4", "5") or len(comment) > 500:
            error = "Choose 1 to 5 stars and use up to 500 characters for the comment."
        else:
            # Check again after obtaining the lock to handle simultaneous submissions.
            with db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT id FROM ratings WHERE transaction_id = ? AND reviewer_id = ?",
                    (transaction_id, g.user["id"]),
                ).fetchone()
                if existing is not None:
                    abort(409, "You have already rated this transaction.")
                db.execute(
                    """
                        INSERT INTO ratings (transaction_id, reviewer_id, reviewee_id, stars, COMMENT)
                        VALUES (?, ?, ?, ?, ?)
                    """,
                    (transaction_id, g.user["id"], target_id, int(stars), comment),
                )
            flash("Rating saved.", "success")
            return redirect(url_for("profiles.view", user_id=target_id), code=303)
    return render_template(
        "rating_form.html",
        transaction=transaction,
        target=target,
        stars=stars,
        comment=comment,
        error=error,
    ), (400 if error else 200)
