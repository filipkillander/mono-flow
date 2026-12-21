from __future__ import annotations

import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "mobile" / "index.html"


class MobileCardBackgroundTest(unittest.TestCase):
    """The phone page must render the card's background text as structure.

    A card can carry a reviewed summary in `context`. The page rendered only
    question, why and options, so a card with 800 characters of background
    looked like a bare question on the phone and the reader had to guess what
    it referred to. Once it rendered the field, it did so as one pre-wrapped
    block, so a background with five `- ` lines read as a wall of text. The
    page now parses the field into paragraphs and real lists, and collapses
    the tail behind its own summary.
    """

    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_both_open_and_answered_cards_render_structured_context(self):
        # One hook in the open card branch, one in the answered branch.
        self.assertEqual(self.html.count("${card.context ? briefHtml(card.context) : ''}"), 2)
        self.assertEqual(self.html.count("card.context ?"), 2)
        self.assertNotIn('`<div class="brief">${esc(card.context)}</div>`', self.html)

    def test_parser_reads_bullets_numbered_lists_and_lead_ins(self):
        for needle in (
            "function briefBlocks(text)",
            "const BULLET_LINE = /^\\s*[-–—•*]\\s+(\\S.*)$/",
            "const ORDERED_LINE = /^\\s*(\\d{1,2})[.)]\\s+(\\S.*)$/",
            "line.length <= 90 && line.endsWith(':') ? 'lead' : 'p'",
        ):
            self.assertIn(needle, self.html)

    def test_long_background_is_collapsed_not_dumped(self):
        self.assertIn("function briefPreview(blocks)", self.html)
        self.assertIn("const BRIEF_PREVIEW_CHARS = 320", self.html)
        self.assertIn('<details class="more"><summary>Show full background</summary>', self.html)

    def test_brief_style_spaces_lists(self):
        block = re.search(r"\.brief \{[^}]*\}", self.html)
        self.assertIsNotNone(block, "missing .brief style")
        assert block is not None
        self.assertNotIn("pre-wrap", block.group(0))
        self.assertRegex(self.html, r"\.brief ul, \.brief ol \{[^}]*padding-left")
        self.assertRegex(self.html, r"\.brief li \{[^}]*margin-top")

    def test_first_list_is_never_hidden_by_the_preview_budget(self):
        self.assertIn("let listShown = false;", self.html)
        self.assertIn("const firstList = Boolean(block.items) && !listShown;", self.html)
        self.assertIn("if (!first && !afterLead && !firstList && used + size > BRIEF_PREVIEW_CHARS) break;", self.html)

    def test_question_detail_and_notice_body_use_the_block_renderer(self):
        self.assertIn("const blocksHtml = (text) => briefBlocks(text).map(briefBlockHtml).join('');", self.html)
        self.assertEqual(self.html.count('<div class="q rich">${blocksHtml(card.question)}</div>'), 2)
        self.assertEqual(self.html.count('<div class="q rich">${blocksHtml(notice.title)}</div>'), 1)
        self.assertIn("${notice.body ? `<div class=\"brief\">${blocksHtml(notice.body)}</div>` : ''}", self.html)
        self.assertIn('detail: String(opt.detail || \'\')', self.html)
        self.assertIn('<span class="detail rich">${blocksHtml(opt.detail)}</span>', self.html)
        self.assertIn(".opt .detail { color: var(--muted);", self.html)


if __name__ == "__main__":
    unittest.main()
