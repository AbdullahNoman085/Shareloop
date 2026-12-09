"""Use realistic upload payloads, including photos larger than the old limits."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

from html.parser import HTMLParser
from io import BytesIO
import random
import unittest
from unittest.mock import patch

from PIL import Image

import test_shareloop


class PhotoUploadTests(unittest.TestCase):
    setUp = test_shareloop.ShareLoopTests.setUp
    post = test_shareloop.ShareLoopTests.post
    rows = test_shareloop.ShareLoopTests.rows
    account = test_shareloop.ShareLoopTests.account
    listing = test_shareloop.ShareLoopTests.listing
    image_upload = test_shareloop.ShareLoopTests.image_upload

    def test_zero_to_ten_photos_are_optional_and_tiny_files_are_valid(self):
        owner = self.account("owner")
        for count in (0, 1, 2, 9, 10):
            with self.subTest(count=count):
                response = self.listing(
                    owner,
                    name=f"Item with {count} photos",
                    photos=[self.image_upload() for _ in range(count)],
                )
                self.assertEqual(response.status_code, 303)
                newest = self.rows("SELECT id FROM items ORDER BY id DESC LIMIT 1")[0][
                    "id"
                ]
                self.assertEqual(
                    len(
                        self.rows(
                            f"SELECT position FROM listing_photos WHERE item_id = {newest}"
                        )
                    ),
                    count,
                )
        page = owner.get("/items/new").get_data(as_text=True)
        self.assertIn("0–10", page)
        self.assertNotIn("4 MB", page)

        class FileInputs(HTMLParser):
            fields = []

            def handle_starttag(self, tag, attrs):
                values = dict(attrs)
                if tag == "input" and values.get("type") == "file":
                    self.fields.append(values)

        parser = FileInputs()
        parser.feed(page)
        self.assertEqual(len(parser.fields), 1)
        self.assertNotIn("required", parser.fields[0])

    def test_normal_camera_photo_is_not_rejected_by_multipart_buffer_size(self):
        owner = self.account("owner")
        stream = BytesIO()
        Image.frombytes(
            "RGB", (768, 768), random.Random(5).randbytes(768 * 768 * 3)
        ).save(stream, format="JPEG", quality=90)
        self.assertGreater(stream.tell(), 64 * 1024)
        self.assertLess(stream.tell(), 4 * 1024 * 1024)
        stream.seek(0)
        response = self.listing(owner, photos=[(stream, "ordinary.jpg")])
        self.assertEqual(response.status_code, 303)
        saved = owner.get("/items/1/photos/1")
        self.assertEqual(saved.mimetype, "image/jpeg")
        with Image.open(BytesIO(saved.data)) as image:
            self.assertEqual(image.size, (768, 768))

    def test_large_photos_and_batch_above_old_42mb_limit_are_resized(self):
        owner = self.account("owner")
        stream = BytesIO()
        Image.frombytes(
            "RGB", (2000, 1000), random.Random(7).randbytes(2000 * 1000 * 3)
        ).save(stream, format="PNG", compress_level=0)
        data = stream.getvalue()
        self.assertGreater(len(data), 4 * 1024 * 1024)
        self.assertGreater(len(data) * 8, 42 * 1024 * 1024)
        response = self.listing(
            owner, photos=[(BytesIO(data), f"camera-{i}.png") for i in range(8)]
        )
        self.assertEqual(response.status_code, 303)
        photos = self.rows("SELECT jpeg FROM listing_photos")
        self.assertEqual(len(photos), 8)
        for photo in photos:
            self.assertLess(len(photo["jpeg"]), len(data))
            with Image.open(BytesIO(photo["jpeg"])) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertLessEqual(max(image.size), 1600)

    def test_edits_enforce_ten_total_and_allow_removing_every_photo(self):
        owner = self.account("owner")
        self.assertEqual(
            self.listing(
                owner, photos=[self.image_upload() for _ in range(10)]
            ).status_code,
            303,
        )
        fields = dict(
            name="Desk lamp",
            description="Working lamp",
            condition="Used",
            listing_type="sale",
            price="12.50",
            revision="0",
        )
        response = self.post(
            owner, "/items/1/edit", **fields, photos=[self.image_upload()]
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("up to 10 photos in total", response.get_data(as_text=True))
        self.assertEqual(len(self.rows("SELECT position FROM listing_photos")), 10)
        self.assertEqual(
            self.post(
                owner,
                "/items/1/edit",
                **fields,
                remove_photos=[str(i) for i in range(1, 11)],
            ).status_code,
            303,
        )
        self.assertEqual(self.rows("SELECT position FROM listing_photos"), [])

    def test_unsafe_decoding_still_fails_without_misleading_size_requirements(self):
        owner = self.account("owner")
        with patch("PIL.Image.MAX_IMAGE_PIXELS", 40):
            response = self.listing(owner, photos=[self.image_upload()])
        self.assertEqual(response.status_code, 400)
        self.assertIn("could not be read safely", response.get_data(as_text=True))
        self.assertNotIn("4 MB", response.get_data(as_text=True))
        self.assertEqual(self.rows("SELECT id FROM items"), [])
        self.assertEqual(
            self.listing(owner, photos=[self.image_upload()]).status_code, 303
        )

    def test_oversized_text_fields_keep_a_separate_memory_guard(self):
        owner = self.account("owner")
        response = self.listing(
            owner, description="x" * (600 * 1024), photos=[self.image_upload()]
        )
        self.assertEqual(response.status_code, 413)
        self.assertIn("server limit", response.get_data(as_text=True))
        self.assertNotIn("4 MB", response.get_data(as_text=True))
        self.assertEqual(self.rows("SELECT id FROM items"), [])
