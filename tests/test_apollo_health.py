"""Apollo health check (Jai, 23 Oct 2026): DOWN after two bad runs, one email; UP once; never raises.
Widened (Jai, 26 Oct 2026 — audit): only the expected answer is healthy (a 403 is not), every
page-called function + 7 inbound endpoints in rotation, 30 a run, and one function failing 3
checks in a row is its own alarm. Review fix (Jai, 26 Oct 2026 — audit review): the DOWN alarm reads
the same 5 key functions every run again — judged on the rotating 30 it flapped DOWN/back in a
partial outage — and "back" needs two good runs."""
import math
import os
import random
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

# The 71 rotation functions that declared GRAPH_SECRETS in functions/index.js on 26 Oct 2026 (45% of
# the 157, 4 of the 5 key ones) — a Graph secret version disabled would break exactly these. The
# reviewer's partial outage: the slice-judged alarm sent 12 emails in 4 hours, all DOWN/back pairs.
GRAPH_SECRETS_26OCT = [
    "sendKeyDatesEmail", "sendItaEmail", "sendFsoEmail", "sendServeEmail", "sendOsGraphEmail",
    "sharePointListing", "uploadSdForm", "uploadSearchDoc", "uploadMatterDoc", "sendDutyStatement",
    "sendWelcomeEmail", "sendTransferEmail", "sharePointFolder", "actNextStepsUpload", "adjCertRead",
    "adjPexaCompare", "adjSheetMake", "contractPrepBuild", "contractPrepOwnerBuilder", "contractPrepReadNotice",
    "contractPrepSend", "crBook", "crBookClient", "crClientDraft", "crEmailContracts", "crEmailSend",
    "crPickContract", "crSend", "eftReqCreate", "eftReqDelete", "eftReqPaid", "eftReqReceiptEmail",
    "findQuestionnaire", "frcgwReuse", "generateRequisitions", "nameDealing", "notifySearchesReceived",
    "osAdjRead", "postSettlementUpload", "removeMatterDoc", "removeSearchDoc", "salesRecordOutlook",
    "searchesReceivedCheck", "sendActNextSteps", "sendAmendmentsClientEmail", "sendBankCallBackEmail",
    "sendBankReuseEmail", "sendClientCommentReply", "sendFrcgwChase", "sendFrcgwCopyRequest",
    "sendFrcgwNameMismatch", "sendLandTaxEmail", "sendLinkedFsoEmail", "sendOsAdjQueries", "sendOsNotice",
    "sendPostSettlementEmail", "sendSalesEmail", "sendSearchOrder", "sendTrustDeedRequest", "setContractLink",
    "sharePointLinkSave", "stampDutyReview", "transferDocUpload", "trustDeedReuse", "uploadContract",
    "uploadDischargeDoc", "uploadFrcgwCert", "uploadS47Cert", "uploadTrustDeed", "questionnaireIngest",
    "voiCaStatus",
]


def fresh():
    return {"bad_runs": 0, "good_runs": 0, "down": False, "since": None, "last": None, "cursor": 0, "fns": {}}


def outage(failset, ticks=48):
    """`failset` answering 500 for `ticks` runs (4 hours) → (graph, state, events by run)."""
    g, s, codes = FakeGraph(), fresh(), {n: 500 for n in failset}
    events = [H.tick(g, f"t{i}", FakeSession(codes), s) for i in range(ticks)]
    return g, s, events


def named_in(mails, prefix):
    """Every function named in the one-function emails whose subject starts with `prefix`."""
    out = []
    for m in mails:
        if m["subject"].startswith(prefix):
            out += [n for n in H.ROTATION if f"<td style='padding:2px 12px 2px 0;vertical-align:top'>{n}</td>" in m["html"]]
    return out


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

    def test_a_tick_checks_the_key_5_and_its_batch_once_each(self):
        g, s = FakeGraph(), fresh()
        sess = FakeSession({})
        H.tick(g, "t1", sess, s)                     # the first 30 hold the key 5: each checked once
        self.assertEqual(sorted(n for _, n in sess.calls), sorted(H.ROTATION[:H.PER_TICK]))
        sess = FakeSession({})
        H.tick(g, "t2", sess, s)                     # the next 30 do not: the key 5 on top, every run
        self.assertEqual(sorted(n for _, n in sess.calls), sorted(H.ROTATION[H.PER_TICK:2 * H.PER_TICK] + H.KEY_CHECKS))
        self.assertEqual(H.summary(s)["tracked"], 2 * H.PER_TICK)   # the key 5's extra checks are not counted twice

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
        self.assertEqual(H.tick(g, "t3", FakeSession({}), s), [])          # one good run is not back yet
        self.assertEqual(H.tick(g, "t4", FakeSession({}), s), ["up"])
        self.assertEqual(H.tick(g, "t5", FakeSession({}), s), [])
        self.assertEqual([m["subject"][:1] for m in g.sent], ["🔴", "✅"])
        self.assertIn("t2", g.sent[1]["html"])
        self.assertEqual(g.sent[1]["subject"], "✅ Apollo is back — functions answering again")

    def test_back_needs_two_good_runs_in_a_row(self):
        g, s = FakeGraph(), fresh()
        H.tick(g, "t1", FakeSession(ALL_500), s)
        H.tick(g, "t2", FakeSession(ALL_500), s)
        for i, codes in enumerate(({}, ALL_500, {}, ALL_500, {}, ALL_500)):  # good, bad, good, bad …: still down
            self.assertEqual(H.tick(g, f"f{i}", FakeSession(codes), s), [])
        self.assertTrue(s["down"])
        self.assertEqual(H.tick(g, "g1", FakeSession({}), s), [])
        self.assertEqual(H.tick(g, "g2", FakeSession({}), s), ["up"])
        self.assertEqual(len(g.sent), 2)

    def test_partial_outage_graph_secrets_one_down_no_flapping(self):
        # The reviewer's case: 4 of the 5 key functions in it, so one DOWN after two runs and it stays
        # down — no false "back", no second DOWN, and the one-function alarm held (DOWN covers it).
        g, s, events = outage(GRAPH_SECRETS_26OCT)
        self.assertEqual([(i, e) for i, e in enumerate(events) if e], [(1, ["down"])])
        self.assertEqual(len(g.sent), 1)
        self.assertTrue(s["down"])
        second = H.ROTATION[H.PER_TICK:2 * H.PER_TICK]                  # what the DOWN run checked besides the 5
        others = [n for n in second if n in GRAPH_SECRETS_26OCT]
        down = g.sent[0]["html"]
        self.assertIn(f"{len(others)} of the {len(second)} other functions checked this run failed too: "
                      + ", ".join(others), down)
        self.assertEqual(set(H.summary(s)["failing"]), set(GRAPH_SECRETS_26OCT))   # counted through the outage

    def test_partial_outages_never_flap(self):
        # 45–60% of Apollo broken, 40 random sets, 4 hours each: at most one DOWN and never a "back"
        # while nothing was fixed; every broken function is under that DOWN or named in exactly one
        # one-function email; nothing healthy is named; a short burst of email, not a stream.
        rnd = random.Random(26)
        cap = 1 + math.ceil(len(H.ROTATION) / H.PER_TICK) + 1
        for frac in (0.45, 0.5, 0.55, 0.6):
            for _ in range(10):
                failset = rnd.sample(H.ROTATION, round(len(H.ROTATION) * frac))
                g, s, events = outage(failset)
                flat = [e for ev in events for e in ev]
                self.assertLessEqual(flat.count("down"), 1, failset)
                self.assertNotIn("up", flat, failset)
                self.assertNotIn("recovered", flat, failset)
                self.assertLessEqual(len(g.sent), cap, failset)
                named = named_in(g.sent, "🔴 Apollo: ")
                self.assertEqual(len(named), len(set(named)), failset)          # nobody named twice
                self.assertLessEqual(set(named), set(failset), failset)
                if "down" in flat:
                    self.assertTrue(s["down"])
                    self.assertGreaterEqual(len(set(failset) & set(H.KEY_CHECKS)) * 2, len(H.KEY_CHECKS))
                else:
                    self.assertEqual(set(named), set(failset), failset)

    def test_back_email_names_what_this_run_still_sees_failing(self):
        g, s = FakeGraph(), fresh()
        for i in range(8):                                   # everything down long enough to check all 157
            H.tick(g, f"d{i}", FakeSession(ALL_500), s)
        rot2 = H.ROTATION + H.ROTATION
        u0 = rot2[s["cursor"]:s["cursor"] + H.PER_TICK]
        u1 = rot2[(s["cursor"] + H.PER_TICK) % len(H.ROTATION):][:H.PER_TICK]   # the run that says "back"
        plain = [n for n in u1 if n not in H.KEY_CHECKS]
        still = {plain[0]: 403, plain[-1]: 404}
        H.tick(g, "u0", FakeSession(still), s)               # the key 5 back (the recreate's first lane) …
        self.assertEqual(H.tick(g, "u1", FakeSession(still), s), ["up"])   # … two runs in a row
        back = g.sent[1]
        self.assertEqual(back["subject"], "✅ Apollo is back — 2 functions still failing")
        self.assertIn(f"2 of the {len(set(u1) - set(H.KEY_CHECKS))} other functions checked this run", back["html"])
        listed = [n for n in named_in([back], "✅") if n not in H.KEY_CHECKS]   # the key 5's own rows aside
        self.assertEqual(sorted(listed), sorted(still))       # only these: not the outage's stale failures
        self.assertIn("Invoker", back["html"])
        self.assertNotIn(u0[1], listed)
        self.assertEqual(set(H.summary(s)["failing"]), set(still))        # afresh from "back", this run counted

    def test_counted_while_down_named_only_after_back(self):
        g, s = FakeGraph(), fresh()
        for i in range(12):
            H.tick(g, f"d{i}", FakeSession(ALL_500), s)
        self.assertTrue(s["down"])
        self.assertEqual(len(H.summary(s)["failing"]), len(H.ROTATION))   # the look by hand sees them all
        self.assertEqual(len(g.sent), 1)                                   # but only the DOWN email went

    def test_a_held_name_goes_out_on_its_next_check(self):
        # The key 5 blip bad on the very run a function reaches 3 failures: held (a DOWN may be coming);
        # no DOWN came, so it is named on its next check.
        g, s = FakeGraph(), fresh()
        name = "sendSalesEmail"
        _, i = checks_of(name, s, g, {name: 403}, 2)
        while name not in (H.ROTATION + H.ROTATION)[s["cursor"]:s["cursor"] + H.PER_TICK]:
            H.tick(g, f"x{i}", FakeSession({name: 403}), s)
            i += 1
        blip = {n: 500 for n in H.KEY_CHECKS}
        blip[name] = 403
        self.assertEqual(H.tick(g, f"x{i}", FakeSession(blip), s), [])
        self.assertEqual(s["fns"][name]["fails"], 3)
        events, _ = checks_of(name, s, g, {name: 403}, 1, i + 1)
        self.assertEqual(events, ["failing"])
        self.assertIn(name, g.sent[-1]["subject"])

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
        H.tick(g, "up0", FakeSession({}), s)
        self.assertEqual(H.tick(g, "up1", FakeSession({}), s), ["up"])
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
