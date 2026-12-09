"""Functional search checks for the redesigned browse page."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import unittest
from urllib.parse import urlencode

import test_shareloop


class BrowseSearchTests(unittest.TestCase):
    setUp = test_shareloop.ShareLoopTests.setUp
    post = test_shareloop.ShareLoopTests.post
    rows = test_shareloop.ShareLoopTests.rows
    account = test_shareloop.ShareLoopTests.account
    listing = test_shareloop.ShareLoopTests.listing

    def test_search_matches_name_or_description_and_respects_listing_type(self):
        owner = self.account("owner")
        self.listing(owner)
        self.listing(
            owner,
            name="Camera tripod",
            description="Aluminium travel tripod",
            listing_type="loan",
            price="",
        )
        page = owner.get("/?" + urlencode({"q": "LAMP"})).get_data(as_text=True)
        self.assertIn("Desk lamp", page)
        self.assertNotIn("Camera tripod", page)
        page = owner.get("/?" + urlencode({"q": "travel", "type": "loan"})).get_data(
            as_text=True
        )
        self.assertIn("Camera tripod", page)
        self.assertNotIn("Desk lamp", page)
        page = owner.get("/?" + urlencode({"q": "travel", "type": "sale"})).get_data(
            as_text=True
        )
        self.assertNotIn("Camera tripod", page)
        self.assertIn("No matching listings", page)

    def test_search_is_literal_escaped_and_keeps_withdrawn_posts_hidden(self):
        owner = self.account("owner")
        self.listing(owner, name="100% cotton bag")
        self.listing(owner, name="Metal stool")
        page = owner.get("/?" + urlencode({"q": "100%"})).get_data(as_text=True)
        self.assertIn("100% cotton bag", page)
        self.assertNotIn("Metal stool", page)
        page = owner.get("/?" + urlencode({"q": "' OR 1=1 --"})).get_data(as_text=True)
        self.assertNotIn("Metal stool", page)
        self.assertNotIn("100% cotton bag", page)
        page = owner.get("/?" + urlencode({"q": "<script>alert(1)</script>"})).get_data(
            as_text=True
        )
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)
        self.post(owner, "/items/1/visibility", action="archive")
        page = owner.get("/?" + urlencode({"q": "cotton"})).get_data(as_text=True)
        self.assertNotIn("100% cotton bag", page)
