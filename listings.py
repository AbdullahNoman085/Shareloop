"""Let an owner edit or withdraw listings while preserving activity records."""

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
from offers import parse_pence
from photos import read_photos
from trades import close_listing_requests
from security import rate_limit
from loans import is_item_reserved

listings = Blueprint("listings", __name__)
FORM_FIELDS = (
    "name",
    "description",
    "condition",
    "listing_type",
    "price",
    "lending_conditions",
)


def read_listing_values():
    """Collect the form fields and discard lending conditions from sale listings."""
    values = {field: request.form.get(field, "").strip() for field in FORM_FIELDS}
    if values["listing_type"] != "loan":
        values["lending_conditions"] = ""
    return values


def validate_listing(values):
    """The create and edit forms use the same server-side validation."""
    errors = {}
    if not 1 <= len(values["name"]) <= 80:
        errors["name"] = "Enter an item name of 1 to 80 characters."
    if len(values["description"]) > 240:
        errors["description"] = "Use up to 240 characters."
    if values["condition"] not in ("New", "Used"):
        errors["condition"] = "Choose New or Used."
    if values["listing_type"] not in ("sale", "loan"):
        errors["listing_type"] = "Choose For sale or To borrow."
    if values["listing_type"] == "loan" and len(values["lending_conditions"]) > 1000:
        errors["lending_conditions"] = (
            "Keep the lending conditions to 1,000 characters."
        )
    price_pence = None
    if values["listing_type"] == "sale":
        price_pence = parse_pence(values["price"])
        if price_pence is None:
            errors["price"] = "Enter £0.01 to £1,000,000 with up to two decimal places."
    return errors, price_pence


@listings.get("/my/posts")
@login_required
def my_posts():
    """Display every listing owned by the signed-in account."""
    items = (
        get_db()
        .execute(
            """
            SELECT i.*,
                   EXISTS
                (SELECT 1
                 FROM listing_photos
                 WHERE item_id = i.id
                     AND POSITION = 1) AS has_photo
            FROM items AS i
            WHERE owner_id = ?
            ORDER BY id DESC
        """,
            (g.user["id"],),
        )
        .fetchall()
    )
    return render_template("my_posts.html", items=items)


@listings.route("/items/<int:item_id>/edit", methods=["GET", "POST"])
@login_required
def edit(item_id):
    """Validate edits, check the current revision and save text and photos together."""
    item = get_item(item_id)
    if item is None or item["owner_id"] != g.user["id"]:
        abort(404)
    if item["is_removed"]:
        abort(403, "An admin removed this post. Contact the admin about a review.")
    if item["status"] != "available":
        abort(409, "Manage this completed sale or active loan from History.")
    db = get_db()
    existing_photos = db.execute(
        "SELECT position FROM listing_photos WHERE item_id = ? ORDER BY position",
        (item_id,),
    ).fetchall()

    if request.method == "GET":
        values = dict(item)
        price = item["price_pence"]
        values["price"] = "" if price is None else f"{price // 100}.{price % 100:02d}"
        return render_template(
            "listing_form.html",
            item=item,
            values=values,
            errors={},
            existing_photos=existing_photos,
        )

    rate_limit("edit-listing", 20, 3600, str(g.user["id"]))
    values = read_listing_values()
    errors, price_pence = validate_listing(values)
    remove_photos = request.form.getlist("remove_photos")
    valid_positions = {str(photo["position"]) for photo in existing_photos}
    if not set(remove_photos).issubset(valid_positions):
        errors["photos"] = "Reload the form to select photos from this listing."
    photos = []
    if not errors:
        try:
            photos = read_photos(request.files.getlist("photos"))
        except ValueError as error:
            errors["photos"] = str(error)
    if len(existing_photos) - len(set(remove_photos)) + len(photos) > 10:
        errors["photos"] = "Keep up to 10 photos in total."
    if errors:
        return (
            render_template(
                "listing_form.html",
                item=item,
                values=values,
                errors=errors,
                existing_photos=existing_photos,
            ),
            400,
        )

    new_fields = (
        values["name"],
        values["description"],
        values["condition"],
        values["listing_type"],
        price_pence,
        values["lending_conditions"],
    )
    old_fields = tuple(
        item[field]
        for field in (
            "name",
            "description",
            "condition",
            "listing_type",
            "price_pence",
            "lending_conditions",
        )
    )
    changed = new_fields != old_fields or bool(remove_photos) or bool(photos)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if is_item_reserved(item_id):
            abort(
                409,
                "This item is reserved by an agreed loan. Manage the agreement first.",
            )
        current = get_item(item_id)
        if (
            current["status"] != "available"
            or current["is_removed"]
            or current["revision"] != item["revision"]
            or request.form.get("revision") != str(current["revision"])
        ):
            abort(
                409,
                "The listing changed while this form was open. Reload it before editing.",
            )
        if changed:
            db.execute(
                """
                    UPDATE items
                    SET name = ?,
                        description = ?,
                        CONDITION = ?,
                                    listing_type = ?,
                                    price_pence = ?,
                                    lending_conditions = ?,
                                    revision = revision + 1
                    WHERE id = ?
                """,
                (*new_fields, item_id),
            )
            # Close proposals tied to the previous description, price or conditions.
            close_listing_requests(db, item_id)
            if remove_photos or photos:
                remaining = [
                    row["jpeg"]
                    for row in db.execute(
                        "SELECT position, jpeg FROM listing_photos WHERE item_id = ? ORDER BY position",
                        (item_id,),
                    )
                    if str(row["position"]) not in remove_photos
                ]
                db.execute("DELETE FROM listing_photos WHERE item_id = ?", (item_id,))
                db.executemany(
                    "INSERT INTO listing_photos (item_id, position, jpeg) VALUES (?, ?, ?)",
                    [
                        (item_id, position, photo)
                        for position, photo in enumerate(remaining + photos, 1)
                    ],
                )
    message = (
        "Listing saved. Earlier proposals have been closed."
        if changed
        else "No changes to save."
    )
    flash(message, "success")
    return redirect(url_for("listings.my_posts"), code=303)


@listings.post("/items/<int:item_id>/visibility")
@login_required
def visibility(item_id):
    """Withdraw or relist an owned item when no accepted loan reserves it."""
    action = request.form.get("action")
    if action not in ("archive", "restore"):
        abort(400)
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        item = get_item(item_id)
        if item is None or item["owner_id"] != g.user["id"]:
            abort(404)
        if item["is_removed"]:
            abort(403, "Only an admin can restore a removed post.")
        if item["status"] != "available":
            abort(409, "Use History to manage an active loan or completed sale.")
        if is_item_reserved(item_id):
            abort(
                409,
                "This item is reserved by an agreed loan. Manage the agreement first.",
            )
        archived = 1 if action == "archive" else 0
        if not archived and item["is_archived"]:
            count = db.execute(
                """
                                   SELECT COUNT(*)
                                   FROM items
                                   WHERE owner_id = ?
                                       AND status = 'available'
                                       AND is_archived = 0
                               """,
                (g.user["id"],),
            ).fetchone()[0]
            if count >= 50:
                abort(409, "Withdraw another post before relisting this one.")
        if item["is_archived"] != archived:
            db.execute(
                "UPDATE items SET is_archived = ?, revision = revision + 1 WHERE id = ?",
                (archived, item_id),
            )
            close_listing_requests(db, item_id)
    flash("Listing visibility updated.", "success")
    return redirect(url_for("listings.my_posts"), code=303)
