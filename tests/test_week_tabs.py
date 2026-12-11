"""Offline tests for field-map FIX 5 and FIX 8 and late notes (2026-10-01).

  - Apollo writes ONLY to weekly tabs: a tab whose whole name is a week's date
    range. Never 'PEXA CHECK …', Import, TTB, Master Data, invoices, MWSD, a copy
    like '5 Oct - 9 Oct (2)', or whatever helper tab the next monthly file adds.
    This replaced the hand-kept skip list in the note write, both syncs, peek,
    sheet-headers and the recolour endpoint.
  - /api/week-matters: the matter numbers on each weekly tab (Apollo's replay
    tool asks it which matters a late note can land on).
  - late=True: a late note goes UNDER the cell's text and the cell keeps its
    colour (an empty cell is written and painted as usual).
  - FIX 8: SHAREPOINT_ITEM_ID + SHAREPOINT_DRIVE_ID are enough on their own —
    an empty SHAREPOINT_EXCEL_URL no longer switches everything off.
  - a note already in its cell is never written twice (a retry after a 502
    that had landed, two queue runs at once) and counts as success;
    /api/week-matters gives each tab's last day (`end`).

No network, no workbook: the in-memory FakeGraph from test_sheet_guard, which
records every write; this one also records every tab it READS. Matter numbers
are invented.

Run from the repo root:  python -m unittest discover -s tests -v
"""
import os
import unittest
from datetime import datetime
from unittest import mock

import test_sheet_guard as G   # sets the offline environment and imports app

tracker = G.tracker

# The October 2026 file's real tab names, plus the kinds of helper tab a skip
# list never knew about.
OCTOBER_TABS = ["MWSD", "Master Data", "28 September - 2 October", "PEXA CHECK 28September-2October",
                "5 October - 9 October", "PEXA CHECK 5October-9October", "12 October - 16 October",
                "PEXA CHECK 12October-16October", "invoices", "TTB", "Import"]


class ReadLoggingGraph(G.FakeGraph):
    """FakeGraph that also records which tabs were read, and reads a range."""

    def __init__(self, tabs):
        super().__init__(tabs)
        self.reads = []

    def get_excel_used_range(self, d, i, name):
        self.reads.append(name)
        return super().get_excel_used_range(d, i, name)

    def get_excel_used_range_with_formulas(self, d, i, name, r1c1=False):
        self.reads.append(name)
        return super().get_excel_used_range_with_formulas(d, i, name, r1c1)

    def get_excel_range(self, d, i, name, addr):
        self.reads.append(name)
        assert addr == "A1:A600", addr
        return [[r[0]] for r in self.tabs[name].values]


def install(tabs):
    fake = ReadLoggingGraph(tabs)
    tracker.graph_client = fake
    return fake


def tab(*rows):
    return G.build_tab(list(rows))


class IsWeekTab(unittest.TestCase):
    def test_week_names_are_weekly_tabs(self):
        for name in ("28 September - 2 October", "5 October - 9 October", "12 October - 16 October",
                     "5-9 Oct", "28 Sep-2 Oct", " 5 Oct - 9 Oct ", "28 Sept - 2 Oct", "29 June - 3 July",
                     "5 Oct - 9 Oct", "5 October - 9 October 2026", "28 SEPTEMBER - 2 OCTOBER"):
            self.assertTrue(tracker._is_week_tab(name), name)

    def test_everything_else_is_not(self):
        for name in ("PEXA CHECK 28September-2October", "PEXA CHECK 5 October - 9 October",
                     "pexa check 5-9 Oct", "TTB", "TTB (2)", "Import", "Master Data", "MWSD", "invoices",
                     "Physicals", "Sheet1", "Sheet2", "5 October - 9 October (2)", "Physicals 5-9 Oct",
                     "TTB 5-9 Oct", "5 Octopus - 9 Octopus", "5 - 9", "", None, "Notes"):
            self.assertFalse(tracker._is_week_tab(name), name)

    def test_the_october_file(self):
        self.assertEqual(tracker._week_tabs(OCTOBER_TABS),
                         ["28 September - 2 October", "5 October - 9 October", "12 October - 16 October"])

    def test_the_skip_list_is_gone(self):
        self.assertFalse(hasattr(tracker, "_PUSH_SKIP_SHEETS"))
        with open(os.path.join(G.ROOT, "app.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("skip_sheets", src)
        self.assertNotIn('"ttb (2)"', src)


def workbook_with_helpers(colA="90101 PURCHASE"):
    """A week tab plus helper tabs whose column A ALSO matches the matter and
    which carry the same headers — exactly what the old skip list let through."""
    tabs = {name: tab({"colA": colA}) for name in OCTOBER_TABS}
    return tabs


class NotesOnlyOnWeekTabs(unittest.TestCase):
    def test_note_lands_on_week_tabs_only_and_helpers_are_never_read(self):
        fake = install(workbook_with_helpers())
        out = tracker._push_sheet_note("90101", "FSO sent (From apollo)", kind="fso")
        self.assertTrue(out["success"], out)
        self.assertEqual(out["updated"], ["28 September - 2 October!J2", "5 October - 9 October!J2",
                                          "12 October - 16 October!J2"])
        self.assertEqual({w[1] for w in fake.writes}, {"28 September - 2 October", "5 October - 9 October",
                                                       "12 October - 16 October"})
        for helper in ("TTB", "Import", "Master Data", "MWSD", "invoices", "PEXA CHECK 5October-9October"):
            self.assertNotIn(helper, fake.reads, helper)

    def test_not_on_a_week_tab_even_if_on_a_helper_tab(self):
        fake = install({"TTB": tab({"colA": "90102 PURCHASE"}), "Import": tab({"colA": "90102 PURCHASE"}),
                        "5 October - 9 October": tab({"colA": "90103 SALE"})})
        out = tracker._push_sheet_note("90102", "x", kind="fso")
        self.assertFalse(out["success"])
        self.assertEqual(out["error"], "matter not found on any weekly tab")
        self.assertEqual(fake.writes, [])
        self.assertEqual(fake.reads, [])   # column A said it is on no weekly tab: no tab is read (11 Dec 2026)

    def test_a_copied_week_tab_is_not_written(self):
        fake = install({"5 Oct - 9 Oct": tab({"colA": "90104 PURCHASE"}),
                        "5 Oct - 9 Oct (2)": tab({"colA": "90104 PURCHASE"})})
        out = tracker._push_sheet_note("90104", "x", kind="fso")
        self.assertEqual(out["updated"], ["5 Oct - 9 Oct!J2"])
        self.assertNotIn("5 Oct - 9 Oct (2)", fake.reads)


class SyncsOnlyOnWeekTabs(unittest.TestCase):
    def test_possession(self):
        fake = install(workbook_with_helpers("90110 PURCHASE"))
        tracker._fetch_possession_map = lambda: {"90110": "Vacant"}
        out = tracker._sync_possession()
        self.assertTrue(out["success"], out)
        self.assertEqual([t["sheet"] for t in out["tabs"]],
                         ["28 September - 2 October", "5 October - 9 October", "12 October - 16 October"])
        self.assertEqual({w[1] for w in fake.writes},
                         {"28 September - 2 October", "5 October - 9 October", "12 October - 16 October"})
        self.assertNotIn("TTB", fake.reads)

    def test_responsible(self):
        fake = install(workbook_with_helpers("90111 SALE"))
        tracker._fetch_responsible_map = lambda: ({"90111": {"value": "Zane", "fill": "#156082", "font": "#FFFFFF"}}, ["Zane"])
        out = tracker._sync_responsible(dry_run=True)
        self.assertTrue(out["success"], out)
        self.assertEqual([t["sheet"] for t in out["tabs"]],
                         ["28 September - 2 October", "5 October - 9 October", "12 October - 16 October"])
        for helper in ("TTB", "Import", "Master Data", "invoices"):
            self.assertNotIn(helper, fake.reads)


class Diagnostics(unittest.TestCase):
    def setUp(self):
        self.c = tracker.app.test_client()

    def test_sheet_headers_lists_week_tabs_only(self):
        install(workbook_with_helpers())
        d = self.c.get("/api/sheet-headers").get_json()
        self.assertTrue(d["success"])
        self.assertEqual([s["sheet"] for s in d["sheets"]], ["28 September - 2 October", "5 October - 9 October"])

    def test_sheet_headers_fails_when_there_is_no_week_tab(self):
        # The wrong file, or a month not set up: Apollo's health check reads
        # success:false and tells Jai.
        install({"TTB": tab({"colA": "90120 SALE"}), "Import": tab({"colA": "90120 SALE"})})
        r = self.c.get("/api/sheet-headers")
        self.assertEqual(r.status_code, 500)
        self.assertFalse(r.get_json()["success"])
        self.assertIn("no weekly tab", r.get_json()["error"])

    def test_peek_reads_week_tabs_only(self):
        fake = install(workbook_with_helpers("90121 PURCHASE"))
        d = self.c.get("/api/adj-note/peek?matter=90121&column=J").get_json()
        self.assertEqual([r["cell"].split("!")[0] for r in d["rows"]],
                         ["28 September - 2 October", "5 October - 9 October", "12 October - 16 October"])
        self.assertNotIn("TTB", fake.reads)

    def test_recolour_week_tabs_only(self):
        fake = install(workbook_with_helpers("90122 PURCHASE"))
        for name in fake.tabs:
            fake.tabs[name].fill["J2"] = "#A02B93"
        d = self.c.post("/api/adj-note/recolour", json={"matterNumber": "90122", "kind": "fso",
                                                        "onlyIfFill": "#A02B93", "dry": True}).get_json()
        self.assertEqual(sorted(x["cell"] for x in d["recoloured"]),
                         ["12 October - 16 October!J2", "28 September - 2 October!J2", "5 October - 9 October!J2"])

    def test_repair_refuses_a_helper_tab(self):
        install({"TTB": tab({"colA": "90123 PURCHASE"})})
        r = self.c.post("/api/repair-formula", json={"tab": "TTB", "matter": "90123", "token": "test-token"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("not a weekly tab", r.get_json()["error"])


class WeekMatters(unittest.TestCase):
    def test_numbers_per_week_tab(self):
        tabs = workbook_with_helpers("90130 PURCHASE")
        tabs["5 October - 9 October"] = tab({"colA": "90131 SALE"}, {"colA": "90130 PURCHASE"},
                                            {"colA": "901310 TRANSFER"}, {"colA": ""}, {"colA": "see JM"})
        tabs["5 October - 9 October"].values[3][0] = 90132          # a number typed with no suffix
        fake = install(tabs)
        d = tracker.app.test_client().get("/api/week-matters").get_json()
        self.assertTrue(d["success"])
        self.assertEqual([t["sheet"] for t in d["tabs"]],
                         ["28 September - 2 October", "5 October - 9 October", "12 October - 16 October"])
        self.assertEqual(d["tabs"][1]["matters"], ["90131", "90130", "90132"])
        self.assertEqual(d["matters"], ["90130", "90131", "90132"])
        self.assertNotIn("TTB", fake.reads)
        self.assertEqual(fake.writes, [])

    def test_each_tab_carries_its_last_day(self):
        install(workbook_with_helpers("90133 PURCHASE"))
        with mock.patch.object(tracker, "_now_sydney", lambda: datetime(2026, 10, 1, 12, 0, tzinfo=tracker.SYDNEY_TZ)):
            d = tracker.app.test_client().get("/api/week-matters").get_json()
        self.assertEqual([(t["sheet"], t["end"]) for t in d["tabs"]],
                         [("28 September - 2 October", "2026-10-02"), ("5 October - 9 October", "2026-10-09"),
                          ("12 October - 16 October", "2026-10-16")])

    def test_week_tab_end_iso(self):
        ref = datetime(2026, 10, 1, 12, 0, tzinfo=tracker.SYDNEY_TZ)
        self.assertEqual(tracker._week_tab_end_iso("5-9 Oct", ref), "2026-10-09")
        self.assertEqual(tracker._week_tab_end_iso("28 Sep-2 Oct", ref), "2026-10-02")
        self.assertEqual(tracker._week_tab_end_iso("28 September - 2 October", ref), "2026-10-02")
        self.assertIsNone(tracker._week_tab_end_iso("PEXA CHECK 28September-2October", ref))
        self.assertIsNone(tracker._week_tab_end_iso("TTB", ref))
        year_end = datetime(2026, 12, 30, 12, 0, tzinfo=tracker.SYDNEY_TZ)
        self.assertEqual(tracker._week_tab_end_iso("28 December - 1 January", year_end), "2027-01-01")


class LateNotes(unittest.TestCase):
    def test_late_note_goes_under_and_keeps_the_colour(self):
        fake = install({"5 October - 9 October": tab({"colA": "90140 PURCHASE", "fso": "FSO sent 30/09 (From apollo)"})})
        out = tracker._push_sheet_note("90140", "FSO sent 21/09 (From apollo)", kind="fso", late=True)
        self.assertTrue(out["success"], out)
        self.assertTrue(out["late"])
        self.assertEqual(fake.writes, [("cell", "5 October - 9 October", "J2",
                                        "FSO sent 30/09 (From apollo)\nFSO sent 21/09 (From apollo)")])
        self.assertNotIn("J2", fake.tabs["5 October - 9 October"].fill)   # colour untouched

    def test_late_note_into_an_empty_cell_is_painted(self):
        fake = install({"5 October - 9 October": tab({"colA": "90141 PURCHASE"})})
        tracker._push_sheet_note("90141", "FSO sent 21/09 (From apollo)", kind="fso", late=True)
        self.assertEqual(fake.writes[0][3], "FSO sent 21/09 (From apollo)")
        self.assertEqual(fake.tabs["5 October - 9 October"].fill["J2"], tracker.APOLLO_KINDS["fso"]["fill"])

    def test_live_note_still_prepends_and_paints(self):
        fake = install({"5 October - 9 October": tab({"colA": "90142 PURCHASE", "fso": "older"})})
        out = tracker._push_sheet_note("90142", "newer", kind="fso")
        self.assertFalse(out["late"])
        self.assertEqual(fake.writes[0][3], "newer\nolder")
        self.assertIn("J2", fake.tabs["5 October - 9 October"].fill)

    def test_endpoint_takes_late_true_only(self):
        c = tracker.app.test_client()
        fake = install({"5 October - 9 October": tab({"colA": "90143 PURCHASE", "fso": "older"})})
        c.post("/api/adj-note", json={"matterNumber": "90143", "note": "late", "kind": "fso", "late": True})
        self.assertEqual(fake.writes[0][3], "older\nlate")
        fake = install({"5 October - 9 October": tab({"colA": "90144 PURCHASE", "fso": "older"})})
        c.post("/api/adj-note", json={"matterNumber": "90144", "note": "live", "kind": "fso", "late": "yes"})
        self.assertEqual(fake.writes[0][3], "live\nolder")             # only a real true is late

    def test_formula_guard_still_wins_on_a_late_note(self):
        fake = install({"5 October - 9 October": tab({"colA": "90145 PURCHASE"})})
        out = tracker._push_sheet_note("90145", "TTB late", kind="ttb", late=True)
        self.assertEqual(out["code"], "formula_cell")
        self.assertEqual(fake.writes, [])

    def test_unknown_kind_is_400_not_500(self):
        install({"5 October - 9 October": tab({"colA": "90146 PURCHASE"})})
        r = tracker.app.test_client().post("/api/adj-note", json={"matterNumber": "90146", "note": "n", "kind": "nope"})
        self.assertEqual(r.status_code, 400)


class NotWrittenTwice(unittest.TestCase):
    """A retry of a note that already landed (a 502 after the write, two queue
    runs at once, the replay tool re-sending a failure that had landed) finds
    its line in the cell and writes nothing — and counts as success."""
    NOTE = "FSO sent 21/09/2026 by Pat Tester (From apollo)"

    def test_live_note_already_on_top(self):
        fake = install({"5 October - 9 October": tab({"colA": "90160 PURCHASE", "fso": f"{self.NOTE}\nolder"})})
        out = tracker._push_sheet_note("90160", self.NOTE, kind="fso")
        self.assertTrue(out["success"], out)
        self.assertEqual((out["updated"], out["already"], out["error"]), ([], ["5 October - 9 October!J2"], None))
        # the words are not written again; the cell had no colour, so it gets the note's (10 Dec 2026)
        self.assertEqual([w[0] for w in fake.writes], ["fill", "font"])
        self.assertEqual((out["repainted"], fake.tabs["5 October - 9 October"].fill["J2"]), (["5 October - 9 October!J2"], "#C6EFCE"))

    def test_already_anywhere_in_the_cell_and_late(self):
        fake = install({"5 October - 9 October": tab(
            {"colA": "90161 PURCHASE", "fso": f"team text\n  {self.NOTE}  \r\nolder"})})
        for late in (False, True):
            out = tracker._push_sheet_note("90161", self.NOTE, kind="fso", late=late)
            self.assertTrue(out["success"], out)
        self.assertEqual(fake.writes, [])

    def test_part_of_a_line_is_not_the_note(self):
        fake = install({"5 October - 9 October": tab({"colA": "90162 PURCHASE", "fso": f"{self.NOTE} — called client"})})
        out = tracker._push_sheet_note("90162", self.NOTE, kind="fso")
        self.assertEqual(out["updated"], ["5 October - 9 October!J2"])
        self.assertEqual(fake.writes[0][3], f"{self.NOTE}\n{self.NOTE} — called client")

    def test_sent_twice_lands_once(self):
        c = tracker.app.test_client()
        fake = install({"5 October - 9 October": tab({"colA": "90163 PURCHASE", "fso": "older"})})
        body = {"matterNumber": "90163", "note": self.NOTE, "kind": "fso"}
        r1 = c.post("/api/adj-note", json=body)
        r2 = c.post("/api/adj-note", json=dict(body, late=True))
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        self.assertEqual(r2.get_json()["already"], ["5 October - 9 October!J2"])
        self.assertEqual(len(fake.writes), 1)
        self.assertEqual(fake.tabs["5 October - 9 October"].values[1][9], f"{self.NOTE}\nolder")

    def test_only_the_tab_that_missed_it_is_written(self):
        fake = install({
            "28 September - 2 October": tab({"colA": "90164 PURCHASE", "fso": self.NOTE}),
            "5 October - 9 October": tab({"colA": "90164 PURCHASE"}),
        })
        out = tracker._push_sheet_note("90164", self.NOTE, kind="fso")
        self.assertEqual((out["already"], out["updated"]), (["28 September - 2 October!J2"], ["5 October - 9 October!J2"]))
        self.assertEqual([w[1] for w in fake.writes if w[0] == "cell"], ["5 October - 9 October"])   # words only where missing (the other cell may be given its colour)

    def test_a_note_of_several_lines_must_be_there_whole(self):
        self.assertTrue(tracker._note_already_in("x\nline one\nline two\ny", "line one\nline two"))
        self.assertFalse(tracker._note_already_in("line one\nx\nline two", "line one\nline two"))
        self.assertFalse(tracker._note_already_in("", self.NOTE))
        self.assertFalse(tracker._note_already_in("anything", "  "))

    def test_the_formula_guard_still_comes_first(self):
        fake = install({"5 October - 9 October": tab({"colA": "90165 PURCHASE"})})
        out = tracker._push_sheet_note("90165", "YES", kind="ttb")      # the formula's own value
        self.assertEqual((out["success"], out["code"], out["already"]), (False, "formula_cell", []))
        self.assertEqual(fake.writes, [])


class RepaintedWhenAlreadyOnTop(unittest.TestCase):
    """The words landed and the colour did not (Jai, 10 Dec 2026: 76318, 76685 and
    76615 said "SD lodged" in the paralegals' grey). A note already on top of its
    cell gives the cell its colour — over no colour or one of Apollo's own for
    that column, never over one a person chose, and never touching the text."""
    TAB = "14 December - 18 December"
    LODGED = "SD lodged 19/11/2026 — DAN 1-001 by GlobalX import (From apollo)"
    FORMS = "SD forms received 04/11/2026 by zane (From apollo)"

    def sheet(self, text, fill=None):
        fake = install({self.TAB: tab({"colA": "90170 PURCHASE"})})
        sh = fake.tabs[self.TAB]
        sh.values[1][6] = sh.formulas[1][6] = sh.r1c1[1][6] = text
        if fill:
            sh.fill["G2"] = fill
        return fake, sh

    def test_grey_cell_whose_top_line_is_lodged_goes_green(self):
        fake, sh = self.sheet(f"{self.LODGED}\n{self.FORMS}\nParalegal to draft NSW SD", "#A5A5A5")
        out = tracker._push_sheet_note("90170", self.LODGED, kind="sdlodged", late=True)
        self.assertEqual((out["success"], out["updated"], out["already"], out["repainted"]), (True, [], [f"{self.TAB}!G2"], [f"{self.TAB}!G2"]))
        self.assertEqual((sh.fill["G2"], sh.font["G2"]), ("#C6EFCE", "#000000"))
        self.assertEqual([w[0] for w in fake.writes], ["fill", "font"])   # the text is not touched

    def test_already_green_is_left(self):
        fake, sh = self.sheet(self.LODGED, "#C6EFCE")
        out = tracker._push_sheet_note("90170", self.LODGED, kind="sdlodged")
        self.assertEqual((out["repainted"], fake.writes), ([], []))

    def test_a_colour_a_person_chose_is_left(self):
        fake, sh = self.sheet(self.LODGED, "#FFC000")
        out = tracker._push_sheet_note("90170", self.LODGED, kind="sdlodged")
        self.assertEqual((out["already"], out["repainted"], fake.writes, sh.fill["G2"]), ([f"{self.TAB}!G2"], [], [], "#FFC000"))

    def test_an_older_line_under_a_newer_one_does_not_repaint(self):
        # forms received is in the cell but lodged is on top: the cell stays green
        fake, sh = self.sheet(f"{self.LODGED}\n{self.FORMS}", "#C6EFCE")
        out = tracker._push_sheet_note("90170", self.FORMS, kind="sdtodo", late=True)
        self.assertEqual((out["already"], out["repainted"], fake.writes, sh.fill["G2"]), ([f"{self.TAB}!G2"], [], [], "#C6EFCE"))

    def test_a_fill_read_that_fails_never_fails_the_note(self):
        fake, sh = self.sheet(self.LODGED, "#A5A5A5")
        with mock.patch.object(fake, "get_excel_cell_fill", side_effect=RuntimeError("graph 503")):
            out = tracker._push_sheet_note("90170", self.LODGED, kind="sdlodged")
        self.assertEqual((out["success"], out["repainted"], sh.fill["G2"]), (True, [], "#A5A5A5"))


class WorkbookConfig(unittest.TestCase):
    KEYS = ("SHAREPOINT_EXCEL_URL", "SHAREPOINT_ITEM_ID", "SHAREPOINT_DRIVE_ID")

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in self.KEYS}

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def set_env(self, **kw):
        for k in self.KEYS:
            os.environ.pop(k, None)
        os.environ.update(kw)

    def test_ids_alone_are_enough(self):
        self.set_env(SHAREPOINT_ITEM_ID="item", SHAREPOINT_DRIVE_ID="drive")
        self.assertIsNone(tracker._workbook_not_configured())
        fake = install({"5 October - 9 October": tab({"colA": "90150 PURCHASE"})})
        out = tracker._push_sheet_note("90150", "n", kind="fso")
        self.assertTrue(out["success"], out)
        self.assertEqual(len(fake.writes), 1)

    def test_item_without_drive_still_needs_the_link(self):
        self.set_env(SHAREPOINT_ITEM_ID="item")
        self.assertIn("not configured", tracker._workbook_not_configured())
        install({"5 October - 9 October": tab({"colA": "90151 PURCHASE"})})
        self.assertFalse(tracker._push_sheet_note("90151", "n", kind="fso")["success"])

    def test_nothing_set(self):
        self.set_env()
        err = tracker._workbook_not_configured()
        self.assertIn("SHAREPOINT_EXCEL_URL", err)
        install({"5 October - 9 October": tab({"colA": "90152 PURCHASE"})})
        for fn in (lambda: tracker._push_sheet_note("90152", "n", kind="fso"),
                   lambda: tracker._sync_possession(), lambda: tracker._sync_responsible()):
            out = fn()
            self.assertFalse(out["success"])
        r = tracker.app.test_client().get("/api/sheet-headers")
        self.assertEqual(r.status_code, 500)

    def test_link_alone_as_before(self):
        self.set_env(SHAREPOINT_EXCEL_URL="https://example.invalid/workbook")
        self.assertIsNone(tracker._workbook_not_configured())


if __name__ == "__main__":
    unittest.main(verbosity=2)
