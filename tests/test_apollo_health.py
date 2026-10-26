"""Apollo health check (Jai, 23 Oct 2026): DOWN after two bad runs, one email; UP once; never raises.
Widened (Jai, 26 Oct 2026 — audit): only the expected answer is healthy (a 403 is not), every
page-called function + 7 inbound endpoints in rotation, 30 a run, and one function failing 3
checks in a row is its own alarm."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import apollo_health as H  # noqa: E402


class FakeResp:
    def __init__(self, code):
        self.status_code = code


class FakeSession:
    """codes: name → status (None = no answer). Preflights default 204, inbound GETs 405."""
    def __init__(self, codes):
        self.codes = codes
        self.calls = []

    def _answer(self, method, url, default):
        name = url.rsplit("/", 1)[1]
        self.calls.append((method, name))
        c = self.codes.get(name, default)
        if c is None:
            raise H.requests.ConnectionError("down")
        return FakeResp(c)

    def options(self, url, timeout=None, headers=None, allow_redirects=True):
        self.headers = headers
        return self._answer("OPTIONS", url, 204)

    def get(self, url, timeout=None, allow_redirects=True):
        return self._answer("GET", url, 405)


class FakeGraph:
    def __init__(self):
        self.sent = []

    def send_email(self, to, subject, text, from_mailbox=None, cc_emails=None, body_html=None):
        self.sent.append({"to": to, "subject": subject, "from": from_mailbox, "cc": cc_emails, "html": body_html})


ALL_500 = {n: 500 for n in H.ROTATION}


def fresh():
    return {"bad_runs": 0, "down": False, "since": None, "last": None, "cursor": 0, "fns": {}}


def checks_of(name, s, g, codes, times, start=0):
    """Tick until `name` has been checked `times` more times → the events of every tick."""
    events, seen, i = [], 0, start
    while seen < times:
        before = s.get("cursor", 0)
        batch = (H.ROTATION + H.ROTATION)[before:before + H.PER_TICK]
        events += H.tick(g, f"t{i}", FakeSession(codes), s)
        seen += batch.count(name)
        i += 1
    return events, i


class TestApolloHealth(unittest.TestCase):
    def test_healthy_is_quiet(self):
        g, s = FakeGraph(), fresh()
        for i in range(12):
            self.assertEqual(H.tick(g, f"t{i}", FakeSession({}), s), [])
        self.assertEqual(g.sent, [])

    def test_lists(self):
        self.assertEqual(len(set(H.PAGE_CHECKS)), len(H.PAGE_CHECKS))
        self.assertEqual(len(H.PAGE_CHECKS), 150)
        self.assertFalse(set(H.PAGE_CHECKS) & set(H.INBOUND_CHECKS))
        self.assertEqual(set(H.INBOUND_CHECKS), {"createWorkspaceFromEmail", "ingestPexaNotification", "importPexaSettlements",
                                                 "pipedriveWebhook", "xeroInvoiceIngest", "questionnaireIngest", "voiCaStatus"})
        self.assertTrue(set(H.KEY_CHECKS) <= set(H.PAGE_CHECKS))
        for n in ("masterDataConfirmed", "trustDeedReuse", "trustDeedReuseCheck", "frcgwReuse"):   # the 4 left private on 23 Oct
            self.assertIn(n, H.PAGE_CHECKS)

    def test_preflight_or_bare_get_only_no_side_effects(self):
        sess = FakeSession({})
        H.run_checks(H.ROTATION, sess)
        self.assertEqual(len(sess.calls), len(H.ROTATION))
        self.assertEqual({n for m, n in sess.calls if m == "GET"}, set(H.INBOUND_CHECKS))
        self.assertEqual({n for m, n in sess.calls if m == "OPTIONS"}, set(H.PAGE_CHECKS))
        self.assertEqual(sess.headers["Access-Control-Request-Method"], "POST")

    def test_rotation_30_a_run_every_function_each_cycle(self):
        s, seen = fresh(), []
        for _ in range(6):
            b = H.next_batch(s)
            self.assertLessEqual(len(b), H.PER_TICK)
            seen += b
        self.assertEqual(set(seen), set(H.ROTATION))          # all 157 inside 6 runs (30 minutes)
        self.assertEqual(len(H.next_batch(s)), H.PER_TICK)   # and it wraps round

    def test_a_tick_checks_only_its_batch(self):
        sess = FakeSession({})
        g, s = FakeGraph(), fresh()
        H.tick(g, "t1", sess, s)
        self.assertEqual([n for _, n in sorted(sess.calls, key=lambda c: H.ROTATION.index(c[1]))], H.ROTATION[:H.PER_TICK])

    def test_only_the_expected_answer_is_healthy(self):
        page, inb = H.PAGE_CHECKS[0], "createWorkspaceFromEmail"
        for code, ok in ((204, True), (200, True), (401, False), (400, False), (403, False), (404, False), (500, False), (302, False)):
            self.assertEqual(H.check_one(page, FakeSession({page: code}))[0], ok, code)
        for code, ok in ((405, True), (401, True), (400, True), (403, False), (404, False), (500, False), (200, False), (204, False)):
            self.assertEqual(H.check_one(inb, FakeSession({inb: code}))[0], ok, code)
        self.assertEqual(H.check_one(page, FakeSession({page: 403}))[1], "HTTP 403 (expected 204)")

    def test_no_answer_counts_as_failed(self):
        run = H.run_checks(H.KEY_CHECKS, FakeSession({n: None for n in H.KEY_CHECKS}))
        self.assertTrue(run["bad"])
        self.assertTrue(all(d.startswith("no answer") for d in run["results"].values()))

    def test_down_after_two_bad_runs_one_email_cc_teams(self):
        g, s = FakeGraph(), fresh()
        self.assertEqual(H.tick(g, "t1", FakeSession(ALL_500), s), [])
        self.assertEqual(H.tick(g, "t2", FakeSession(ALL_500), s), ["down"])
        for i in range(3, 20):                       # a long outage: no more email, and no per-function ones
            self.assertEqual(H.tick(g, f"t{i}", FakeSession(ALL_500), s), [])
        self.assertEqual(len(g.sent), 1)
        m = g.sent[0]
        self.assertIn("DOWN", m["subject"])
        self.assertEqual(m["cc"], ["teams@legalworld.com.au"])
        self.assertEqual(m["to"], ["jai@legalworld.com.au"])
        self.assertIn("recreate-functions.js", m["html"])

    def test_back_up_once(self):
        g, s = FakeGraph(), fresh()
        H.tick(g, "t1", FakeSession(ALL_500), s)
        H.tick(g, "t2", FakeSession(ALL_500), s)
        self.assertEqual(H.tick(g, "t3", FakeSession({}), s), ["up"])
        self.assertEqual(H.tick(g, "t4", FakeSession({}), s), [])
        self.assertEqual([m["subject"][:1] for m in g.sent], ["🔴", "✅"])
        self.assertIn("t2", g.sent[1]["html"])

    def test_one_function_refused_three_times_is_its_own_alarm(self):
        g, s = FakeGraph(), fresh()
        codes = {"masterDataConfirmed": 403}
        events, i = checks_of("masterDataConfirmed", s, g, codes, 2)
        self.assertEqual(events, [])                                  # twice is not yet
        events, i = checks_of("masterDataConfirmed", s, g, codes, 1, i)
        self.assertEqual(events, ["failing"])
        self.assertEqual(len(g.sent), 1)
        m = g.sent[0]
        self.assertIn("masterDataConfirmed", m["subject"])
        self.assertIn("Invoker", m["html"])
        self.assertEqual((m["to"], m["cc"]), (["jai@legalworld.com.au"], ["teams@legalworld.com.au"]))
        events, i = checks_of("masterDataConfirmed", s, g, codes, 4, i)  # still refused: no repeat
        self.assertEqual(events, [])
        self.assertIn("masterDataConfirmed", H.summary(s)["failing"])
        events, i = checks_of("masterDataConfirmed", s, g, {}, 1, i)    # answering again: once
        self.assertEqual(events, ["recovered"])
        events, i = checks_of("masterDataConfirmed", s, g, {}, 3, i)
        self.assertEqual(events, [])
        self.assertEqual([m["subject"][:1] for m in g.sent], ["🔴", "✅"])
        self.assertEqual(H.summary(s)["failing"], {})

    def test_an_inbound_endpoint_failing_is_named(self):
        g, s = FakeGraph(), fresh()
        events, _ = checks_of("xeroInvoiceIngest", s, g, {"xeroInvoiceIngest": 404}, 3)
        self.assertEqual(events, ["failing"])
        self.assertIn("Xero invoices", g.sent[0]["html"])
        self.assertIn("firebase deploy --only functions:xeroInvoiceIngest", g.sent[0]["html"])

    def test_a_blip_is_not_an_alarm(self):
        g, s = FakeGraph(), fresh()
        _, i = checks_of("sendItaEmail", s, g, {"sendItaEmail": 500}, 2)
        _, i = checks_of("sendItaEmail", s, g, {}, 1, i)
        events, _ = checks_of("sendItaEmail", s, g, {"sendItaEmail": 500}, 2, i)
        self.assertEqual(events, [])
        self.assertEqual(g.sent, [])

    def test_counts_start_afresh_after_an_outage(self):
        g, s = FakeGraph(), fresh()
        for i in range(12):
            H.tick(g, f"d{i}", FakeSession(ALL_500), s)
        self.assertTrue(s["down"])
        self.assertEqual(H.tick(g, "up", FakeSession({}), s), ["up"])
        events, _ = checks_of("frcgwReuse", s, g, {"frcgwReuse": 403}, 2)   # two fresh refusals: not yet
        self.assertEqual(events, [])

    def test_failed_email_is_tried_again(self):
        class Flaky(FakeGraph):
            fail = True

            def send_email(self, *a, **k):
                if Flaky.fail:
                    raise RuntimeError("graph down")
                super().send_email(*a, **k)
        g, s = Flaky(), fresh()
        H.tick(g, "t1", FakeSession(ALL_500), s)
        self.assertEqual(H.tick(g, "t2", FakeSession(ALL_500), s), [])     # never raises
        self.assertFalse(s["down"])
        Flaky.fail = False
        self.assertEqual(H.tick(g, "t3", FakeSession(ALL_500), s), ["down"])
        self.assertEqual(len(g.sent), 1)

    def test_failed_function_email_is_tried_again(self):
        class Flaky(FakeGraph):
            fail = True

            def send_email(self, *a, **k):
                if Flaky.fail:
                    raise RuntimeError("graph down")
                super().send_email(*a, **k)
        g, s = Flaky(), fresh()
        codes = {"trustDeedReuseCheck": 403}
        events, i = checks_of("trustDeedReuseCheck", s, g, codes, 3)
        self.assertEqual(events, [])
        Flaky.fail = False
        events, _ = checks_of("trustDeedReuseCheck", s, g, codes, 1, i)
        self.assertEqual(events, ["failing"])

    def test_function_alerts_switch_off_is_report_only(self):
        g, s = FakeGraph(), fresh()
        was, H.FUNCTION_ALERTS = H.FUNCTION_ALERTS, False
        try:
            events, _ = checks_of("uploadTtb", s, g, {"uploadTtb": 403}, 3)
        finally:
            H.FUNCTION_ALERTS = was
        self.assertEqual(events, ["failing"])
        self.assertEqual(g.sent, [])
        self.assertIn("uploadTtb", H.summary(s)["failing"])

    def test_function_alerts_ship_on(self):
        self.assertTrue(H.FUNCTION_ALERTS)

    def test_tick_never_raises(self):
        class Broken(FakeSession):
            def options(self, *a, **k):
                raise ValueError("not a requests error")
        self.assertEqual(H.tick(FakeGraph(), "t1", Broken({}), fresh()), [])

    def test_summary_shape(self):
        s = fresh()
        H.tick(FakeGraph(), "t1", FakeSession({H.ROTATION[0]: 403}), s)
        sm = H.summary(s)
        self.assertEqual((sm["rotation"], sm["per_tick"], sm["tracked"]), (len(H.ROTATION), 30, 30))
        self.assertEqual(sm["failing"][H.ROTATION[0]]["detail"], "HTTP 403 (expected 204)")
        self.assertFalse(sm["down"])


if __name__ == "__main__":
    unittest.main()
