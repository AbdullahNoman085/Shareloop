"""Test accounts, photos, negotiations and loans in a temporary database."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import re
from datetime import date, timedelta
import sqlite3
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path

from PIL import Image

from app import create_app
from database import get_db

DEMO_PASSWORD = "demo-password-123"


class ShareLoopTests(unittest.TestCase):
    # Each test starts with independent account cookies and a fresh database.
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = {
            "TESTING": True,
            "DATABASE": Path(directory.name) / "test.db",
            "RATE_LIMITS_ENABLED": False,
            "SECRET_KEY": "independent-test-key-kept-across-test-app-restarts",
        }
        self.app = create_app(self.config)

    def rows(self, sql):
        with self.app.app_context():
            return get_db().execute(sql).fetchall()

    def post(self, client, path, **data):
        # Use a real form token so the tests exercise the same protection as the site.
        page = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page)
        self.assertIsNotNone(token)
        if re.fullmatch(r"/items/\d+/(offer|borrow)", path):
            item_page = client.get(path.rsplit("/", 1)[0]).get_data(as_text=True)
            revision = re.search(r'name="listing_revision" value="(\d+)"', item_page)
            if revision:
                data.setdefault("listing_revision", revision.group(1))
        return client.post(path, data=dict(data, csrf_token=token.group(1)))

    def account(self, username):
        client = self.app.test_client()
        response = self.post(
            client,
            "/register",
            username=username,
            password=DEMO_PASSWORD,
            email=username.lower() + "@example.com",
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, "/profile")
        return client

    def listing(self, client, **changes):
        fields = {
            "name": "Desk lamp",
            "description": "Working lamp",
            "condition": "Used",
            "listing_type": "sale",
            "price": "12.50",
        }
        fields.update(changes)
        return self.post(client, "/items/new", **fields)

    def image_upload(self):
        image_file = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(image_file, "PNG")
        image_file.seek(0)
        return image_file, "lamp.png"

    def propose_loan(self, lender, borrower, item_id=1, **changes):
        self.assertEqual(
            self.post(
                borrower,
                f"/items/{item_id}/contact",
                body="Could I collect this today?",
            ).status_code,
            303,
        )
        thread = self.rows(
            f"SELECT id FROM message_threads WHERE item_id = {item_id} ORDER BY id DESC"
        )[0]["id"]
        self.assertEqual(
            self.post(
                lender,
                f"/messages/{thread}",
                body="Yes, let us agree the return conditions.",
            ).status_code,
            303,
        )
        item = self.rows(f"SELECT * FROM items WHERE id = {item_id}")[0]
        fields = dict(
            start_date=date.today().isoformat(),
            due_date=(date.today() + timedelta(days=3)).isoformat(),
            conditions=item["lending_conditions"]
            or "Keep the item dry and return it clean.",
            collection_details="Meet at the library at midday.",
            listing_revision=str(item["revision"]),
        )
        fields.update(changes)
        response = self.post(borrower, f"/messages/{thread}/proposal", **fields)
        self.assertEqual(response.status_code, 303, response.get_data(as_text=True))
        return self.rows("SELECT * FROM transactions ORDER BY id DESC")[0]

    def collect_loan(self, lender, borrower, transaction_id=1):
        version = str(
            self.rows(
                f"SELECT version FROM loan_agreements WHERE transaction_id = {transaction_id}"
            )[0][0]
        )
        prefix = f"/loans/{transaction_id}"
        self.assertEqual(
            self.post(
                lender, prefix + "/accept", version=version, agree="yes"
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(
                lender, prefix + "/handover", version=version, confirm="yes"
            ).status_code,
            303,
        )
        self.assertEqual(
            self.rows(f"SELECT state FROM transactions WHERE id = {transaction_id}")[0][
                0
            ],
            "pending",
        )
        self.assertEqual(
            self.post(
                borrower, prefix + "/handover", version=version, confirm="yes"
            ).status_code,
            303,
        )

    # Accounts persist across restarts. SQLite rejects a duplicate username.
    def test_saved_account(self):
        self.account("seller")
        (stored,) = self.rows("SELECT password_hash FROM users")
        self.assertNotEqual(stored["password_hash"], DEMO_PASSWORD)

        restarted = create_app(self.config).test_client()
        self.assertEqual(
            self.post(
                restarted, "/login", username="SELLER", password=DEMO_PASSWORD
            ).status_code,
            303,
        )
        self.assertIn("Log out", restarted.get("/").get_data(as_text=True))
        self.assertEqual(
            self.post(
                restarted, "/register", username="Seller", password=DEMO_PASSWORD
            ).status_code,
            400,
        )
        self.assertEqual(self.post(restarted, "/logout").status_code, 303)
        self.assertEqual(restarted.get("/items/new").status_code, 303)

    def test_login_and_form_token_required(self):
        visitor = self.app.test_client()
        self.assertEqual(visitor.get("/items/new").status_code, 303)
        self.assertEqual(
            visitor.post("/register", data={"username": "seller"}).status_code, 400
        )

    # Check server validation independently of the browser's input rules.
    def test_listing_validation_and_filters(self):
        seller = self.account("seller")
        self.assertEqual(self.listing(seller, price="12.345").status_code, 400)
        self.assertEqual(self.listing(seller, name=" ").status_code, 400)
        self.assertEqual(self.listing(seller).status_code, 303)
        self.assertEqual(
            self.listing(
                seller, name="Tool kit", listing_type="loan", price=""
            ).status_code,
            303,
        )
        sales = seller.get("/?type=sale").get_data(as_text=True)
        self.assertIn("£12.50", sales)
        self.assertNotIn("Tool kit", sales)
        self.assertIn("Tool kit", seller.get("/?type=loan").get_data(as_text=True))

    def test_photo_limit_and_content(self):
        seller = self.account("seller")
        too_many = [self.image_upload() for _ in range(11)]
        self.assertEqual(self.listing(seller, photos=too_many).status_code, 400)
        self.assertEqual(
            self.listing(seller, photos=[(BytesIO(b"broken"), "bad.jpg")]).status_code,
            400,
        )
        self.assertEqual(self.rows("SELECT id FROM items"), [])

        ten_photos = [self.image_upload() for _ in range(10)]
        self.assertEqual(self.listing(seller, photos=ten_photos).status_code, 303)
        self.assertEqual(len(self.rows("SELECT position FROM listing_photos")), 10)
        (item,) = self.rows("SELECT id FROM items")
        photo_path = f"/items/{item['id']}/photos/1"
        self.assertEqual(seller.get(photo_path).mimetype, "image/jpeg")
        restarted = create_app(self.config).test_client()
        self.assertEqual(restarted.get(photo_path).status_code, 200)
        self.assertIn("Desk lamp", restarted.get("/").get_data(as_text=True))

    # An accepted counteroffer sets the agreed price and closes competing offers.
    def test_counteroffer_and_sale(self):
        seller = self.account("seller")
        buyer = self.account("buyer")
        other = self.account("other")
        self.assertEqual(self.listing(seller).status_code, 303)
        (item,) = self.rows("SELECT id FROM items")
        listing_url = f"/items/{item['id']}"

        self.assertEqual(
            self.post(buyer, listing_url + "/offer", amount="10.00").status_code, 303
        )
        (first,) = self.rows("SELECT * FROM offers")
        thread = f"{listing_url}/offers/{first['buyer_id']}"
        self.assertEqual(other.get(thread).status_code, 404)
        self.assertIn(thread, seller.get("/offers").get_data(as_text=True))

        response = self.post(
            seller,
            thread,
            decision="counter",
            offer_id=first["id"],
            amount="11.25",
            note="Collection after 5pm",
        )
        self.assertEqual(response.status_code, 303)
        latest = self.rows("SELECT * FROM offers ORDER BY id DESC")[0]
        self.assertEqual(
            self.post(
                buyer, thread, decision="accept", offer_id=first["id"]
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(
                seller, thread, decision="accept", offer_id=latest["id"]
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(other, listing_url + "/offer", amount="10.50").status_code, 303
        )
        self.assertEqual(
            self.post(
                buyer, thread, decision="accept", offer_id=latest["id"]
            ).status_code,
            303,
        )
        self.assertEqual(
            self.rows("SELECT status FROM items")[0]["status"], "available"
        )
        (transaction,) = self.rows("SELECT * FROM transactions")
        self.assertEqual(transaction["state"], "pending")
        self.assertEqual(
            self.post(seller, f"/history/{transaction['id']}/approve").status_code, 303
        )
        self.assertEqual(self.rows("SELECT status FROM items")[0]["status"], "sold")
        (agreed,) = self.rows(
            "SELECT price_pence FROM offers WHERE status = 'accepted'"
        )
        self.assertEqual(agreed["price_pence"], 1125)
        self.assertEqual(
            len(self.rows("SELECT id FROM offers WHERE status = 'closed'")), 1
        )
        self.assertIn("£11.25", buyer.get(thread).get_data(as_text=True))

    def test_decline_keeps_listing_available(self):
        seller = self.account("seller")
        buyer = self.account("buyer")
        self.assertEqual(self.listing(seller).status_code, 303)
        (item,) = self.rows("SELECT id FROM items")
        path = f"/items/{item['id']}"
        self.assertEqual(
            self.post(buyer, path + "/offer", amount="10.00").status_code, 303
        )
        (offer,) = self.rows("SELECT id, buyer_id FROM offers")
        thread = f"{path}/offers/{offer['buyer_id']}"
        self.assertEqual(
            self.post(
                seller, thread, decision="decline", offer_id=offer["id"]
            ).status_code,
            303,
        )
        self.assertEqual(self.rows("SELECT status FROM offers")[0][0], "declined")
        self.assertEqual(self.rows("SELECT status FROM items")[0][0], "available")

    # The borrower who received the item is the account that can return it.
    def test_borrow_and_return(self):
        lender, borrower = self.account("lender"), self.account("borrower")
        self.listing(lender, listing_type="loan", price="")
        response = self.post(borrower, "/items/1/borrow")
        self.assertEqual(response.location, "/items/1/contact")
        self.assertEqual(self.rows("SELECT * FROM transactions"), [])
        self.propose_loan(lender, borrower)
        self.assertEqual(self.post(lender, "/history/1/approve").status_code, 409)
        self.collect_loan(lender, borrower)
        self.assertEqual(self.post(lender, "/items/1/return").status_code, 409)
        self.assertEqual(self.post(borrower, "/items/1/return").status_code, 303)
        self.assertEqual(self.post(lender, "/items/1/return").status_code, 303)
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "completed")
        self.assertEqual(self.rows("SELECT status FROM items")[0][0], "available")

    def test_upgrades_starter_database(self):
        # The starter had an items table before it had accounts or ownership fields.
        database_path = self.config["DATABASE"].with_name("starter.db")
        with closing(sqlite3.connect(database_path)) as db, db:
            db.execute("""
                CREATE TABLE items (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                    condition TEXT NOT NULL, listing_type TEXT NOT NULL, price_pence INTEGER,
                    status TEXT NOT NULL DEFAULT 'available'
                )
                """)
            db.execute("""
                INSERT INTO items (name, description, condition, listing_type, price_pence)
                VALUES ('Old lamp', '', 'Used', 'sale', 750)
                """)

        config = {**self.config, "DATABASE": database_path}
        visitor = create_app(config).test_client()
        page = visitor.get("/items/1").get_data(as_text=True)
        self.assertIn("Old lamp", page)
        self.assertIn("£7.50", page)
        self.assertIn("posted before accounts were added", page)
        self.assertNotIn("Send offer", page)
        create_app(config)

    # Lending conditions must survive validation and be accepted before borrowing.
    def test_lending_conditions_and_acknowledgement(self):
        lender, borrower = self.account("lender"), self.account("borrower")
        conditions = "Return clean and dry. Collect at reception."
        self.assertEqual(
            self.listing(
                lender, listing_type="loan", price="", lending_conditions="a" * 1001
            ).status_code,
            400,
        )
        self.listing(
            lender, listing_type="loan", price="", lending_conditions=conditions
        )
        self.assertIn(conditions, borrower.get("/items/1").get_data(as_text=True))
        self.propose_loan(lender, borrower)
        self.assertEqual(
            self.post(lender, "/loans/1/accept", version="1").status_code, 400
        )
        self.assertEqual(
            self.post(
                borrower, "/loans/1/accept", version="1", agree="yes"
            ).status_code,
            409,
        )
        self.collect_loan(lender, borrower)
        self.assertEqual(
            self.rows("SELECT lending_conditions FROM transactions")[0][0], conditions
        )
        restarted = create_app(self.config)
        self.assertEqual(len(self.rows("SELECT * FROM transactions")), 1)
        self.assertIn(
            conditions, restarted.test_client().get("/items/1").get_data(as_text=True)
        )

    def test_sale_does_not_save_hidden_lending_conditions(self):
        seller = self.account("seller")
        self.assertEqual(
            self.listing(seller, lending_conditions="Only for a loan").status_code, 303
        )
        self.assertEqual(self.rows("SELECT lending_conditions FROM items")[0][0], "")

    # Saved messages need to remain visible to the two accounts after a restart.
    def test_borrower_and_lender_can_exchange_saved_messages(self):
        lender = self.account("lender")
        borrower = self.account("borrower")
        self.listing(lender, listing_type="loan", price="")
        (item,) = self.rows("SELECT id FROM items")
        contact_url = f"/items/{item['id']}/contact"
        self.assertEqual(borrower.get(contact_url).status_code, 200)
        self.assertEqual(
            self.post(
                borrower, contact_url, body="Can I collect tomorrow?"
            ).status_code,
            303,
        )
        (thread,) = self.rows("SELECT id FROM message_threads")
        thread_url = f"/messages/{thread['id']}"
        self.assertEqual(
            self.post(lender, thread_url, body="Yes, after 5pm.").status_code, 303
        )
        # A second form opened before the first message should reuse the same thread.
        self.assertEqual(
            self.post(
                borrower, contact_url, body="Thank you, I will come at 6pm."
            ).status_code,
            303,
        )
        self.assertEqual(len(self.rows("SELECT id FROM message_threads")), 1)
        self.assertEqual(len(self.rows("SELECT id FROM messages")), 3)
        for account in (lender, borrower):
            page = account.get(thread_url).get_data(as_text=True)
            self.assertIn("Can I collect tomorrow?", page)
            self.assertIn("Yes, after 5pm.", page)
            self.assertIn("Thank you, I will come at 6pm.", page)
            self.assertIn(thread_url, account.get("/messages").get_data(as_text=True))

        restarted = create_app(self.config).test_client()
        self.post(restarted, "/login", username="borrower", password=DEMO_PASSWORD)
        self.assertIn(
            "Can I collect tomorrow?", restarted.get(thread_url).get_data(as_text=True)
        )

    def test_other_users_cannot_read_or_reply_to_a_conversation(self):
        lender = self.account("lender")
        borrower = self.account("borrower")
        stranger = self.account("stranger")
        self.listing(lender, listing_type="loan", price="")
        (item,) = self.rows("SELECT id FROM items")
        contact_url = f"/items/{item['id']}/contact"
        self.post(borrower, contact_url, body="Private collection message.")
        (thread,) = self.rows("SELECT id FROM message_threads")
        thread_url = f"/messages/{thread['id']}"

        self.assertEqual(stranger.get(thread_url).status_code, 404)
        self.assertEqual(
            self.post(stranger, thread_url, body="Unwanted reply").status_code, 404
        )
        self.assertNotIn(
            "Private collection message.",
            stranger.get("/messages").get_data(as_text=True),
        )
        self.assertEqual(lender.get(contact_url).status_code, 404)
        self.assertEqual(self.app.test_client().get(thread_url).status_code, 303)
        self.assertEqual(len(self.rows("SELECT id FROM messages")), 1)

    def test_messages_reject_invalid_text_and_escape_markup(self):
        lender = self.account("lender")
        borrower = self.account("borrower")
        self.listing(lender, listing_type="loan", price="")
        (item,) = self.rows("SELECT id FROM items")
        contact_url = f"/items/{item['id']}/contact"

        for body in ("   ", "x" * 1501):
            self.assertEqual(
                self.post(borrower, contact_url, body=body).status_code, 400
            )
        self.assertEqual(self.rows("SELECT id FROM message_threads"), [])

        self.post(borrower, contact_url, body="<script>alert('test')</script>")
        (thread,) = self.rows("SELECT id FROM message_threads")
        thread_url = f"/messages/{thread['id']}"
        page = lender.get(thread_url).get_data(as_text=True)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>alert", page)
        self.assertEqual(self.post(lender, thread_url, body=" ").status_code, 400)
        self.assertEqual(len(self.rows("SELECT id FROM messages")), 1)
        self.assertEqual(
            borrower.post(thread_url, data={"body": "Missing token"}).status_code, 400
        )

    def complete_sale(self):
        """Create a sale through the buyer and seller's normal routes."""
        seller = self.account("seller")
        buyer = self.account("buyer")
        self.listing(seller)
        (item,) = self.rows("SELECT * FROM items")
        path = f"/items/{item['id']}"
        self.assertEqual(
            self.post(buyer, path + "/offer", amount="11.00").status_code, 303
        )
        (offer,) = self.rows("SELECT * FROM offers")
        thread = f"{path}/offers/{offer['buyer_id']}"
        self.assertEqual(
            self.post(
                seller, thread, decision="accept", offer_id=offer["id"]
            ).status_code,
            303,
        )
        (transaction,) = self.rows("SELECT * FROM transactions")
        self.assertEqual(transaction["state"], "completed")
        self.assertEqual(
            self.post(buyer, f"/history/{transaction['id']}/receive").status_code, 303
        )
        return seller, buyer, item, transaction

    def test_owner_confirmed_sale_moves_from_browse_to_history(self):
        seller, buyer, item, transaction = self.complete_sale()
        self.assertNotIn("Desk lamp", buyer.get("/").get_data(as_text=True))
        for participant in (seller, buyer):
            page = participant.get("/history").get_data(as_text=True)
            self.assertIn("Desk lamp", page)
            self.assertIn("£11.00", page)
        self.assertIn("Desk lamp", seller.get("/my/posts").get_data(as_text=True))
        self.assertEqual(
            self.post(seller, f"/history/{transaction['id']}/approve").status_code, 409
        )
        self.assertEqual(len(self.rows("SELECT id FROM transactions")), 1)

    def test_loan_requires_owner_permission_and_competing_requests_close(self):
        lender, borrower, other = (
            self.account("lender"),
            self.account("borrower"),
            self.account("other"),
        )
        self.listing(lender, listing_type="loan", price="")
        self.propose_loan(lender, borrower)
        self.propose_loan(lender, other)
        self.assertEqual(other.get("/loans/1").status_code, 404)
        self.assertEqual(
            self.post(other, "/loans/1/accept", version="1", agree="yes").status_code,
            404,
        )
        self.collect_loan(lender, borrower)
        self.assertEqual(
            [r[0] for r in self.rows("SELECT state FROM transactions ORDER BY id")],
            ["active", "declined"],
        )
        self.assertEqual(
            self.post(
                lender, "/loans/1/handover", version="1", confirm="yes"
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(lender, "/loans/2/accept", version="1", agree="yes").status_code,
            409,
        )

    def test_both_sides_can_rate_once_and_profiles_show_correct_recipient(self):
        seller, buyer, item, transaction = self.complete_sale()
        rating_url = f"/history/{transaction['id']}/rate"
        stranger = self.account("stranger")
        self.assertEqual(stranger.get(rating_url).status_code, 404)
        self.assertEqual(self.post(stranger, rating_url, stars="5").status_code, 404)
        for stars in ("0", "6", "4.5", "wrong"):
            self.assertEqual(self.post(buyer, rating_url, stars=stars).status_code, 400)
        self.assertEqual(
            self.post(
                buyer,
                rating_url,
                stars="3",
                comment="Good collection arrangements.",
                reviewee_id=transaction["member_id"],
            ).status_code,
            303,
        )
        (review,) = self.rows("SELECT * FROM ratings")
        self.assertEqual(review["reviewee_id"], transaction["owner_id"])
        self.assertEqual(self.post(buyer, rating_url, stars="5").status_code, 409)
        self.assertEqual(
            self.post(seller, rating_url, stars="5", comment="On time.").status_code,
            303,
        )
        seller_profile = (
            self.app.test_client()
            .get(f"/profiles/{transaction['owner_id']}")
            .get_data(as_text=True)
        )
        self.assertIn("3.0/5", seller_profile)
        self.assertIn("Good collection arrangements.", seller_profile)
        self.assertIn("Seller review", seller_profile)
        buyer_profile = seller.get(f"/profiles/{transaction['member_id']}").get_data(
            as_text=True
        )
        self.assertIn("5.0/5", buyer_profile)
        self.assertIn("Buyer review", buyer_profile)
        self.assertEqual(len(self.rows("SELECT * FROM ratings")), 2)

    def test_uncompleted_requests_cannot_receive_ratings(self):
        lender, borrower = self.account("lender"), self.account("borrower")
        self.listing(lender, listing_type="loan", price="")
        self.propose_loan(lender, borrower)
        self.assertEqual(borrower.get("/history/1/rate").status_code, 409)
        self.collect_loan(lender, borrower)
        self.assertEqual(borrower.get("/history/1/rate").status_code, 409)
        self.post(borrower, "/loans/1/return", version="1")
        self.post(lender, "/loans/1/return", version="1")
        self.assertEqual(
            self.post(borrower, "/history/1/rate", stars="5").status_code, 303
        )

    def test_profile_description_and_private_history(self):
        seller, buyer, item, transaction = self.complete_sale()
        stranger = self.account("stranger")
        self.assertEqual(
            self.post(
                seller, "/profile/edit", bio="Local student and book lender."
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(seller, "/profile/edit", bio="x" * 501).status_code, 400
        )
        profile = stranger.get(f"/profiles/{transaction['owner_id']}").get_data(
            as_text=True
        )
        self.assertIn("Local student and book lender.", profile)
        self.assertNotIn("My history and requests", profile)
        self.assertNotIn("Desk lamp", stranger.get("/history").get_data(as_text=True))
        self.assertEqual(self.app.test_client().get("/history").status_code, 303)
        restarted = create_app(self.config).test_client()
        self.assertIn(
            "Local student and book lender.",
            restarted.get(f"/profiles/{transaction['owner_id']}").get_data(
                as_text=True
            ),
        )

    def test_owner_can_edit_photos_and_close_stale_proposals(self):
        owner = self.account("owner")
        member = self.account("member")
        stranger = self.account("stranger")
        self.listing(owner, photos=[self.image_upload()])
        (item,) = self.rows("SELECT * FROM items")
        edit_url = f"/items/{item['id']}/edit"
        self.assertEqual(stranger.get(edit_url).status_code, 404)
        fields = {
            "name": "Updated lamp",
            "description": "Includes a cable.",
            "condition": "New",
            "listing_type": "sale",
            "price": "14.00",
            "revision": str(item["revision"]),
        }
        self.post(member, f"/items/{item['id']}/offer", amount="10.00")
        self.assertEqual(
            self.post(
                owner,
                edit_url,
                **fields,
                remove_photos="1",
                photos=[self.image_upload(), self.image_upload()],
            ).status_code,
            303,
        )
        (saved,) = self.rows("SELECT * FROM items")
        self.assertEqual(saved["name"], "Updated lamp")
        self.assertEqual(saved["price_pence"], 1400)
        self.assertEqual(len(self.rows("SELECT * FROM listing_photos")), 2)
        self.assertEqual(self.rows("SELECT status FROM offers")[0][0], "closed")
        self.assertEqual(self.post(owner, edit_url, **fields).status_code, 409)
        self.assertEqual(self.post(stranger, edit_url, **fields).status_code, 404)

    def test_edited_loan_cancels_request_and_stale_form_cannot_request_new_terms(self):
        owner, borrower = self.account("owner"), self.account("borrower")
        self.listing(
            owner, listing_type="loan", price="", lending_conditions="Return Monday."
        )
        self.propose_loan(owner, borrower)
        self.assertEqual(
            self.post(
                owner,
                "/items/1/edit",
                name="Desk lamp",
                description="Working lamp",
                condition="Used",
                listing_type="loan",
                price="",
                lending_conditions="Return Sunday.",
                revision="0",
            ).status_code,
            303,
        )
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "cancelled")
        self.assertEqual(
            self.post(owner, "/loans/1/accept", version="1", agree="yes").status_code,
            409,
        )
        self.assertEqual(
            self.post(
                borrower, "/messages/1/proposal", listing_revision="0"
            ).status_code,
            409,
        )
        self.assertEqual(
            self.rows("SELECT lending_conditions FROM transactions")[0][0],
            "Return Monday.",
        )

    def test_owner_can_withdraw_and_relist(self):
        owner = self.account("owner")
        stranger = self.account("stranger")
        self.listing(owner)
        (item,) = self.rows("SELECT * FROM items")
        visibility_url = f"/items/{item['id']}/visibility"
        self.assertEqual(
            self.post(stranger, visibility_url, action="archive").status_code, 404
        )
        self.assertEqual(
            self.post(owner, visibility_url, action="archive").status_code, 303
        )
        self.assertNotIn("Desk lamp", stranger.get("/").get_data(as_text=True))
        self.assertIn("Desk lamp", owner.get("/my/posts").get_data(as_text=True))
        self.assertEqual(
            self.post(owner, visibility_url, action="restore").status_code, 303
        )
        self.assertIn("Desk lamp", stranger.get("/").get_data(as_text=True))

    def test_legacy_sales_and_active_loans_import_once(self):
        owner = self.account("owner")
        member = self.account("member")
        self.listing(owner)
        self.listing(owner, name="Old camera loan", listing_type="loan", price="")
        with self.app.app_context():
            db = get_db()
            with db:
                db.execute("UPDATE items SET status = 'sold' WHERE id = 1")
                db.execute(
                    "INSERT INTO offers (item_id, buyer_id, proposed_by, price_pence, note, status) "
                    "VALUES (1, 2, 2, 1100, '', 'accepted')"
                )
                db.execute(
                    "UPDATE items SET status = 'borrowed', borrower_id = 2 WHERE id = 2"
                )
        restarted = create_app(self.config)
        create_app(self.config)
        records = self.rows("SELECT * FROM transactions ORDER BY id")
        self.assertEqual([row["state"] for row in records], ["completed", "active"])
        self.assertEqual(len(records), 2)
        self.assertIsNone(records[0]["completed_at"])
        self.assertEqual(restarted.test_client().get("/profiles/1").status_code, 200)
