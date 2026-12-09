"""Check immediate account access and safe upgrades from email-code versions."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import time
import unittest
from unittest.mock import patch

from werkzeug.security import check_password_hash

from app import create_app
from database import get_db
import test_shareloop

PASSWORD = test_shareloop.DEMO_PASSWORD


class AccountAccessTests(unittest.TestCase):
    setUp = test_shareloop.ShareLoopTests.setUp
    post = test_shareloop.ShareLoopTests.post
    rows = test_shareloop.ShareLoopTests.rows
    account = test_shareloop.ShareLoopTests.account
    listing = test_shareloop.ShareLoopTests.listing

    def test_registration_never_contacts_mail_and_password_is_hashed(self):
        self.app.config.update(MAIL_BACKEND="smtp", SMTP_HOST="unavailable.example")
        client = self.app.test_client()
        with patch("mailers.smtplib.SMTP", side_effect=OSError("offline")) as smtp:
            response = self.post(
                client,
                "/register",
                username="member",
                email="member@example.com",
                password=PASSWORD,
            )
            smtp.assert_not_called()
        self.assertEqual(response.location, "/profile")
        (user,) = self.rows("SELECT * FROM users")
        self.assertNotEqual(user["password_hash"], PASSWORD)
        self.assertTrue(check_password_hash(user["password_hash"], PASSWORD))
        self.assertEqual(user["email_verified"], 0)
        self.assertEqual(self.rows("SELECT * FROM email_verifications"), [])
        self.assertEqual(self.listing(client).status_code, 303)

    def test_new_account_session_and_posts_survive_restart(self):
        owner = self.account("owner")
        self.listing(owner)
        cookie = owner.get_cookie("session")
        restarted_app = create_app(self.config)
        restarted = restarted_app.test_client()
        restarted.set_cookie("session", cookie.value)
        self.assertEqual(restarted.get("/my/posts").status_code, 200)
        self.assertIn("Desk lamp", restarted.get("/my/posts").get_data(as_text=True))
        self.post(restarted, "/logout")
        self.assertEqual(
            self.post(
                restarted, "/login", username="owner", password=PASSWORD
            ).location,
            "/profile",
        )

    def test_old_pending_cookie_requires_password_instead_of_auto_sign_in(self):
        owner = self.account("owner")
        self.post(owner, "/logout")
        with owner.session_transaction() as saved:
            saved["pending_user_id"] = 1
            saved["pending_session_version"] = 0
            saved["pending_authenticated_at"] = int(time.time())
        self.assertEqual(owner.get("/profile").location, "/login")
        with owner.session_transaction() as saved:
            self.assertNotIn("pending_user_id", saved)
            self.assertNotIn("user_id", saved)
        self.assertEqual(
            self.post(owner, "/login", username="owner", password="wrong").status_code,
            400,
        )
        self.assertEqual(
            self.post(owner, "/login", username="owner", password=PASSWORD).location,
            "/profile",
        )

    def test_old_codes_and_links_are_retired_without_signing_in(self):
        self.account("owner")
        visitor = self.app.test_client()
        for path in (
            "/account/verify",
            "/account/verify/resend",
            "/account/verify/email",
            "/account/verify/" + "x" * 32,
        ):
            self.assertEqual(visitor.get(path).status_code, 410)
            self.assertEqual(
                self.post(visitor, path, code="123456", user_id="1").status_code, 410
            )
        self.assertEqual(visitor.get("/profile").location, "/login")

    def test_legacy_challenges_are_retired_without_marking_emails_verified(self):
        owner = self.account("owner")
        self.listing(owner)
        with self.app.app_context():
            with get_db() as db:
                db.execute(
                    "INSERT INTO account_tokens (token_hash, user_id, purpose, email, session_version, expires_at) VALUES ('old-token', 1, 'verify', 'owner@example.com', 0, ?)",
                    (int(time.time()) + 600,),
                )
                db.execute(
                    "INSERT INTO email_verifications (user_id, challenge_id, email, code_hash, session_version, sent_at, expires_at) VALUES (1, 'old-challenge', 'owner@example.com', 'old-hash', 0, ?, ?)",
                    (int(time.time()), int(time.time()) + 600),
                )
        create_app(self.config)
        self.assertEqual(
            self.rows("SELECT * FROM account_tokens WHERE purpose = 'verify'"), []
        )
        self.assertEqual(self.rows("SELECT * FROM email_verifications"), [])
        self.assertEqual(self.rows("SELECT email_verified FROM users")[0][0], 0)
        self.assertIn("Desk lamp", owner.get("/").get_data(as_text=True))

    def test_anonymous_visitors_still_cannot_open_private_pages_or_post(self):
        visitor = self.app.test_client()
        for path in (
            "/profile",
            "/my/posts",
            "/messages",
            "/offers",
            "/history",
            "/account/security",
            "/items/new",
        ):
            self.assertEqual(visitor.get(path).location, "/login")
        self.assertEqual(self.listing(visitor).location, "/login")
        self.assertEqual(
            visitor.post("/register", data={"username": "test"}).status_code, 400
        )
        self.assertEqual(self.rows("SELECT * FROM users"), [])

    def test_expired_and_revoked_sessions_still_require_login(self):
        owner = self.account("owner")
        with owner.session_transaction() as saved:
            saved["authenticated_at"] = int(time.time()) - 13 * 3600
        self.assertEqual(owner.get("/messages").location, "/login")
        self.post(owner, "/login", username="owner", password=PASSWORD)
        with self.app.app_context():
            with get_db() as db:
                db.execute("UPDATE users SET session_version = session_version + 1")
        self.assertEqual(owner.get("/my/posts").location, "/login")

    def test_profiles_and_registration_do_not_claim_email_verification(self):
        owner = self.account("owner")
        for page in (
            owner.get("/register"),
            owner.get("/profiles/1"),
            owner.get("/account/security"),
        ):
            text = page.get_data(as_text=True).lower()
            for retired in (
                "six-digit",
                "email verified",
                "verify your email",
                "verification code",
            ):
                self.assertNotIn(retired, text)
        self.assertIn(
            "ShareLoop member", owner.get("/profiles/1").get_data(as_text=True)
        )

    def test_disabled_mail_does_not_block_signup_and_explains_recovery(self):
        self.app.config["MAIL_BACKEND"] = "disabled"
        owner = self.account("owner")
        self.assertEqual(owner.get("/my/posts").status_code, 200)
        page = owner.get("/account/forgot-password").get_data(as_text=True)
        self.assertIn("Password recovery email is not set up", page)
        self.assertNotIn('name="email"', page)
        self.assertEqual(
            self.post(
                owner, "/account/forgot-password", email="owner@example.com"
            ).status_code,
            503,
        )
