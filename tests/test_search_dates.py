"""Offline tests for the two search-date columns (Jai, 11 Dec 2026):
"Dates Searches Ordered" and "Date Searches or Adjustment Sheet Received".

A date or N/A goes in light green, nothing-yet is blank and light red; a date
is a real Excel date; found by header; formulas and hand-typed text are left;
a tab without the columns is skipped. Matter numbers are invented.

Run from the repo root:  python -m unittest discover -s tests -v
"""
import unittest

import test_sheet_guard as G

tracker = G.tracker
TAB = "21 December - 8 January"
OLD = "14 December - 18 December"
HEADER = ["", "Settlement Date", "Jurisdiction", "Possession", "Responsible", "Dates Searches Ordered",
          "Date Searches or Adjustment Sheet Received", "Adjustments", "SD", "JM Bank Notes"]
GREEN, RED = "#92D050", "#FFC7CE"


class Graph(G.FakeGraph):
    def __init__(self, tabs):
        super().__init__(tabs)
        self.fonts = []

    def patch_excel_range_values(self, d, i, name, addr, values, formats=None):
        self.writes.append(("values", name, addr, values, formats))

    def set_excel_range_fill(self, d, i, name, addr, fill):
        self.writes.append(("fill", name, addr, fill))

    def set_excel_fills(self, d, i, name, fills):   # every run in one go
        for addr, fill in fills:
            self.set_excel_range_fill(d, i, name, addr, fill)

    def set_excel_range_font(self, d, i, name, addr, color):   # black text, once a column
        assert color == "#000000"
        self.fonts.append((name, addr))


def sheet(*rows):
    """rows: (colA, F, G) under a summary line and the header."""
    lines = [["Number of Settlements"] + [""] * (len(HEADER) - 1), list(HEADER)]
    for a, f, g in rows:
        r = [""] * len(HEADER)
        r[0], r[5], r[6] = a, f, g
        lines.append(r)
    return G.FakeSheet([(l, list(l), list(l)) for l in lines])


def run(tabs, matters, **kw):
    fake = Graph(tabs)
    tracker.graph_client = fake
    return fake, tracker._sync_search_dates("drive", "item", TAB, matters, **kw)


class SearchDates(unittest.TestCase):
    def test_a_date_is_an_excel_date_in_green_and_nothing_yet_is_red(self):
        fake, out = run({TAB: sheet(("90170 purchase", "", ""))}, {"90170": {"f": "10/12/2026", "g": ""}}, paint=True)
        self.assertEqual(out["columns"], {"f": "F", "g": "G"})
        self.assertEqual(fake.writes, [("values", TAB, "F3:F3", [[46366]], [["dd/mm/yyyy"]]), ("fill", TAB, "F3", GREEN),
                                       ("fill", TAB, "G3", RED)])
        self.assertEqual(tracker._excel_serial("31/12/2026"), 46387)

    def test_a_sale_is_na_in_green(self):
        fake, out = run({TAB: sheet(("90171 sale", "", ""))}, {"90171": {"f": "N/A", "g": "08/12/2026"}})
        self.assertEqual(fake.writes, [("values", TAB, "F3:F3", [["N/A"]], [["General"]]), ("values", TAB, "G3:G3", [[46364]], [["dd/mm/yyyy"]]),
                                       ("fill", TAB, "F3", GREEN), ("fill", TAB, "G3", GREEN)])

    def test_nothing_changed_writes_nothing_without_paint(self):
        fake, out = run({TAB: sheet(("90170 purchase", 46366, ""), ("90171 sale", "N/A", "08/12/2026"))},
                        {"90170": {"f": "10/12/2026", "g": ""}, "90171": {"f": "N/A", "g": "08/12/2026"}})
        self.assertEqual((fake.writes, out["written"], out["rows"]), ([], [], 2))

    def test_one_call_a_column_with_null_for_cells_that_are_not_ours(self):
        rows = [("90170 purchase", "", ""), ("Tuesday", "", ""), ("90171 purchase", "by hand", ""), ("90172 sale", "", "")]
        fake, out = run({TAB: sheet(*rows)}, {"90170": {"f": "10/12/2026"}, "90171": {"f": "10/12/2026"}, "90172": {"f": "N/A"}})
        self.assertEqual(fake.writes, [("values", TAB, "F3:F6", [[46366], [None], [None], ["N/A"]], [["dd/mm/yyyy"], [None], [None], ["General"]]),
                                       ("fill", TAB, "F3", GREEN), ("fill", TAB, "F6", GREEN)])

    def test_paint_shades_in_runs(self):
        rows = [("9017%d purchase" % i, "", "") for i in range(4)]
        fake, out = run({TAB: sheet(*rows)}, {"9017%d" % i: {"f": "", "g": ""} for i in range(4)}, paint=True)
        self.assertEqual(fake.writes, [("fill", TAB, "F3:F6", RED), ("fill", TAB, "G3:G6", RED)])
        self.assertEqual(fake.fonts, [(TAB, "F3:F6"), (TAB, "G3:G6")])   # one call a column

    def test_a_date_that_is_taken_back_goes_blank_and_red(self):
        fake, out = run({TAB: sheet(("90170 purchase", 46366, ""))}, {"90170": {"f": "", "g": ""}})
        self.assertEqual(fake.writes, [("values", TAB, "F3:F3", [[""]], [["General"]]), ("fill", TAB, "F3", RED)])

    def test_hand_text_and_formulas_are_left(self):
        sh = sheet(("90170 purchase", "ordered by o/s - JM", ""), ("90171 purchase", "", ""))
        sh.formulas[3][5] = "=IFERROR(VLOOKUP(A4,x,2,0),\"\")"
        fake, out = run({TAB: sh}, {"90170": {"f": "10/12/2026"}, "90171": {"f": "10/12/2026"}}, paint=True)
        self.assertEqual(fake.writes, [])
        self.assertEqual(out["left"], [{"cell": "F3", "why": "typed by hand"}, {"cell": "F4", "why": "formula"}])

    def test_a_matter_apollo_did_not_send_and_other_rows_are_left(self):
        fake, out = run({TAB: sheet(("Monday", "", ""), ("90199 purchase", "", ""), ("901701 purchase", "", ""))},
                        {"90170": {"f": "10/12/2026", "g": ""}}, paint=True)
        self.assertEqual((fake.writes, out["rows"]), ([], 0))

    def test_a_tab_without_the_columns_is_skipped(self):
        fake = Graph({TAB: G.build_tab([{"colA": "90170 PURCHASE"}])})
        tracker.graph_client = fake
        out = tracker._sync_search_dates("drive", "item", TAB, {"90170": {"f": "10/12/2026", "g": ""}}, paint=True)
        self.assertEqual((out["skipped"], fake.writes), ("no search-date columns on this tab", []))

    def test_dry_writes_nothing_and_says_what_it_would_do(self):
        fake, out = run({TAB: sheet(("90170 purchase", "", ""))}, {"90170": {"f": "10/12/2026", "g": ""}}, dry=True, paint=True)
        self.assertEqual(fake.writes, [])
        self.assertEqual(out["written"], [{"cell": "F3", "value": "10/12/2026", "fill": GREEN}])
        self.assertEqual(out["painted"], [{"range": "F3", "fill": GREEN}, {"range": "G3", "fill": RED}])

    def test_a_bad_date_is_never_written(self):
        fake, out = run({TAB: sheet(("90170 purchase", "", ""))}, {"90170": {"f": "2026-12-10"}})
        self.assertEqual((fake.writes, out["left"]), ([], [{"cell": "F3", "why": "bad date sent"}]))

    def test_the_endpoint_takes_one_weekly_tab(self):
        fake = Graph({TAB: sheet(("90170 purchase", "", "")), "Import": sheet(("90170 purchase", "", ""))})
        tracker.graph_client = fake
        with G_env():
            c = tracker.app.test_client()
            self.assertEqual(c.post("/api/search-dates", json={"sheet": "Import", "matters": {}}).status_code, 400)
            self.assertEqual(c.post("/api/search-dates", json={"sheet": TAB}).status_code, 400)
            r = c.post("/api/search-dates", json={"sheet": TAB, "matters": {"90170": {"f": "N/A", "g": ""}}, "dry": True, "paint": True})
            self.assertEqual((r.status_code, r.get_json()["written"][0]["cell"], fake.writes), (200, "F3", []))
            tabs = c.get("/api/search-dates/tabs?from=2026-12-01").get_json()
            self.assertEqual([t["sheet"] for t in tabs["tabs"]], [TAB])


def G_env():
    from unittest import mock
    import os
    return mock.patch.dict(os.environ, {"SHAREPOINT_EXCEL_URL": "https://example.test/x", "APOLLO_NOTE_TOKEN": ""})


class WhatIsOutstanding(unittest.TestCase):
    """The text column between the two dates (Jai, 11 Dec 2026)."""

    def tab(self, cells):
        sh = G.build_tab([{"colA": "90170 purchase"}, {"colA": "90171 sale"}])
        hdr = len(sh.values[0])
        for grid in (sh.values, sh.formulas, sh.r1c1):
            for r, row in enumerate(grid):
                row.append("What is Outstanding" if r == 0 else "")
        for r, v in cells.items():
            sh.values[r][hdr] = sh.formulas[r][hdr] = v
        return sh, tracker._col_letter(hdr)

    def test_text_is_replaced_and_coloured_by_the_flag(self):
        sh, col = self.tab({1: "typed by somebody", 2: "All received"})
        fake = Graph({TAB: sh})
        tracker.graph_client = fake
        out = tracker._sync_search_dates("d", "i", TAB, {"90170": {"o": "Council 603, Water", "oRed": True},
                                                          "90171": {"o": "All received", "oRed": False}}, paint=True)
        self.assertEqual(out["columns"], {"o": col})
        self.assertEqual([(w["cell"], w["value"], w["fill"]) for w in out["written"]], [(f"{col}2", "Council 603, Water", RED)])
        self.assertEqual(sorted((p["range"], p["fill"]) for p in out["painted"]), [(f"{col}2", RED), (f"{col}3", GREEN)])

    def test_a_formula_is_left(self):
        sh, col = self.tab({1: "=A1"})
        fake = Graph({TAB: sh})
        tracker.graph_client = fake
        out = tracker._sync_search_dates("d", "i", TAB, {"90170": {"o": "Not ordered yet", "oRed": True}})
        self.assertEqual((out["written"], out["left"]), ([], [{"cell": f"{col}2", "why": "formula"}]))


if __name__ == "__main__":
    unittest.main()
