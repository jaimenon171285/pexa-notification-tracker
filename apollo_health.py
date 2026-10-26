"""Apollo health check — an alarm that lives OUTSIDE Google (Jai, 23 Oct 2026).

On 23 Oct 2026 Google stopped starting Apollo's Cloud Functions at 8:15am. Every
function answered 500 in 0 s and staff found out by email ~90 minutes later. A
check inside Google would have gone down with it, so this one runs here, on the
Render tracker, every 5 minutes.

Each check is a CORS preflight (OPTIONS) to a function the portal pages call.
A healthy function answers 204 from the CORS layer in front of Apollo's code
(every page-called function is `cors: true`) — no email, no write, nothing run
but the preflight. Two runs in a row with most checks failing = DOWN: one email
to Jai (Cc teams@), and one more when it is back. Nothing in between, so a long
outage is not a flood.

Widened after the 26 Oct audit (Jai, 26 Oct 2026 — audit). The 23 Oct recreate
left 4 functions private for 3 days (every call refused with 403 "not
authenticated") and this alarm stayed quiet: it counted anything under 500 as
healthy, only alarmed when most of its 5 checks failed, and none of the 4 was
on its list. Now:
  - only the answer we expect is healthy: 2xx for a preflight; a 403 (not
    public), 404 (not deployed), 5xx or no answer is a failure;
  - every page-called function (PAGE_CHECKS) and the 7 inbound endpoints
    (INBOUND_CHECKS) are checked in rotation, 30 a run, so each one about
    every 25 minutes;
  - any ONE function failing 3 checks in a row is its own alarm (one email
    naming it, one more when it answers again) — the DOWN alarm above stays
    for a platform-wide outage.
  - the DOWN alarm reads the same 5 key functions (KEY_CHECKS) every run, on
    top of the 30, as it did on 23 Oct; the 30 drive only the one-function
    alarm. Judged on the 30 instead, a partial outage (about half of Apollo
    broken, e.g. a Graph secret disabled) flapped DOWN/back every ~25 minutes
    with false "back" emails, and each DOWN reset the one-function counts so
    no function was ever named (review, 26 Oct 2026). "Back" now needs two
    good runs in a row; both emails name what this run's 30 still see failing,
    and the counts carry on through an outage (afresh from "back").

The fixes are in the emails: a platform outage — delete and recreate the
functions (`node tools/recreate-functions.js` in the ITA Page repo); one
function refused with 403 — make it public again (allUsers as Cloud Run
Invoker on its service, the 26 Oct fix).
"""
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

BASE = "https://australia-southeast1-post-exchange-lw-platform.cloudfunctions.net"
ORIGIN = "https://post-exchange-lw-platform.web.app"

# Every onRequest function the portal pages call: the names after cloudfunctions.net/
# or a page's FN base (`${FN}/name`, FN + '/name') in ITA Page/*.html — 150 on 26 Oct
# 2026, all `cors: true`, so a preflight never reaches Apollo's code. What staff hit
# all day comes first (tools/recreate-functions.js FIRST). Add a page's new function
# here when it ships, or it is never checked.
PAGE_CHECKS = [
    "sendKeyDatesEmail", "sendItaEmail", "sendFsoEmail", "sendServeEmail", "sendOsGraphEmail",
    "actionstepLookup", "sharePointListing", "voiHistory", "uploadSdForm", "uploadSearchDoc", "uploadMatterDoc",
    "sendDutyStatement", "sendWelcomeEmail", "sendTransferEmail", "keyDatesFlip", "sharePointFolder",
    "matterDocUrl", "sdFormUrl", "searchDocUrl", "abrLookup", "actionstepFileNote", "actionstepFileNotes",
    "actionstepMarkBankInvited", "actionstepMarkIntakeSent", "actionstepMarkItaSent",
    "actionstepMarkPexaFollowup", "actionstepMarkPexaTasks", "actionstepMarkSdReceived",
    "actionstepMarkVendorForms", "actionstepSyncToPortal", "actNextStepsForm", "actNextStepsUpload",
    "adjCertRead", "adjPexaCompare", "adjRequestClause", "adjSave", "adjSheetMake", "amendmentsRead",
    "applyTitleRead", "bankVerifiedAlert", "conditionProgressAdd", "contractPrepBuild", "contractPrepFile",
    "contractPrepOwnerBuilder", "contractPrepReadNotice", "contractPrepSend", "contractUrl", "crBook",
    "crBookClient", "crClientDraft", "crContractPage", "crEmailContracts", "crEmailSave", "crEmailSend",
    "crEmailTemplate", "crPickContract", "crPreview", "crReadStart", "crReadStatus", "crSave", "crSend",
    "crSignIn", "crState", "crTestMatter", "crUploadContract", "crVerify", "dischargeDocUrl",
    "dutyFormsPreview", "dutyImport", "dutyStatementCheck", "eftReqCreate", "eftReqDelete", "eftReqFile",
    "eftReqLoaded", "eftReqPaid", "eftReqReceipt", "eftReqReceiptEmail", "exchangeAssign", "exchangeBoard",
    "extractAgentInvoice", "extractPaymentDirection", "extractPexaAdjustments", "findQuestionnaire",
    "flipSearchFields", "frcgwCertUrl", "frcgwReuse", "frcgwReuseCheck", "generateGstNotice",
    "generateRequisitions", "masterDataConfirmed", "matterTaskNotify", "missedCallCreate", "missedCallUpdate",
    "nameDealing", "notifySearchesReceived", "osAdjRead", "osAdjSave", "paymentDirectionsSet",
    "physicalSettlementSet", "physicalsList", "postSettlementUpload", "pushSearchDisbursements",
    "readPexaTitle", "removeContract", "removeMatterDoc", "removeSearchDoc", "s47CertUrl", "salesMarkLost",
    "salesRecordOutlook", "salesStepSync", "salesVoid", "salesWon", "searchesEarlierSettlement", "searchesLog",
    "searchesReceivedCheck", "searchesToOrder", "searchExtraBilling", "sendActNextSteps",
    "sendAmendmentsClientEmail", "sendBankCallBackEmail", "sendBankReuseEmail", "sendClientCommentReply",
    "sendFrcgwChase", "sendFrcgwCopyRequest", "sendFrcgwNameMismatch", "sendLandTaxEmail", "sendLinkedFsoEmail",
    "sendOsAdjQueries", "sendOsNotice", "sendPostSettlementEmail", "sendSalesEmail", "sendSearchOrder",
    "sendTrustDeedRequest", "setContractLink", "sharePointLinkSave", "sheetAdjNote", "stampDutyReview",
    "terminateContract", "transferDocUpload", "trustDeedReuse", "trustDeedReuseCheck", "trustDeedUrl",
    "uploadContract", "uploadDischargeDoc", "uploadFrcgwCert", "uploadS47Cert", "uploadTrustDeed", "uploadTtb",
    "voiCaPrefill", "voiNoteSave",
]
# Endpoints other systems post INTO Apollo. These are `cors: false`, so the check is a
# bare GET (no token, no body), and healthy means Apollo itself refused it: each one's
# first line answers 405 to anything but a POST, or 401 with no token — checked in
# functions/index.js on 26 Oct 2026 — before it reads, writes or sends anything.
INBOUND_CHECKS = {
    "createWorkspaceFromEmail": "the PE Portal tracker's new matters",
    "ingestPexaNotification": "PEXA notifications from this tracker",
    "importPexaSettlements": "the PEXA settlements report",
    "pipedriveWebhook": "Pipedrive sales leads",
    "xeroInvoiceIngest": "Xero invoices",
    "questionnaireIngest": "website questionnaires",
    "voiCaStatus": "VOI + CA status from LiveSign",
}
INBOUND_OK = (400, 401, 405)
ROTATION = PAGE_CHECKS + list(INBOUND_CHECKS)
# The platform alarm's 5, checked EVERY run (and by the look by hand) — a fixed set, so a
# partial outage gets one steady verdict, not a different one per slice (Jai, 26 Oct 2026 — audit review)
KEY_CHECKS = ["sendKeyDatesEmail", "sendItaEmail", "sendFsoEmail", "uploadSdForm", "actionstepLookup"]
PER_TICK = 30           # rotation checks a run: 157 / 30 → each function about every 25 minutes
WORKERS = 10            # checks at once, so 35 (the 5 + 30) that all time out still finish in ~1.5 minutes
ALERT_TO = ["jai@legalworld.com.au"]
ALERT_CC = ["teams@legalworld.com.au"]
ALERT_FROM = "jai@legalworld.com.au"
DOWN_AFTER = 2          # consecutive bad runs before the platform alarm
UP_AFTER = 2            # consecutive good runs before "back" — one good run between bad ones is not back
FAIL_AFTER = 3          # consecutive failed checks of ONE function before its alarm
TIMEOUT = 20            # seconds per check (a cold start can take a few)
# The one-function emails (new 26 Oct 2026). Staff-only (Jai, Cc teams@), one when a
# function reaches FAIL_AFTER and one when it answers again. Off ("0"/"off") = the
# failures are still tracked and shown on GET /api/apollo-health, and logged, but
# nobody is emailed.
FUNCTION_ALERTS = os.getenv("APOLLO_HEALTH_FUNCTION_ALERTS", "on").strip().lower() not in ("0", "off", "false", "no")

_state = {"bad_runs": 0, "good_runs": 0, "down": False, "since": None, "last": None, "cursor": 0, "fns": {}}


def check_one(name, session=requests):
    """→ (ok, detail). ok = exactly the answer a working function gives: a preflight
    answered 2xx, or an inbound endpoint refusing a bare GET with 400/401/405."""
    url = f"{BASE}/{name}"
    try:
        if name in INBOUND_CHECKS:
            r = session.get(url, timeout=TIMEOUT, allow_redirects=False)
            ok, want = r.status_code in INBOUND_OK, "400/401/405"
        else:
            r = session.options(url, timeout=TIMEOUT, allow_redirects=False, headers={
                "Origin": ORIGIN, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type"})
            ok, want = 200 <= r.status_code < 300, "204"
        return (ok, f"HTTP {r.status_code}" if ok else f"HTTP {r.status_code} (expected {want})")
    except requests.RequestException as e:
        return (False, f"no answer ({type(e).__name__})")


def _verdict(results):
    """{name: (ok, detail)} → {bad, failed, results, checked}."""
    failed = [n for n, (ok, _) in results.items() if not ok]
    bad = len(failed) * 2 > len(results)        # most of them failing, not one hiccup
    return {"bad": bad, "failed": failed, "results": {n: d for n, (_, d) in results.items()}, "checked": len(results)}


def run_checks(names=None, session=requests):
    """Check `names` (default: the 5 key ones) at once, each once → {bad, failed, results, checked}."""
    names = list(dict.fromkeys(names or KEY_CHECKS))
    with ThreadPoolExecutor(max_workers=max(1, min(WORKERS, len(names)))) as pool:
        outs = list(pool.map(lambda n: check_one(n, session), names))
    return _verdict(dict(zip(names, outs)))


def part(run, names):
    """The checks of `names` out of one run, judged on their own — so the key 5 and the
    rotation's 30 are checked together (once each) but alarm apart (Jai, 26 Oct 2026 — audit review)."""
    failed = set(run["failed"])
    return _verdict({n: (n not in failed, run["results"][n]) for n in names if n in run["results"]})


def next_batch(state=None):
    """The next PER_TICK names of the rotation, wrapping round."""
    s = _state if state is None else state
    i = s.get("cursor", 0) % len(ROTATION)
    s["cursor"] = (i + PER_TICK) % len(ROTATION)
    return (ROTATION + ROTATION)[i:i + min(PER_TICK, len(ROTATION))]


def step(run, now_iso, state=None):
    """The platform alarm: one run's KEY_CHECKS → 'down' | 'up' | None. Only says what is
    due — settle() records it once the email has gone, so a failed send is tried again.
    Back = UP_AFTER good runs in a row (Jai, 26 Oct 2026 — audit review)."""
    s = _state if state is None else state
    s["last"] = {"at": now_iso, **run}
    if run["bad"]:
        s["bad_runs"] += 1
        s["good_runs"] = 0
        return "down" if not s["down"] and s["bad_runs"] >= DOWN_AFTER else None
    s["bad_runs"] = 0
    s["good_runs"] = s.get("good_runs", 0) + 1
    return "up" if s["down"] and s["good_runs"] >= UP_AFTER else None


def step_functions(run, now_iso, state=None, hold=False):
    """The one-function alarm, from this run's rotation checks → (failing, recovered):
    names that have just failed FAIL_AFTER checks in a row, and alarmed names answering
    again. Always counted (so GET /api/apollo-health shows them during an outage too);
    held while the platform is down or `hold` (this run's key checks mostly failing) —
    the DOWN email covers that, and a held name goes out on its next check."""
    s = _state if state is None else state
    fns = s.setdefault("fns", {})
    failing, recovered = [], []
    for n, detail in run["results"].items():
        f = fns.setdefault(n, {"fails": 0, "since": None, "detail": "", "at": None, "alerted": False})
        f["detail"], f["at"] = detail, now_iso
        if n not in run["failed"]:
            f["fails"], f["since"] = 0, None
            if f["alerted"]:
                recovered.append(n)
            continue
        f["fails"] += 1
        f["since"] = f["since"] or now_iso
        if not f["alerted"] and f["fails"] >= FAIL_AFTER:
            failing.append(n)
    if s["down"] or hold:
        return [], []
    return failing, recovered


def settle(event, now_iso, state=None, names=()):
    """Record an alarm whose email has gone (or that is report-only)."""
    s = _state if state is None else state
    if event == "down":
        s["down"], s["since"] = True, now_iso
    elif event == "up":
        s["down"] = False
        # Tracked afresh now it is back, so the outage is not counted against each one. Was
        # done at DOWN; at "back" the counts stay on GET /api/apollo-health through the
        # outage (Jai, 26 Oct 2026 — audit review).
        s["fns"] = {}
    else:
        for n in names:
            s["fns"][n]["alerted"] = event == "failing"


def hint_for(name, detail):
    """What to do about one failed check, in a line."""
    if "HTTP 403" in detail:
        return ("Google refused the call before Apollo ran — the function is not public. Make it public again: "
                "allUsers as Cloud Run Invoker on its service (the 26 Oct fix; node tools/health-check.js --fix "
                "in the ITA Page repo does it where that tool exists).")
    if "HTTP 404" in detail:
        return f"Not deployed (deleted or renamed) — deploy it by name: firebase deploy --only functions:{name}"
    if "no answer" in detail or detail.startswith("HTTP 5"):
        return f"Not starting — recreate just this one: node tools/recreate-functions.js --only {name}"
    if name in INBOUND_CHECKS and detail.startswith("HTTP 2"):
        return "Accepted a request with no token — check its sign-in before anything else."
    return "An answer it never gives when working — look at its logs."


def _table(rows):
    td = "<td style='padding:2px 12px 2px 0;vertical-align:top'>"
    cells = "".join("<tr>" + "".join(td + str(c) + "</td>" for c in r) + "</tr>" for r in rows)
    return f"<table style='font-size:13px;border-collapse:collapse'>{cells}</table>"


FOOTER = ("<p style='font-size:12px;color:#888'>— Apollo health check, from the Render tracker (outside Google): "
          f"the {len(KEY_CHECKS)} key functions and {PER_TICK} others every 5 minutes, each one about every 25 minutes</p>")


def email_for(event, run, state, rot=None):
    """The platform email. `run` = this run's KEY_CHECKS; `rot` = this run's rotation checks —
    the other functions failing in them are named (Jai, 26 Oct 2026 — audit review)."""
    rot = rot or {"results": {}, "failed": []}
    others = {n: rot["results"][n] for n in rot["failed"] if n not in run["results"]}
    n_o, n_c = len(others), len([n for n in rot["results"] if n not in run["results"]])
    rows = [(n, d, hint_for(n, d) if n in run["failed"] else "") for n, d in run["results"].items()]
    if event == "down":
        subject = "🔴 Apollo is DOWN — functions not answering"
        lead = ("Most of Apollo's key functions are not answering (two checks in a row, 5 minutes apart). "
                "Staff will see 'Failed to fetch' / 'the connection dropped' on sends and uploads.")
        todo = ("<p><b>What fixed it on 23 Oct 2026:</b> delete and recreate the functions — in the ITA Page repo run "
                "<code>node tools/recreate-functions.js</code> (portal functions first; about 15 minutes until staff can send again). "
                "Check first that hosting and Firestore are fine and Google has no published outage. If most rows say "
                "403, the functions are running but not public — fix their access instead of recreating them.</p>")
        if others:
            todo += (f"<p>{n_o} of the {n_c} other functions checked this run failed too: {', '.join(others)}. "
                     "GET /api/apollo-health on the tracker lists every function failing.</p>")
    else:
        still = len(run["failed"]) + n_o
        subject = ("✅ Apollo is back — functions answering again" if not still else
                   f"✅ Apollo is back — {still} function{'' if still == 1 else 's'} still failing")
        lead = (f"Apollo's key functions are answering again, two checks in a row "
                f"(down since {_when(state.get('since'))}).")
        todo = ("" if not others else
                f"<p><b>Still failing — {n_o} of the {n_c} other functions checked this run.</b> The rest are checked "
                f"again within about 25 minutes; one that fails {FAIL_AFTER} checks in a row from now gets its own email.</p>"
                + _table([("<b>Function</b>", "<b>Last answer</b>", "<b>What to do</b>")]
                         + [(n, d, hint_for(n, d)) for n, d in others.items()]))
    html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'><p>{lead}</p>"
            f"{_table(rows)}{todo}{FOOTER}</div>")
    return subject, html


def _when(iso):
    """'Mon 26 Oct 10:15am' in Sydney time, or the text as given."""
    try:
        t = datetime.fromisoformat(iso).astimezone(ZoneInfo("Australia/Sydney"))
        return t.strftime("%a %d %b %I:%M%p").replace("AM", "am").replace("PM", "pm")
    except Exception:       # not a time (tests), or no zone data — the text will do
        return iso or "?"


def function_email_for(event, names, state):
    """One email for every function that went wrong (or came right) in the same run."""
    fns = state["fns"]
    named = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    inbound = [n for n in names if n in INBOUND_CHECKS]
    one = len(names) == 1
    if event == "failing":
        subject = f"🔴 Apollo: {len(names)} function{'' if one else 's'} not answering — {named}"
        lead = (f"{'This has' if one else 'These have'} failed {FAIL_AFTER} checks in a row (about an hour) while the rest "
                f"of Apollo answers normally. Staff using {'it' if one else 'them'} will see 'Failed to fetch' or a refusal"
                + ("; inbound, so nothing comes in from: " + ", ".join(INBOUND_CHECKS[n] for n in inbound) if inbound else "")
                + f". Whatever {'it sends or records' if one else 'they send or record'} (alerts, Actionstep notes) "
                "has not happened since — check what was missed.")
        rows = [("<b>Function</b>", "<b>Last answer</b>", "<b>Failing since</b>", "<b>What to do</b>")] + [
            (n, fns[n]["detail"], _when(fns[n]["since"]), hint_for(n, fns[n]["detail"])) for n in names]
    else:
        subject = f"✅ Apollo: answering again — {named}"
        lead = f"{'This is' if one else 'These are'} answering normally again. Check what was missed while down."
        rows = [(n, fns[n]["detail"]) for n in names]
    html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'><p>{lead}</p>"
            f"{_table(rows)}{FOOTER}</div>")
    return subject, html


def summary(state=None):
    """The alarm's state for GET /api/apollo-health — every function failing now."""
    s = _state if state is None else state
    fns = list(s.get("fns", {}).items())
    return {"down": s["down"], "since": s["since"], "bad_runs": s["bad_runs"], "good_runs": s.get("good_runs", 0),
            "key": (s.get("last") or {}).get("results"), "last_run": (s.get("last") or {}).get("at"),
            "rotation": len(ROTATION), "per_tick": PER_TICK, "tracked": len(fns), "function_alerts": FUNCTION_ALERTS,
            "failing": {n: {k: f[k] for k in ("fails", "since", "detail", "alerted")} for n, f in fns if f["fails"]}}


def _send(graph_client, subject, html):
    graph_client.send_email(ALERT_TO, subject, "", from_mailbox=ALERT_FROM, cc_emails=ALERT_CC, body_html=html)


def tick(graph_client, now_iso, session=requests, state=None):
    """One scheduled run: check the 5 key functions and the next 30 (each once), advance
    both alarms — the platform one on the 5, the one-function one on the 30 — email on a
    change → the events emailed (or recorded report-only). Never raises."""
    s = _state if state is None else state
    sent = []
    try:
        batch = next_batch(s)
        both = run_checks(KEY_CHECKS + batch, session)
        key, rot = part(both, KEY_CHECKS), part(both, batch)
        event = step(key, now_iso, s)
        if event:
            try:
                _send(graph_client, *email_for(event, key, s, rot))
                settle(event, now_iso, s)
                sent.append(event)
                logger.warning("apollo_health: %s emailed (%s failed)", event, ", ".join(key["failed"]) or "none")
            except Exception as e:      # not recorded, so the next run tries again
                logger.error("apollo_health: %s email failed: %s", event, e)
        failing, recovered = step_functions(rot, now_iso, s, hold=key["bad"])
        for ev, names in (("failing", failing), ("recovered", recovered)):
            if not names:
                continue
            try:
                if FUNCTION_ALERTS:
                    _send(graph_client, *function_email_for(ev, names, s))
                settle(ev, now_iso, s, names)
                sent.append(ev)
                logger.warning("apollo_health: %s %s: %s", ev, "emailed" if FUNCTION_ALERTS else "(report only)", ", ".join(names))
            except Exception as e:
                logger.error("apollo_health: %s email failed: %s", ev, e)
        return sent
    except Exception as e:      # the alarm must never take the tracker down
        logger.error("apollo_health: tick failed: %s", e)
        return sent
