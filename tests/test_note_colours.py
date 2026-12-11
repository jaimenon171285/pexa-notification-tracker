"""Offline tests for the per-tab colour check of Apollo's notes (Jai, 11 Dec 2026).

A cell takes the colour of its top line. Words can land without the paint, so
the check reads each Apollo column, and a cell whose top line is one of Apollo's
is given that line's colour — over no colour or one of Apollo's own colours for
the column only. Matter numbers are invented.

Run from the repo root:  python -m unittest discover -s tests -v
"""
import unittest

import test_sheet_guard as G

tracker = G.tracker
TAB = "21 December - 8 January"
ADJ = "Adj served on O/S 07/12/2026 by Thomas (From apollo)"
SEARCHES = "Searches all received 03/12/2026 by Charlotte (From apollo)"
LODGED = "SD lodged 19/11/2026 — DAN 1-001 by GlobalX import (From apollo)"
FSO = "Final FSO sent to client 08/12/2026 by zane (From apollo)"
PURPLE, BLUE, GREEN, GREY = "#A02B93", "#ADD8E6", "#C6EFCE", "#A5A5A5"


class Graph(G.FakeGraph):
    def __init__(self, tabs):
        super().__init__(tabs)
        self.unreadable = set()

    def get_excel_cell_fills(self, d, i, name, cells):
        return {c: (None if c in self.unreadable else self.tabs[name].fill.get(c, "")) for c in cells}

    def set_excel_range_fill(self, d, i, name, addr, fill):
        self.writes.append(("fill", name, addr, fill))
        self.tabs[name].fill[addr] = fill

    def set_excel_range_font(self, d, i, name, addr, color):
        self.writes.append(("font", name, addr, color))


def sheet(cells, fills=None):
    """cells: {'F2': text, ...} on a tab of three matter rows (rows 2-4)."""
    sh = G.build_tab([{"colA": "90170 purchase"}, {"colA": "90171 purchase"}, {"colA": "90172 sale"}])
    for cell, text in cells.items():
        r, c = G.FakeGraph._rc(cell)
        sh.values[r][c] = sh.formulas[r][c] = sh.r1c1[r][c] = text
    sh.fill.update(fills or {})
    return sh


def run(sh, **kw):
    fake = Graph({TAB: sh})
    tracker.graph_client = fake
    return fake, tracker._check_note_colours("drive", "item", TAB, **kw)


class NoteColours(unittest.TestCase):
    def test_adj_served_in_purple_goes_blue(self):
        fake, out = run(sheet({"F2": f"{ADJ}\n{SEARCHES}\nCheck what is on drive"}, {"F2": PURPLE}))
        self.assertEqual(out["repainted"], [{"cell": "F2", "from": PURPLE, "to": BLUE, "kind": "adjustments"}])
        self.assertEqual(fake.writes, [("fill", TAB, "F2", BLUE), ("font", TAB, "F2", "#000000")])

    def test_searches_received_with_no_colour_goes_purple_with_white_text(self):
        fake, out = run(sheet({"F2": SEARCHES}))
        self.assertEqual(fake.writes, [("fill", TAB, "F2", PURPLE), ("font", TAB, "F2", "#FFFFFF")])

    def test_right_colours_are_left_and_nothing_is_written(self):
        fake, out = run(sheet({"F2": ADJ, "G3": LODGED, "J4": FSO}, {"F2": BLUE, "G3": GREEN, "J4": GREEN}))
        self.assertEqual((out["checked"], out["repainted"], fake.writes), (3, [], []))

    def test_a_colour_a_person_chose_is_left(self):
        fake, out = run(sheet({"G2": LODGED}, {"G2": "#FFC000"}))
        self.assertEqual((fake.writes, out["left"]), ([], [{"cell": "G2", "why": "a colour a person chose", "fill": "#FFC000"}]))

    def test_a_hand_marked_green_is_left_and_nothing_goes_back_to_grey(self):
        forms = "SD forms received 04/11/2026 by zane (From apollo)"
        fake, out = run(sheet({"G2": forms, "G3": forms, "F4": ADJ, "H2": "Bank invited to PEXA 07/12/2026 by x (From apollo)"},
                              {"G2": GREEN, "G3": "#156082", "F4": "#98FC04", "H2": GREEN}))
        self.assertEqual((fake.writes, sorted(l["cell"] for l in out["left"]), {l["why"] for l in out["left"]}),
                         ([], ["F4", "G2", "G3", "H2"], {"may be marked by hand"}))

    def test_grey_lodged_goes_green_and_a_drafted_cell_may_be_grey_or_zanes_blue(self):
        fake, out = run(sheet({"G2": LODGED, "G3": "SD drafted 01/12/2026 by x (From apollo)", "G4": "SD drafted 01/12/2026 by x (From apollo)"},
                              {"G2": GREY, "G3": "#156082", "G4": GREY}))
        self.assertEqual([r["cell"] for r in out["repainted"]], ["G2"])

    def test_a_top_line_that_is_not_apollos_is_not_checked(self):
        fake, out = run(sheet({"F2": f"Further funds + SOA 11/12\n{ADJ}", "H3": "[10/12 19:52] MOT Ready - St George\nMOT invited to PEXA 01/12/2026 by Chance (From apollo)",
                               "G4": "SD statement sent to client 01/12/2026 by x (From apollo)"}, {"F2": PURPLE}))
        self.assertEqual((out["checked"], fake.writes), (0, []))

    def test_a_note_in_another_column_is_not_matched_there(self):
        fake, out = run(sheet({"G2": ADJ}, {"G2": GREY}))   # an adjustments line typed into SD
        self.assertEqual((out["checked"], fake.writes), (0, []))

    def test_dry_and_an_unreadable_colour(self):
        sh = sheet({"F2": ADJ, "F3": ADJ}, {"F2": PURPLE, "F3": PURPLE})
        fake = Graph({TAB: sh})
        fake.unreadable.add("F3")
        tracker.graph_client = fake
        out = tracker._check_note_colours("drive", "item", TAB, dry=True)
        self.assertEqual(fake.writes, [])
        self.assertEqual(([r["cell"] for r in out["repainted"]], out["left"]), (["F2"], [{"cell": "F3", "why": "colour could not be read"}]))

    def test_the_endpoint_takes_one_weekly_tab(self):
        from unittest import mock
        import os
        fake = Graph({TAB: sheet({"F2": ADJ}, {"F2": PURPLE}), "Import": sheet({})})
        tracker.graph_client = fake
        with mock.patch.dict(os.environ, {"SHAREPOINT_EXCEL_URL": "https://example.test/x", "APOLLO_NOTE_TOKEN": ""}):
            c = tracker.app.test_client()
            self.assertEqual(c.post("/api/note-colours", json={"sheet": "Import"}).status_code, 400)
            self.assertEqual(c.post("/api/note-colours", json={}).status_code, 400)
            r = c.post("/api/note-colours", json={"sheet": TAB, "dry": True})
            self.assertEqual((r.status_code, r.get_json()["repainted"][0]["cell"], fake.writes), (200, "F2", []))


if __name__ == "__main__":
    unittest.main()
