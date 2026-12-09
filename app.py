"""Configure ShareLoop and handle listing, photo and loan pages."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.


from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_wtf.csrf import CSRFError, CSRFProtect

from accounts import accounts, login_required
from database import get_db, get_item, init_app
from messages import messages
from loans import loans, is_item_reserved
from offers import offers
from photos import read_photos
from listings import listings, read_listing_values, validate_listing
from profiles import profiles
from trades import trades, pending_purchase, request_loan, return_loan_by_item
from moderation import moderation, init_cli
from security import configure, install_headers, may_view_item, rate_limit

LISTING_TYPES = ("sale", "loan")


def pounds(price_pence):
    """Display whole pence as pounds without floating-point arithmetic."""
    whole, fraction = divmod(price_pence, 100)
    return f"£{whole:,}.{fraction:02d}"


def create_app(config=None):
    """Create the app. Tests pass in a separate temporary database."""
    app = Flask(__name__)
    configure(app, config)

    # Register the route modules and check the session token on each POST.
    CSRFProtect(app)
    init_app(app)
    app.register_blueprint(accounts)
    app.register_blueprint(offers)
    app.register_blueprint(messages)
    app.register_blueprint(loans)
    app.register_blueprint(listings)
    app.register_blueprint(profiles)
    app.register_blueprint(trades)
    app.register_blueprint(moderation)
    init_cli(app)
    install_headers(app)
    app.add_template_filter(pounds)
    app.jinja_env.globals["loan_reserved"] = is_item_reserved

    @app.get("/health")
    def health():
        """Let a hosting service check that the application and database are reachable."""
        get_db().execute("SELECT 1").fetchone()
        return {"status": "ok"}

    # Browse shows new listings first and can filter to sales or loans.
    @app.get("/")
    def browse():
        """Fetch visible listings and apply the search and listing-type filters."""
        listing_type = request.args.get("type", "all")
        if listing_type not in LISTING_TYPES:
            listing_type = "all"
        search_query = request.args.get("q", "").strip()[:80]

        items = (
            get_db()
            .execute(
                """
                SELECT i.*,
                       u.username AS owner_name,

                    (SELECT AVG(stars)
                     FROM ratings
                     WHERE reviewee_id = i.owner_id) AS owner_rating,
                       EXISTS
                    (SELECT 1
                     FROM listing_photos
                     WHERE item_id = i.id
                         AND POSITION = 1) AS has_photo,
                              EXISTS
                    (SELECT 1
                     FROM transactions
                     WHERE item_id = i.id
                         AND kind = 'sale'
                         AND state = 'pending') AS pending_sale
                FROM items AS i
                LEFT JOIN users AS u ON u.id = i.owner_id
                WHERE i.status = 'available'
                    AND i.is_archived = 0
                    AND i.is_removed = 0
                    AND u.id IS NOT NULL
                    AND u.is_suspended = 0
                    AND (? = 'all'
                         OR i.listing_type = ?)
                    AND (? = ''
                         OR instr(lower(i.name), lower(?)) > 0
                         OR instr(lower(i.description), lower(?)) > 0)
                ORDER BY i.id DESC
            """,
                (listing_type, listing_type, search_query, search_query, search_query),
            )
            .fetchall()
        )
        return render_template(
            "index.html",
            items=items,
            listing_type=listing_type,
            search_query=search_query,
        )

    # Display the form on GET. Validate and save the listing on POST.
    @app.route("/items/new", methods=["GET", "POST"])
    @login_required
    def add_item():
        """Show the listing form or validate and save the submitted item and photos."""
        if request.method == "GET":
            defaults = {"condition": "Used", "listing_type": "sale"}
            return render_template("listing_form.html", values=defaults, errors={})

        rate_limit("post-listing", 10, 3600, str(g.user["id"]))
        values = read_listing_values()
        errors, price_pence = validate_listing(values)
        photos = []

        if not errors:
            try:
                photos = read_photos(request.files.getlist("photos"))
            except ValueError as error:
                errors["photos"] = str(error)
        if errors:
            return (
                render_template("listing_form.html", values=values, errors=errors),
                400,
            )

        # Save the listing and its photos in one transaction.
        db = get_db()
        with db:
            db.execute("BEGIN IMMEDIATE")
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
                abort(
                    409,
                    "You can keep up to 50 available posts. Withdraw an older post first.",
                )
            result = db.execute(
                """
                    INSERT INTO items (name, description, CONDITION, listing_type, price_pence, owner_id, lending_conditions)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    values["name"],
                    values["description"],
                    values["condition"],
                    values["listing_type"],
                    price_pence,
                    g.user["id"],
                    values["lending_conditions"],
                ),
            )
            db.executemany(
                "INSERT INTO listing_photos (item_id, position, jpeg) VALUES (?, ?, ?)",
                [
                    (result.lastrowid, position, photo)
                    for position, photo in enumerate(photos, 1)
                ],
            )

        flash("Listing posted.", "success")
        return redirect(url_for("browse"), code=303)

    # The details page loads photo numbers. The browser requests each image separately.
    def render_item(item):
        """Load the current listing and the signed-in user's request or offer."""
        db = get_db()
        photos = db.execute(
            "SELECT position FROM listing_photos WHERE item_id = ? ORDER BY position",
            (item["id"],),
        ).fetchall()

        my_offer = None
        if g.user and item["listing_type"] == "sale":
            my_offer = db.execute(
                """
                    SELECT status
                    FROM offers
                    WHERE item_id = ?
                        AND buyer_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                """,
                (item["id"], g.user["id"]),
            ).fetchone()

        my_request = None
        if g.user and item["listing_type"] == "loan":
            my_request = db.execute(
                "SELECT id FROM transactions WHERE item_id = ? AND member_id = ? AND state = 'pending'",
                (item["id"], g.user["id"]),
            ).fetchone()
        return render_template(
            "item.html",
            item=item,
            photos=photos,
            my_offer=my_offer,
            my_request=my_request,
            pending_sale=pending_purchase(item["id"]),
        )

    @app.get("/items/<int:item_id>")
    def item_details(item_id):
        """Check listing visibility before displaying its description and controls."""
        item = get_item(item_id)
        if item is None or not may_view_item(item):
            abort(404)
        return render_item(item)

    @app.get("/items/<int:item_id>/photos/<int:position>")
    def photo(item_id, position):
        """Return one saved image only when the viewer may open its listing."""
        item = get_item(item_id)
        if item is None or not may_view_item(item):
            abort(404)
        row = (
            get_db()
            .execute(
                "SELECT jpeg FROM listing_photos WHERE item_id = ? AND position = ?",
                (item_id, position),
            )
            .fetchone()
        )
        if row is None:
            abort(404)
        return Response(
            row["jpeg"],
            mimetype="image/jpeg",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    # Old Borrow links open a conversation. Agreed loans use the loans blueprint.
    @app.post("/items/<int:item_id>/<action>")
    @login_required
    def change_status(item_id, action):
        """Support earlier Borrow and Return links through the current loan rules."""
        if action == "borrow":
            return request_loan(item_id)
        if action == "return":
            return return_loan_by_item(item_id)
        abort(404)

    # Give people a clear recovery step for expired forms and oversized uploads.
    @app.errorhandler(CSRFError)
    def invalid_form(_error):
        """Ask the user to reload when a form token is missing or expired."""
        return (
            render_template(
                "error.html",
                heading="Please reload the form",
                message="Open the page again to get a fresh form, then try your action.",
            ),
            400,
        )

    @app.errorhandler(413)
    def upload_too_large(_error):
        """Explain a rejected upload while keeping the optional-photo rule clear."""
        return (
            render_template(
                "error.html",
                heading="Upload too large",
                message="This request exceeded a server limit. Try smaller files or ask the site admin to check the hosting upload settings. Photos are optional, with a maximum of 10.",
            ),
            413,
        )

    # Display expected errors without exposing tracebacks or database details.
    from werkzeug.exceptions import HTTPException, SecurityError

    @app.errorhandler(HTTPException)
    def expected_error(error):
        """Show expected HTTP errors without exposing internal database details."""
        response = error.get_response()
        if isinstance(error, SecurityError):
            # An invalid Host can be rejected before Flask has a URL adapter.
            # Its error page must not try to build navigation links.
            response.set_data("Unrecognized website address.")
            response.content_type = "text/plain; charset=utf-8"
            return response
        response.set_data(
            render_template("error.html", heading=error.name, message=error.description)
        )
        response.content_type = "text/html; charset=utf-8"
        return response

    @app.errorhandler(500)
    def server_error(_error):
        """Show a recovery message when an unexpected server error occurs."""
        return (
            render_template(
                "error.html",
                heading="Something went wrong",
                message="Please try again. If it continues, contact the site admin.",
            ),
            500,
        )

    return app


# The Windows launcher runs this entry point on the local computer.
if __name__ == "__main__":
    create_app().run(host="127.0.0.1")
