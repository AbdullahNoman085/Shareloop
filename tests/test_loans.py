"""Exercise negotiation, conflicting reservations, audit records and upgrades."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import re
import sqlite3
import unittest
from datetime import date, timedelta

from app import create_app
from database import get_db
import test_shareloop
import test_security


class LoanTests(unittest.TestCase):
    setUp = test_shareloop.ShareLoopTests.setUp
    rows = test_shareloop.ShareLoopTests.rows
    post = test_shareloop.ShareLoopTests.post
    account = test_shareloop.ShareLoopTests.account
    listing = test_shareloop.ShareLoopTests.listing
    propose_loan = test_shareloop.ShareLoopTests.propose_loan
    collect_loan = test_shareloop.ShareLoopTests.collect_loan
    admin = test_security.SecurityTests.admin

    def people(self):
        lender, borrower = self.account("lender"), self.account("borrower")
        self.listing(lender, listing_type="loan", price="")
        return lender, borrower

    def test_chat_required_and_empty_borrow_never_creates_transaction(self):
        lender, borrower = self.people()
        self.post(borrower, "/items/1/borrow")
        self.assertEqual(self.rows("SELECT * FROM transactions"), [])
        # The browser title must contain text, not duplicated sidebar markup.
        contact_page = borrower.get("/items/1/contact").get_data(as_text=True)
        title = re.search(r"<title>(.*?)</title>", contact_page, re.S).group(1)
        self.assertEqual(title.strip(), "Desk lamp messages | ShareLoop")
        self.post(borrower, "/items/1/contact", body="May I borrow this?")
        self.assertEqual(
            self.post(
                borrower, "/messages/1/proposal", listing_revision="0"
            ).status_code,
            409,
        )
        self.assertEqual(self.rows("SELECT * FROM transactions"), [])

    def test_counterproposal_requires_other_party_and_latest_version(self):
        lender, borrower = self.people()
        self.propose_loan(lender, borrower)
        response = self.post(
            lender,
            "/loans/1/revise",
            version="1",
            start_date=date.today().isoformat(),
            due_date=(date.today() + timedelta(days=2)).isoformat(),
            conditions="Please return the lamp clean and dry.",
            collection_details="Collect from the library.",
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            self.post(lender, "/loans/1/accept", version="2", agree="yes").status_code,
            409,
        )
        self.assertEqual(
            self.post(
                borrower, "/loans/1/accept", version="1", agree="yes"
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(
                borrower, "/loans/1/accept", version="2", agree="yes"
            ).status_code,
            303,
        )
        self.assertEqual(
            len(self.rows("SELECT * FROM loan_events WHERE action = 'Terms proposed'")),
            2,
        )
        self.assertEqual(
            self.post(lender, "/loans/1/revise", version="2").status_code, 409
        )

    def test_exchange_reserves_both_goods_and_survives_restart(self):
        lender, borrower = self.people()
        self.listing(borrower, name="Camera", listing_type="loan", price="")
        self.propose_loan(lender, borrower, exchange_item_id="2")
        self.assertEqual(
            self.post(lender, "/loans/1/accept", version="1", agree="yes").status_code,
            303,
        )
        self.assertEqual(
            self.post(borrower, "/items/2/visibility", action="archive").status_code,
            409,
        )
        self.assertEqual(
            self.post(
                lender, "/loans/1/handover", version="1", confirm="yes"
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(borrower, "/loans/1/cancel", version="1").status_code, 409
        )
        self.assertEqual(
            self.post(
                borrower, "/loans/1/handover", version="1", confirm="yes"
            ).status_code,
            303,
        )
        self.assertEqual(
            [r[0] for r in self.rows("SELECT status FROM items")],
            ["borrowed", "borrowed"],
        )
        create_app(self.config)
        create_app(self.config)
        self.assertEqual(len(self.rows("SELECT * FROM transactions")), 1)
        self.post(borrower, "/loans/1/return", version="1")
        self.post(lender, "/loans/1/return", version="1")
        self.assertEqual(
            [r[0] for r in self.rows("SELECT status FROM items")],
            ["available", "available"],
        )

    def test_someone_elses_exchange_item_is_rejected(self):
        lender, borrower = self.people()
        stranger = self.account("stranger")
        self.listing(stranger, name="Camera", listing_type="loan", price="")
        self.post(borrower, "/items/1/contact", body="Could I borrow this?")
        self.post(lender, "/messages/1", body="Yes, propose your dates.")
        response = self.post(
            borrower,
            "/messages/1/proposal",
            listing_revision="0",
            start_date=date.today().isoformat(),
            due_date=date.today().isoformat(),
            conditions="Return the item clean.",
            collection_details="Meet at the library.",
            exchange_item_id="2",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.rows("SELECT * FROM transactions"), [])

    def test_second_acceptance_cannot_reserve_same_item(self):
        lender, borrower = self.people()
        other = self.account("other")
        self.propose_loan(lender, borrower)
        self.propose_loan(lender, other)
        self.assertEqual(
            self.post(lender, "/loans/1/accept", version="1", agree="yes").status_code,
            303,
        )
        self.assertEqual(
            self.post(lender, "/loans/2/accept", version="1", agree="yes").status_code,
            409,
        )
        self.assertEqual(
            self.post(borrower, "/loans/1/cancel", version="1").status_code, 303
        )
        self.assertEqual(
            self.post(lender, "/loans/2/accept", version="1", agree="yes").status_code,
            303,
        )

    def test_admin_records_access_search_and_issue_resolution(self):
        lender, borrower = self.people()
        admin = self.admin()
        self.propose_loan(lender, borrower)
        for page in ("/loans/1", "/messages/1", "/history"):
            self.assertEqual(borrower.get(page).status_code, 200)
        self.assertEqual(borrower.get("/admin/activity").status_code, 403)
        self.assertEqual(admin.get("/loans/1").status_code, 404)
        self.assertEqual(admin.get("/messages/1").status_code, 404)
        self.assertEqual(
            self.post(
                borrower,
                "/loans/1/issue",
                version="1",
                reason="The collection arrangement needs admin review.",
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(lender, "/loans/1/accept", version="1", agree="yes").status_code,
            409,
        )
        page = admin.get("/admin/activity?q=borrower").get_data(as_text=True)
        self.assertIn("Desk lamp", page)
        self.assertIn("Issue open", page)
        details = admin.get("/admin/activity/1").get_data(as_text=True)
        self.assertIn("borrower@example.com", details)
        self.assertIn("Terms proposed", details)
        self.assertEqual(
            self.post(
                admin,
                "/admin/activity/1/resolve",
                resolution="resume",
                reason="Both members agreed a new collection arrangement.",
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(
                admin,
                "/admin/activity/1/resolve",
                resolution="resume",
                reason="Repeated request after resolution.",
            ).status_code,
            409,
        )
        self.collect_loan(lender, borrower)

    def test_old_pending_loan_is_retained_and_closed_once(self):
        lender, borrower = self.people()
        with self.app.app_context():
            db = get_db()
            with db:
                db.execute(
                    "INSERT INTO transactions (item_id, owner_id, member_id, kind, item_name, item_revision) VALUES (1, 1, 2, 'loan', 'Desk lamp', 0)"
                )
        create_app(self.config)
        create_app(self.config)
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "cancelled")
        self.assertEqual(len(self.rows("SELECT * FROM loan_events")), 1)
        self.propose_loan(lender, borrower)
        self.assertEqual(len(self.rows("SELECT * FROM transactions")), 2)

    def test_event_history_cannot_be_edited_and_forms_require_csrf(self):
        lender, borrower = self.people()
        self.propose_loan(lender, borrower)
        self.assertEqual(
            lender.post(
                "/loans/1/accept", data={"version": "1", "agree": "yes"}
            ).status_code,
            400,
        )
        with self.app.app_context():
            db = get_db()
            for query in (
                "DELETE FROM loan_events",
                "UPDATE loan_events SET detail = 'changed'",
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    with db:
                        db.execute(query)
        self.assertEqual(len(self.rows("SELECT * FROM loan_events")), 1)

    def test_invalid_dates_and_terms_cannot_save(self):
        lender, borrower = self.people()
        self.post(borrower, "/items/1/contact", body="Could I borrow this?")
        self.post(lender, "/messages/1", body="Yes, propose your dates.")
        fields = dict(
            listing_revision="0",
            start_date=date.today().isoformat(),
            due_date=date.today().isoformat(),
            conditions="Return this clean and dry.",
            collection_details="Meet at the library.",
        )
        for changes in (
            {"due_date": "bad-date"},
            {"start_date": "2000-01-01"},
            {"conditions": "short"},
            {"collection_details": "x"},
            {"conditions": "x" * 1001},
        ):
            self.assertEqual(
                self.post(
                    borrower, "/messages/1/proposal", **(fields | changes)
                ).status_code,
                400,
            )
        self.assertEqual(self.rows("SELECT * FROM transactions"), [])

    def test_accepted_terms_and_early_collection_cannot_be_skipped(self):
        lender, borrower = self.people()
        self.propose_loan(
            lender, borrower, start_date=(date.today() + timedelta(days=1)).isoformat()
        )
        self.assertEqual(
            self.post(
                lender, "/loans/1/handover", version="1", confirm="yes"
            ).status_code,
            409,
        )
        self.post(lender, "/loans/1/accept", version="1", agree="yes")
        self.assertEqual(
            self.post(
                borrower, "/loans/1/handover", version="1", confirm="yes"
            ).status_code,
            409,
        )
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "pending")

    def test_removing_exchange_item_preserves_both_participants_access(self):
        lender, borrower = self.people()
        stranger = self.account("stranger")
        admin = self.admin()
        self.listing(borrower, name="Camera", listing_type="loan", price="")
        self.propose_loan(lender, borrower, exchange_item_id="2")
        self.collect_loan(lender, borrower)
        self.post(
            admin,
            "/admin/items/2",
            action="remove",
            reason="Review the camera description while the loan continues.",
        )
        self.assertEqual(lender.get("/items/2").status_code, 200)
        self.assertEqual(borrower.get("/items/2").status_code, 200)
        self.assertEqual(stranger.get("/items/2").status_code, 404)
        self.post(borrower, "/loans/1/return", version="1")
        self.assertEqual(
            self.post(lender, "/loans/1/return", version="1").status_code, 303
        )

    def test_takedown_after_one_collection_confirmation_preserves_agreement(self):
        lender, borrower = self.people()
        admin = self.admin()
        self.propose_loan(lender, borrower)
        self.post(lender, "/loans/1/accept", version="1", agree="yes")
        self.post(lender, "/loans/1/handover", version="1", confirm="yes")
        self.post(
            admin,
            "/admin/items/1",
            action="remove",
            reason="Review the description after a reported handover.",
        )
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "pending")
        self.assertEqual(
            self.post(borrower, "/loans/1/cancel", version="1").status_code, 409
        )
        self.post(
            borrower,
            "/loans/1/issue",
            version="1",
            reason="The handover needs review before cancelling this agreement.",
        )
        self.assertEqual(
            self.post(
                admin,
                "/admin/activity/1/resolve",
                resolution="cancel",
                reason="Checked with both members that their goods are with their owners.",
            ).status_code,
            303,
        )
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "cancelled")
