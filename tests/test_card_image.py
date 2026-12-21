"""A card picture: stored by the flow, read by every surface, linked in text.

The Terminal renders a card image from the flow's media directory and the
Desktop inlines it, but before this path existed nothing could *put* a picture
on a card. These tests own that contract: one validated local file in, one
stored name out, and a card without a picture that behaves exactly as before.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import mono_flow_core as core  # noqa: E402

CLI = ROOT / "lib" / "mono_flow_cli.py"

# The Terminal's own name pattern (backend/flow.py): uuid prefix, safe stem and
# one of four suffixes. A name outside it is an image the Terminal will not serve.
TERMINAL_IMAGE_NAME = re.compile(r"^[0-9a-f]{8}-[a-z0-9-]{1,60}\.(?:png|jpg|jpeg|webp)$")

# A real 1x1 PNG, so the signature check sees actual image bytes.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

QUESTION = "Do the Studio B headphones work as the fourth image of article 1, or should the image go?"
CONTEXT = (
    "The image list asked for a pair of studio headphones in Studio A. The image in the "
    "document is a pair of studio headphones in Studio B, with a correct caption."
)


class CardImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONO_FLOW_ROOT"] = str(root)
        os.environ["MONO_FLOW_DB"] = str(root / "flow.db")
        os.environ["HERMES_SESSION_PROFILE"] = ""
        os.environ["HERMES_SESSION_ID"] = ""
        os.environ["HERMES_SESSION_SOURCE"] = "script"
        self.media = root / "media"
        self.source = root / "Image-03.png"
        self.source.write_bytes(PNG_1X1)

    def tearDown(self):
        self.tmp.cleanup()
        for key in (
            "MONO_FLOW_ROOT",
            "MONO_FLOW_DB",
            "HERMES_SESSION_PROFILE",
            "HERMES_SESSION_ID",
            "HERMES_SESSION_SOURCE",
        ):
            os.environ.pop(key, None)

    def post(self, **extra):
        payload = {
            "question": QUESTION,
            "context": CONTEXT,
            "options": [{"label": "Keep"}, {"label": "Remove"}],
            "recommended": "Keep",
            "recommendation_reason": "The caption already says Studio B.",
            "agent": "agent",
            "source": "test",
        }
        payload.update(extra)
        card, _ = core.create_card(payload)
        return card

    # -- a card without a picture is untouched -----------------------------

    def test_card_without_image_keeps_todays_shape(self):
        card = self.post()
        self.assertEqual(card["image_path"], "")
        self.assertEqual(card["image_alt"], "")
        self.assertEqual(card["image_src"], "")
        self.assertEqual(card["image_link"], "")
        self.assertFalse(self.media.exists(), "no media directory is created for a card without a picture")
        self.assertNotIn("image", core.get_card(card["id"]).get("image_link"))

    def test_text_renderer_prints_no_image_line_without_a_picture(self):
        card = self.post()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sys.argv = ["mono-flow", "get", card["id"]]
            from mono_flow_cli import _print_card

            _print_card(card, False)
        self.assertNotIn("image:", out.getvalue())

    # -- the picture goes in ------------------------------------------------

    def test_store_image_copies_into_media_with_a_terminal_name(self):
        stored = core.store_image(self.source, "Studio B headphones", "https://example.test/Image-03.jpg")
        name = stored["image_path"]
        self.assertRegex(name, TERMINAL_IMAGE_NAME)
        self.assertTrue(self.source.exists(), "the original file is never moved or changed")
        copy = self.media / name
        self.assertEqual(copy.read_bytes(), PNG_1X1)
        self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.media.stat().st_mode & 0o777, 0o700)
        self.assertEqual(stored["image_alt"], "Studio B headphones")
        self.assertEqual(stored["image_source"], "https://example.test/Image-03.jpg")

    def test_create_card_with_image_exposes_src_and_link(self):
        stored = core.store_image(self.source, "Headphones in Studio B", "https://example.test/x.jpg")
        card = self.post(**stored)
        self.assertRegex(card["image_path"], TERMINAL_IMAGE_NAME)
        self.assertTrue(card["image_src"].startswith("data:image/png;base64,"))
        self.assertEqual(card["image_link"], "https://example.test/x.jpg")
        self.assertEqual(core.get_card(card["id"])["image_src"], card["image_src"])

        # The stored name is what the Terminal resolves; it must exist as a file.
        self.assertTrue((self.media / card["image_path"]).is_file())

    def test_link_falls_back_to_the_local_path(self):
        stored = core.store_image(self.source, "")
        card = self.post(**stored)
        self.assertEqual(card["image_link"], str(self.media / card["image_path"]))

    def test_attach_replaces_and_removes_the_old_copy(self):
        card = self.post()
        first = core.attach_image(card["id"], self.source, "first")
        old = self.media / first["image_path"]
        self.assertTrue(old.is_file())
        second = core.attach_image(card["id"], self.source, "second")
        self.assertNotEqual(first["image_path"], second["image_path"])
        self.assertFalse(old.exists(), "replaced copies do not accumulate")
        self.assertTrue((self.media / second["image_path"]).is_file())
        self.assertEqual(second["image_alt"], "second")

    def test_attach_leaves_an_event(self):
        card = self.post()
        attached = core.attach_image(card["id"], self.source, "image")
        conn = core.connect()
        try:
            kinds = [row[0] for row in conn.execute("SELECT kind FROM card_events WHERE card_id = ?", (card["id"],))]
        finally:
            conn.close()
        self.assertIn("image", kinds)

    def test_clear_image_removes_the_file_and_the_fields(self):
        card = self.post()
        attached = core.attach_image(card["id"], self.source, "image")
        cleared = core.clear_image(card["id"])
        self.assertEqual(cleared["image_path"], "")
        self.assertEqual(cleared["image_src"], "")
        self.assertEqual(cleared["image_link"], "")
        self.assertFalse((self.media / attached["image_path"]).exists())

    def test_answered_card_refuses_a_new_picture(self):
        card = self.post()
        core.answer_card(card["id"], text="show the image")
        with self.assertRaises(core.ValidationError):
            core.attach_image(card["id"], self.source, "image")

    # -- what is refused ----------------------------------------------------

    def test_missing_file_is_refused(self):
        with self.assertRaises(core.ValidationError):
            core.validate_image(Path(self.tmp.name) / "does-not-exist.png")

    def test_directory_is_refused(self):
        folder = Path(self.tmp.name) / "folder.png"
        folder.mkdir()
        with self.assertRaises(core.ValidationError):
            core.validate_image(folder)

    def test_symlink_is_refused(self):
        link = Path(self.tmp.name) / "link.png"
        link.symlink_to(self.source)
        with self.assertRaises(core.ValidationError):
            core.validate_image(link)

    def test_text_named_as_png_is_refused(self):
        fake = Path(self.tmp.name) / "fake.png"
        fake.write_text("this is not an image")
        with self.assertRaises(core.ValidationError):
            core.validate_image(fake)

    def test_unsupported_suffix_is_refused(self):
        gif = Path(self.tmp.name) / "image.gif"
        gif.write_bytes(b"GIF89a" + b"0" * 32)
        with self.assertRaises(core.ValidationError):
            core.validate_image(gif)

    def test_oversize_image_is_refused(self):
        big = Path(self.tmp.name) / "big.png"
        big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * core.MAX_IMAGE_BYTES)
        with self.assertRaises(core.ValidationError):
            core.validate_image(big)

    def test_refused_image_leaves_no_card_and_no_copy(self):
        bad = Path(self.tmp.name) / "fake.png"
        bad.write_text("not an image")
        env = dict(os.environ)
        env["MONO_FLOW_ROOT"] = self.tmp.name
        env["MONO_FLOW_DB"] = str(Path(self.tmp.name) / "flow.db")
        env["HERMES_SESSION_ID"] = ""
        result = subprocess.run(
            [
                sys.executable,
                str(CLI),
                "post",
                "--question",
                QUESTION,
                "--context",
                CONTEXT,
                "--option",
                "Keep",
                "--option",
                "Remove",
                "--recommend",
                "Keep",
                "--why",
                "The caption already says Studio B.",
                "--image",
                str(bad),
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not the type its name claims", result.stderr + result.stdout)
        conn = core.connect()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 0)
        finally:
            conn.close()
        self.assertFalse(self.media.exists() and any(self.media.iterdir()))

    # -- the CLI path actually runs ----------------------------------------

    def test_cli_post_attaches_a_picture_and_get_prints_the_link(self):
        env = dict(os.environ)
        env["MONO_FLOW_ROOT"] = self.tmp.name
        env["MONO_FLOW_DB"] = str(Path(self.tmp.name) / "flow.db")
        env["HERMES_SESSION_ID"] = ""
        result = subprocess.run(
            [
                sys.executable,
                str(CLI),
                "post",
                "--question",
                QUESTION,
                "--context",
                CONTEXT,
                "--option",
                "Keep",
                "--option",
                "Remove",
                "--recommend",
                "Keep",
                "--why",
                "The caption already says Studio B.",
                "--image",
                str(self.source),
                "--image-alt",
                "Studio B headphones",
                "--image-source",
                "https://example.com/image.jpg",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        card = json.loads(result.stdout)["card"]
        self.assertEqual(card["image_alt"], "Studio B headphones")
        self.assertEqual(card["image_link"], "https://example.com/image.jpg")
        self.assertTrue((self.media / card["image_path"]).is_file())

        shown = subprocess.run(
            [sys.executable, str(CLI), "get", card["id"]],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertIn("image: https://example.com/image.jpg", shown.stdout)

    def test_cli_post_without_image_prints_no_image_line(self):
        env = dict(os.environ)
        env["MONO_FLOW_ROOT"] = self.tmp.name
        env["MONO_FLOW_DB"] = str(Path(self.tmp.name) / "flow.db")
        env["HERMES_SESSION_ID"] = ""
        result = subprocess.run(
            [
                sys.executable,
                str(CLI),
                "post",
                "--question",
                QUESTION,
                "--context",
                CONTEXT,
                "--option",
                "Keep",
                "--option",
                "Remove",
                "--recommend",
                "Keep",
                "--why",
                "The caption already says Studio B.",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertNotIn("image:", result.stdout)
        self.assertFalse(self.media.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
