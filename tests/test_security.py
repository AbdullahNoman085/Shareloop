"""Regression checks for authentication, moderation and trading permissions."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from werkzeug.security import generate_password_hash

from app import create_app
from database import get_db
import test_shareloop

DEMO_PASSWORD = test_shareloop.DEMO_PASSWORD


class SecurityTests(unittest.TestCase):
    # Reuse the browser-form helpers without inheriting and rerunning every test.
    setUp = test_shareloop.ShareLoopTests.setUp
    rows = test_shareloop.ShareLoopTests.rows
    post = test_shareloop.ShareLoopTests.post
    account = test_shareloop.ShareLoopTests.account
    listing = test_shareloop.ShareLoopTests.listing
    image_upload = test_shareloop.ShareLoopTests.image_upload

    propose_loan = test_shareloop.ShareLoopTests.propose_loan
    collect_loan = test_shareloop.ShareLoopTests.collect_loan

    def admin(self):
        result = self.app.test_cli_runner().invoke(
            args=[
                "create-admin",
                "--username",
                "operator",
                "--email",
                "operator@example.com",
            ],
            input=DEMO_PASSWORD + "\n" + DEMO_PASSWORD + "\n",
        )
        self.assertEqual(result.exit_code, 0, result.output)
        client = self.app.test_client()
        self.assertEqual(
            self.post(
                client, "/login", username="operator", password=DEMO_PASSWORD
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(client, "/admin/unlock", password=DEMO_PASSWORD).status_code, 303
        )
        return client

    def test_registration_signs_in_immediately_and_cannot_assign_roles(self):
        client = self.app.test_client()
        self.assertEqual(
            self.post(
                client, "/register", username="new_user", password=DEMO_PASSWORD
            ).status_code,
            400,
        )
        response = self.post(
            client,
            "/register",
            username="new_user",
            password=DEMO_PASSWORD,
            email="new@example.com",
            is_admin="1",
            email_verified="1",
        )
        self.assertEqual(response.location, "/profile")
        (user,) = self.rows("SELECT * FROM users")
        self.assertEqual((user["is_admin"], user["email_verified"]), (0, 0))
        self.assertEqual(self.listing(client).status_code, 303)
        self.assertEqual(client.get("/profiles/1").status_code, 200)
        self.assertEqual(self.app.config["TEST_MAIL"], [])
        with client.session_transaction() as session:
            self.assertEqual(session["user_id"], user["id"])
            self.assertNotIn("pending_user_id", session)

    def test_backup_is_consistent_and_does_not_overwrite_existing_files(self):
        self.account("member")
        destination = self.config["DATABASE"].with_name("saved.backup.db")
        runner = self.app.test_cli_runner()
        result = runner.invoke(args=["backup-db", "--destination", str(destination)])
        self.assertEqual(result.exit_code, 0, result.output)
        with sqlite3.connect(destination) as backup:
            self.assertEqual(
                backup.execute("SELECT username FROM users").fetchone()[0], "member"
            )
            self.assertEqual(
                backup.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
        result = runner.invoke(args=["backup-db", "--destination", str(destination)])
        self.assertNotEqual(result.exit_code, 0)

    def test_duplicate_email_and_weak_passphrases_are_rejected(self):
        self.account("member")
        other = self.app.test_client()
        self.assertEqual(
            self.post(
                other,
                "/register",
                username="different",
                email="MEMBER@example.com",
                password=DEMO_PASSWORD,
            ).status_code,
            400,
        )
        for password in ("short", "password123456789", "aaaaaaaaaaaaaaaaaaaa"):
            self.assertEqual(
                self.post(
                    other,
                    "/register",
                    username="different",
                    email="new@example.com",
                    password=password,
                ).status_code,
                400,
            )
        self.assertEqual(len(self.rows("SELECT id FROM users")), 1)

    def test_password_recovery_is_single_use_and_revokes_old_sessions(self):
        original = self.account("member")
        second = self.app.test_client()
        self.post(second, "/login", username="member", password=DEMO_PASSWORD)
        visitor = self.app.test_client()
        before = len(self.app.config["TEST_MAIL"])
        self.assertEqual(
            self.post(
                visitor, "/account/forgot-password", email="unknown@example.com"
            ).status_code,
            303,
        )
        self.assertEqual(len(self.app.config["TEST_MAIL"]), before)
        self.post(visitor, "/account/forgot-password", email="member@example.com")
        path = urlsplit(self.app.config["TEST_MAIL"][-1]["link"]).path
        self.assertEqual(visitor.get(path).status_code, 200)
        self.assertEqual(original.get("/profile").status_code, 303)
        self.assertEqual(
            self.post(visitor, path, password="a-new-secure-passphrase").status_code,
            303,
        )
        for client in (original, second):
            self.assertEqual(client.get("/profile").location, "/login")
        self.assertEqual(
            self.post(visitor, path, password="another-new-passphrase").status_code, 400
        )
        self.assertEqual(
            self.post(
                visitor, "/login", username="member", password=DEMO_PASSWORD
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                visitor, "/login", username="member", password="a-new-secure-passphrase"
            ).status_code,
            303,
        )

    def test_password_change_requires_current_password_and_revokes_sessions(self):
        owner = self.account("owner")
        second = self.app.test_client()
        self.post(second, "/login", username="owner", password=DEMO_PASSWORD)
        self.assertEqual(
            self.post(
                owner,
                "/account/security",
                action="password",
                password="wrong",
                new_password="new-safe-passphrase-123",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                owner,
                "/account/security",
                action="password",
                password=DEMO_PASSWORD,
                new_password="new-safe-passphrase-123",
            ).status_code,
            303,
        )
        self.assertEqual(second.get("/profile").location, "/login")

    def test_login_limit_persists_and_forwarded_ip_cannot_bypass_it(self):
        self.account("member")
        self.app.config["RATE_LIMITS_ENABLED"] = True
        visitor = self.app.test_client()
        for _ in range(5):
            self.assertEqual(
                self.post(
                    visitor, "/login", username="member", password="wrong"
                ).status_code,
                400,
            )
        page = visitor.get("/login").get_data(as_text=True)
        import re

        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = visitor.post(
            "/login",
            data={"username": "member", "password": DEMO_PASSWORD, "csrf_token": csrf},
            headers={"X-Forwarded-For": "8.8.8.8"},
        )
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)
        restarted = create_app(
            {**self.config, "RATE_LIMITS_ENABLED": True}
        ).test_client()
        self.assertEqual(
            self.post(
                restarted, "/login", username="member", password="wrong"
            ).status_code,
            429,
        )

    def test_registration_limit_cannot_be_bypassed_by_invalid_forms(self):
        self.app.config["RATE_LIMITS_ENABLED"] = True
        client = self.app.test_client()
        for _ in range(5):
            self.assertEqual(
                self.post(client, "/register", username="a").status_code, 400
            )
        self.assertEqual(self.post(client, "/register", username="a").status_code, 429)

    def test_admin_is_explicit_and_reauthentication_expires(self):
        member = self.account("member")
        self.assertEqual(member.get("/admin").status_code, 403)
        with member.session_transaction() as session:
            session["is_admin"] = True
        self.assertEqual(member.get("/admin").status_code, 403)
        admin = self.admin()
        self.assertEqual(admin.get("/admin").status_code, 200)
        with admin.session_transaction() as session:
            session["admin_until"] = int(time.time()) - 1
        self.assertEqual(admin.get("/admin").location, "/admin/unlock")
        self.assertEqual(
            self.post(admin, "/admin/unlock", password="wrong").status_code, 400
        )

    def test_takedown_blocks_relisting_photos_and_requests_and_retains_audit(self):
        owner = self.account("owner")
        borrower = self.account("borrower")
        admin = self.admin()
        self.listing(owner, listing_type="loan", price="", photos=[self.image_upload()])
        self.propose_loan(owner, borrower)
        self.assertEqual(
            self.post(
                borrower,
                "/items/1/report",
                reason="This listing misrepresents the item.",
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(
                borrower, "/items/1/report", reason="A duplicate open report."
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                owner,
                "/admin/items/1",
                action="remove",
                reason="An unauthorised takedown attempt.",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.post(
                admin,
                "/admin/items/1",
                action="remove",
                reason="Misleading item description confirmed.",
            ).status_code,
            303,
        )
        public = self.app.test_client()
        self.assertEqual(public.get("/items/1").status_code, 404)
        self.assertEqual(public.get("/items/1/photos/1").status_code, 404)
        self.assertNotIn("Desk lamp", public.get("/profiles/1").get_data(as_text=True))
        self.assertEqual(owner.get("/items/1").status_code, 200)
        self.assertEqual(owner.get("/items/1/edit").status_code, 403)
        self.assertEqual(
            self.post(owner, "/items/1/visibility", action="restore").status_code, 403
        )
        self.assertEqual(self.post(borrower, "/items/1/borrow").status_code, 409)
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "cancelled")
        self.assertEqual(self.rows("SELECT state FROM reports")[0][0], "resolved")
        self.assertEqual(len(self.rows("SELECT * FROM moderation_log")), 1)
        self.assertEqual(
            self.post(
                admin,
                "/admin/items/1",
                action="restore",
                reason="Owner corrected the supporting details.",
            ).status_code,
            303,
        )
        self.assertIn("Desk lamp", public.get("/").get_data(as_text=True))
        self.assertEqual(len(self.rows("SELECT * FROM moderation_log")), 2)

    def test_removal_preserves_active_loan_and_lender_must_confirm_return(self):
        lender = self.account("lender")
        borrower = self.account("borrower")
        stranger = self.account("stranger")
        admin = self.admin()
        self.listing(lender, listing_type="loan", price="")
        self.propose_loan(lender, borrower)
        self.collect_loan(lender, borrower)
        self.post(
            admin,
            "/admin/items/1",
            action="remove",
            reason="Reviewing the item's safety description.",
        )
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "active")
        self.assertEqual(
            self.post(
                borrower, "/items/1/contact", body="I will return this tomorrow."
            ).status_code,
            303,
        )
        self.assertEqual(stranger.get("/items/1/contact").status_code, 404)
        self.assertEqual(self.post(borrower, "/history/1/return").status_code, 303)
        self.assertEqual(self.rows("SELECT status FROM items")[0][0], "borrowed")
        self.assertEqual(
            self.post(borrower, "/history/1/rate", stars="5").status_code, 409
        )
        self.assertEqual(self.post(stranger, "/history/1/return").status_code, 404)
        self.assertEqual(self.post(lender, "/history/1/return").status_code, 303)
        self.assertEqual(self.rows("SELECT state FROM transactions")[0][0], "completed")
        self.assertEqual(
            self.post(borrower, "/history/1/rate", stars="5").status_code, 303
        )
        self.assertNotIn(
            "Desk lamp", self.app.test_client().get("/").get_data(as_text=True)
        )

    def test_sale_ratings_wait_for_the_actual_buyers_receipt(self):
        seller = self.account("seller")
        buyer = self.account("buyer")
        self.listing(seller)
        self.post(buyer, "/items/1/offer", amount="10")
        self.post(seller, "/items/1/offers/2", decision="accept", offer_id="1")
        self.assertEqual(
            self.post(seller, "/history/1/rate", stars="5").status_code, 409
        )
        self.assertEqual(self.post(seller, "/history/1/receive").status_code, 403)
        self.assertEqual(self.post(buyer, "/history/1/receive").status_code, 303)
        self.assertEqual(self.post(buyer, "/history/1/receive").status_code, 409)
        self.assertEqual(
            self.post(seller, "/history/1/rate", stars="5").status_code, 303
        )

    def test_suspension_revokes_sessions_hides_posts_and_closes_pending_proposals(self):
        owner = self.account("owner")
        buyer = self.account("buyer")
        admin = self.admin()
        self.listing(owner)
        self.post(buyer, "/items/1/offer", amount="10")
        self.assertEqual(
            self.post(
                admin,
                "/admin/users/1",
                action="suspend",
                reason="Reviewing repeated misleading listings.",
            ).status_code,
            303,
        )
        self.assertEqual(owner.get("/profile").location, "/login")
        self.assertNotIn("Desk lamp", buyer.get("/").get_data(as_text=True))
        self.assertEqual(self.rows("SELECT status FROM offers")[0][0], "closed")
        self.assertEqual(
            self.post(
                owner, "/login", username="owner", password=DEMO_PASSWORD
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                admin,
                "/admin/users/3",
                action="suspend",
                reason="Trying to suspend the admin account.",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.post(
                admin,
                "/admin/users/1",
                action="restore",
                reason="Review completed and account restored.",
            ).status_code,
            303,
        )
        self.assertEqual(
            self.post(
                owner, "/login", username="owner", password=DEMO_PASSWORD
            ).status_code,
            303,
        )

    def test_admin_cannot_read_other_peoples_messages_and_actions_need_csrf(self):
        lender = self.account("lender")
        borrower = self.account("borrower")
        admin = self.admin()
        self.listing(lender, listing_type="loan", price="")
        self.post(borrower, "/items/1/contact", body="Private collection arrangements.")
        self.assertEqual(admin.get("/messages/1").status_code, 404)
        self.assertEqual(
            admin.post(
                "/admin/items/1",
                data={"action": "remove", "reason": "No form token supplied."},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                admin, "/admin/items/1", action="remove", reason="short"
            ).status_code,
            400,
        )
        self.assertEqual(self.rows("SELECT is_removed FROM items")[0][0], 0)

    def test_profile_contains_private_navigation_and_main_menu_is_small(self):
        member = self.account("member")
        page = member.get("/profiles/1").get_data(as_text=True)
        for path in (
            "/my/posts",
            "/history",
            "/messages",
            "/offers",
            "/account/security",
        ):
            self.assertIn('href="' + path + '"', page)
        main_menu = page.split('<nav aria-label="Main">')[1].split("</nav>")[0]
        self.assertIn("My profile", main_menu)
        self.assertNotIn('href="/history"', main_menu)
        self.assertNotIn('href="/messages"', main_menu)

    def test_legacy_accounts_keep_passwords_and_sign_in_without_codes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "old.db"
            with sqlite3.connect(path) as db:
                db.execute(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT, bio TEXT DEFAULT '')"
                )
                db.execute(
                    "INSERT INTO users VALUES (1, 'legacy', ?, '')",
                    (generate_password_hash(DEMO_PASSWORD),),
                )
            app = create_app(
                {"TESTING": True, "DATABASE": path, "RATE_LIMITS_ENABLED": False}
            )
            client = app.test_client()
            self.assertEqual(
                self.post(
                    client, "/login", username="legacy", password=DEMO_PASSWORD
                ).location,
                "/profile",
            )
            self.assertEqual(self.listing(client).status_code, 303)
            self.assertEqual(client.get("/profiles/1").status_code, 200)
            self.assertEqual(app.config["TEST_MAIL"], [])

    def test_production_fails_closed_and_sets_headers_and_secure_cookies(self):
        with TemporaryDirectory() as directory:
            config = {
                "DATABASE": Path(directory) / "prod.db",
                "PRIVATE_DIR": Path(directory) / "private",
                "PRODUCTION": True,
                "SECRET_KEY": "a-long-independent-key-for-this-test-123456",
                "PUBLIC_URL": "https://shareloop.example",
                "MAIL_BACKEND": "smtp",
                "SMTP_HOST": "smtp.example.com",
                "SMTP_FROM": "noreply@example.com",
            }
            with self.assertRaises(RuntimeError):
                create_app({**config, "SECRET_KEY": "short"})
            with self.assertRaises(RuntimeError):
                create_app({**config, "MAIL_BACKEND": "file"})
            with self.assertRaises(RuntimeError):
                create_app({**config, "SMTP_TLS": "none"})
            no_mail = create_app(
                {**config, "MAIL_BACKEND": "disabled", "SMTP_HOST": "", "SMTP_FROM": ""}
            )
            self.assertEqual(
                no_mail.test_client()
                .get("/login", base_url="https://shareloop.example")
                .status_code,
                200,
            )
            app = create_app(config)
            client = app.test_client()
            self.assertEqual(
                client.get(
                    "/",
                    base_url="http://shareloop.example",
                    headers={"X-Forwarded-Proto": "https"},
                ).status_code,
                400,
            )
            self.assertEqual(
                client.get("/", base_url="https://evil.example").status_code, 400
            )
            page = client.get("/login", base_url="https://shareloop.example")
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.headers["X-Frame-Options"], "DENY")
            self.assertIn(
                "frame-ancestors 'none'", page.headers["Content-Security-Policy"]
            )
            self.assertIn("max-age=", page.headers["Strict-Transport-Security"])
            self.assertIn("Secure", page.headers["Set-Cookie"])
            self.assertIn("HttpOnly", page.headers["Set-Cookie"])
            self.assertIn("SameSite=Lax", page.headers["Set-Cookie"])
            self.assertEqual(page.headers["Cache-Control"], "no-store")

    def test_local_key_is_persistent_and_runtime_mail_is_not_served(self):
        with TemporaryDirectory() as directory:
            config = {
                "DATABASE": Path(directory) / "data.db",
                "PRIVATE_DIR": Path(directory) / "private",
                "RATE_LIMITS_ENABLED": False,
                "PUBLIC_URL": "",
            }
            app = create_app(config)
            again = create_app(config)
            self.assertEqual(app.secret_key, again.secret_key)
            self.assertEqual(
                app.test_client().get("/instance/secret.key").status_code, 404
            )
            self.assertEqual(
                app.test_client().get("/instance/dev-outbox").status_code, 404
            )
