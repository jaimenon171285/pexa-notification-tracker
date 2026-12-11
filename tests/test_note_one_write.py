"""Offline tests for items 1 and 2 of 11 Dec 2026 (Jai: "lets do 1-4").

1. A note's words and colour go to Graph in ONE request; a colour Graph refuses
   is not swallowed: the cell is reported `unpainted`, the answer is a 503, and
   Apollo's retry finds the words and only paints.
2. A note reads only the tab(s) its matter is on (column A of every weekly tab,
   one request, kept two minutes). Matter numbers are invented.

Run from the repo root:  python -m unittest discover -s tests -v
"""
import os
import unittest
from unittest import mock

import test_sheet_guard as G
import graph_client as GC

tracker = G.tracker
A, B = "5 October - 9 October", "12 October - 16 October"
NOTE = "Adj served on O/S 07/10/2026 by Thomas (From apollo)"


def install(tabs):
    fake = G.FakeGraph(tabs)
    tracker.graph_client = fake
    return fake


def two_tabs():
    return {A: G.build_tab([{"colA": "90201 purchase"}, {"colA": "90202 sale"}]),
            B: G.build_tab([{"colA": "90203 purchase"}, {"colA": "902011 sale"}])}


class OnlyTheMattersTab(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"SHAREPOINT_EXCEL_URL": "https://example.test/x"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_only_the_tab_with_the_row_is_read(self):
        fake = install(two_tabs())
        fake.reads = []
        real = fake.get_excel_used_range_with_formulas
        fake.get_excel_used_range_with_formulas = lambda d, i, n, r1c1=False: (fake.reads.append(n), real(d, i, n, r1c1))[1]
        out = tracker._push_sheet_note("90203", NOTE, kind="adjustments")
        self.assertTrue(out["success"])
        self.assertEqual(fake.reads, [B])

    def test_a_longer_number_is_not_this_matter(self):
        fake = install(two_tabs())
        out = tracker._push_sheet_note("90201", NOTE, kind="adjustments")
        self.assertEqual([u.split("!")[0] for u in out["updated"]], [A])   # not 902011 on the other tab

    def test_the_list_is_kept_between_notes_and_a_failed_read_means_every_tab(self):
        fake = install(two_tabs())
        tracker._push_sheet_note("90201", NOTE, kind="adjustments")
        tracker._push_sheet_note("90202", NOTE, kind="adjustments")
        self.assertEqual(fake.column_a_reads, 1)
        fake = install(two_tabs())
        fake.get_column_a = mock.Mock(side_effect=RuntimeError("graph 503"))
        self.assertTrue(tracker._push_sheet_note("90203", NOTE, kind="adjustments")["success"])


class ColourOwed(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"SHAREPOINT_EXCEL_URL": "https://example.test/x", "APOLLO_NOTE_TOKEN": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_words_in_without_colour_is_a_503_and_the_retry_only_paints(self):
        fake = install(two_tabs())
        write = fake.update_excel_cell

        def no_colour(d, i, name, cell, value, fill=None, font=None):
            write(d, i, name, cell, value)                      # the words land
            raise GC.ColourNotSet("throttled")
        fake.update_excel_cell = no_colour
        c = tracker.app.test_client()
        r = c.post("/api/adj-note", json={"matterNumber": "90201", "note": NOTE, "kind": "adjustments"})
        d = r.get_json()
        self.assertEqual((r.status_code, d["success"], d["code"], len(d["unpainted"]), len(d["updated"])), (503, False, "colour_not_set", 1, 1))
        fake.update_excel_cell = write
        r = c.post("/api/adj-note", json={"matterNumber": "90201", "note": NOTE, "kind": "adjustments"})
        d = r.get_json()
        self.assertEqual((r.status_code, len(d["already"]), len(d["repainted"]), d["unpainted"]), (200, 1, 1, []))
        cell = d["already"][0].split("!")[1]
        self.assertEqual(fake.tabs[A].fill[cell], "#ADD8E6")
        self.assertEqual(str(fake.tabs[A].values[1][tracker._col_index(cell.rstrip("0123456789"))]).count(NOTE), 1)


class OneRequest(unittest.TestCase):
    """GraphClient.update_excel_cell against a fake $batch."""

    def client(self, answers):
        g = GC.GraphClient.__new__(GC.GraphClient)
        self.sent = []

        def batch(reqs):
            self.sent.append([r["id"] for r in reqs])
            return answers.pop(0)
        g._batch = batch
        return g

    def ok(self, *ids):
        return {i: {"id": i, "status": 200} for i in ids}

    def test_words_fill_and_font_go_together(self):
        g = self.client([self.ok("value", "wrap", "fill", "font")])
        g.update_excel_cell("d", "i", "Tab", "F2", "x", fill="#ADD8E6", font="#000000")
        self.assertEqual(self.sent, [["value", "wrap", "fill", "font"]])

    def test_a_throttled_colour_is_sent_again_alone(self):
        first = self.ok("value", "wrap", "font")
        first["fill"] = {"id": "fill", "status": 429}
        g = self.client([first, self.ok("fill")])
        with mock.patch("time.sleep"):
            g.update_excel_cell("d", "i", "Tab", "F2", "x", fill="#ADD8E6")
        self.assertEqual(self.sent, [["value", "wrap", "fill", "font"], ["fill"]])

    def test_a_colour_that_never_lands_raises_colour_not_set_and_words_not_landing_raises_plain(self):
        bad = lambda: dict(self.ok("value", "wrap", "font"), fill={"id": "fill", "status": 429})
        g = self.client([bad(), {"fill": {"id": "fill", "status": 429}}, {"fill": {"id": "fill", "status": 429}}, {"fill": {"id": "fill", "status": 429}}])
        with mock.patch("time.sleep"), self.assertRaises(GC.ColourNotSet):
            g.update_excel_cell("d", "i", "Tab", "F2", "x", fill="#ADD8E6")
        g = self.client([{"value": {"id": "value", "status": 400}}])
        with self.assertRaises(RuntimeError) as cm:
            g.update_excel_cell("d", "i", "Tab", "F2", "x", fill="#ADD8E6")
        self.assertNotIsInstance(cm.exception, GC.ColourNotSet)

    def test_no_fill_means_no_colour_request(self):
        g = self.client([self.ok("value", "wrap")])
        g.update_excel_cell("d", "i", "Tab", "F2", "x")
        self.assertEqual(self.sent, [["value", "wrap"]])


if __name__ == "__main__":
    unittest.main()
