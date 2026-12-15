import os
import hmac
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from flask import Flask, render_template, jsonify, request, make_response
from apscheduler.schedulers.background import BackgroundScheduler

from database import init_db, get_notifications, get_notification, update_notification_status, \
    update_notification_assignment, add_note, get_stats, insert_notification, \
    update_emailed_info, get_overdue_emailed_tasks, mark_reminder_sent, \
    get_all_reviewed_emailed_tasks, reset_reminder_sent, get_auto_push_eligible
from email_parser import parse_pexa_email
import requests

# ── Push each notification to Apollo ─────────────────────────────────────────
#
# Apollo shows PEXA conversations on the matter itself, so you can see what the
# other side said without leaving it. We PUSH rather than let Apollo pull from
# /api/notifications: this service sleeps and restarts, and a conversation feed
# that is sometimes empty is worse than one that never claimed to be complete.
#
# Best effort by design. A failed push must never lose the notification or break
# the sync — the row is already in our own database, and the backfill endpoint
# below can replay anything Apollo missed.
APOLLO_INGEST_URL = os.getenv(
    "APOLLO_INGEST_URL",
    "https://australia-southeast1-post-exchange-lw-platform.cloudfunctions.net/ingestPexaNotification")
# Falls back to FIREBASE_WORKSPACE_TOKEN, which is already set here and is the
# same shared secret the ingest endpoint checks — the one this service already
# uses to call createWorkspaceFromEmail. One secret, already configured, rather
# than a second copy of it that can drift.
APOLLO_INGEST_TOKEN = os.getenv("APOLLO_INGEST_TOKEN", "") or os.getenv("FIREBASE_WORKSPACE_TOKEN", "")


def push_to_apollo(parsed):
    """Send one parsed notification to Apollo. Returns a short status string."""
    if not APOLLO_INGEST_TOKEN:
        return "no token"
    # The stored `summary` for a conversation is only "You have a new message
    # from X" — it says that somebody spoke, not what they said. The real line
    # ("List of requirements to achieve on time settlement") is in the body, and
    # _extract_pexa_message is what pulls it out for the spreadsheet. Apollo gets
    # the same thing, or the feed is strictly worse than the sheet it replaces.
    body = dict(parsed)
    try:
        body["message"] = _extract_pexa_message(
            body.get("full_body", "") or "",
            notification_type=body.get("notification_type", "") or "",
            subject=body.get("subject", "") or "",
        )
    except Exception as e:
        logger.warning("Apollo push: could not extract message: %s", e)
        body["message"] = ""
    # full_body is up to 5000 characters and Apollo does not store it — sending
    # it would be a wasted payload on every notification.
    body.pop("full_body", None)
    try:
        r = requests.post(
            APOLLO_INGEST_URL,
            params={"token": APOLLO_INGEST_TOKEN},
            json=body,
            timeout=20,
        )
        if r.status_code != 200:
            logger.warning("Apollo push HTTP %s for %s", r.status_code, parsed.get("matter_number"))
            return f"http {r.status_code}"
        return (r.json() or {}).get("status", "ok")
    except Exception as e:
        logger.warning("Apollo push failed for %s: %s", parsed.get("matter_number"), e)
        return "error"

from graph_client import GraphClient, ColourNotSet
import apollo_health
from workspace_creator import WorkspaceCreator

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

SYDNEY_TZ = ZoneInfo("Australia/Sydney")

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "dev-secret-change-me")

graph_client = GraphClient()
workspace_creator = WorkspaceCreator(graph_client)
last_sync_time = None
last_sync_status = "Never synced"
last_workspace_sync_time = None
last_workspace_sync_status = "Never synced"


def _now_sydney():
    """Get current time in Sydney timezone."""
    return datetime.now(SYDNEY_TZ)


def sync_emails():
    """Fetch new emails from Graph API, parse them, and store in database.
    After processing, moves emails to a 'Processed' subfolder to avoid duplicates.
    Always fetches ALL emails from the folder (no date filter) because processed
    emails are moved to the Processed subfolder, so only unprocessed emails remain."""
    global last_sync_time, last_sync_status
    try:
        # Always fetch ALL emails from the folder - no date filter needed.
        # Processed emails are moved to the "Processed" subfolder after import,
        # so only unprocessed emails remain in the main folder.
        logger.info("Fetching all emails from PEXA folder...")
        emails = graph_client.fetch_emails(since=None, max_results=100)

        new_count = 0
        moved_count = 0
        for email in emails:
            parsed = parse_pexa_email(
                email_id=email["id"],
                subject=email["subject"],
                body_html=email["body_html"],
                body_text=email["body_text"],
                received_at=email["received_at"],
                sender=email["sender_email"],
            )
            was_new = insert_notification(parsed)
            if was_new:
                new_count += 1
                # Onto the matter in Apollo. Only for genuinely new ones —
                # re-pushing a duplicate would be harmless (Apollo keys on the
                # email id) but pointless.
                push_to_apollo(parsed)

            # Move all processed emails (new or duplicate) to archive folder
            # This keeps the PEXA folder clean and prevents re-processing
            if graph_client.move_email_to_archive(email["id"]):
                moved_count += 1

        last_sync_time = _now_sydney()
        last_sync_status = f"OK - {new_count} new notifications"
        logger.info(f"Sync complete: {new_count} new notifications from {len(emails)} emails, {moved_count} moved to Processed")
        return new_count

    except Exception as e:
        last_sync_status = f"Error: {str(e)}"
        logger.error(f"Sync failed: {e}")
        return -1


def sync_workspaces():
    """Check the Post Exchange Automation folder for new Actionstep emails
    and auto-create portal workspaces for each one."""
    global last_workspace_sync_time, last_workspace_sync_status
    try:
        results = workspace_creator.sync()
        last_workspace_sync_time = _now_sydney()
        last_workspace_sync_status = (
            f"OK — {results['created']} created, {results['exists']} existed, "
            f"{results['errors']} errors"
        )
        return results
    except Exception as e:
        last_workspace_sync_status = f"Error: {str(e)}"
        logger.error(f"Workspace sync failed: {e}")
        return None


# --- Web Routes ---

@app.route("/")
def dashboard():
    return render_template("dashboard.html")


# --- API Routes ---

@app.route("/api/notifications")
def api_notifications():
    filters = {
        "category": request.args.get("category"),
        "status": request.args.get("status"),
        "matter_number": request.args.get("matter"),
        "search": request.args.get("search"),
        "date_from": request.args.get("date_from"),
        "date_to": request.args.get("date_to"),
        "limit": request.args.get("limit", type=int),
        "hide_closed": request.args.get("hide_closed"),
    }
    # Remove None values
    filters = {k: v for k, v in filters.items() if v is not None}
    notifications = get_notifications(filters if filters else None)
    return jsonify(notifications)


@app.route("/api/notifications/<int:notification_id>")
def api_notification_detail(notification_id):
    notification = get_notification(notification_id)
    if notification:
        return jsonify(notification)
    return jsonify({"error": "Not found"}), 404


@app.route("/api/notifications/<int:notification_id>/status", methods=["POST"])
def api_update_status(notification_id):
    data = request.json
    status = data.get("status")
    user = data.get("user", "Unknown")
    notes = data.get("notes")

    if status not in ("new", "reviewed", "actioned", "dismissed"):
        return jsonify({"error": "Invalid status"}), 400

    update_notification_status(notification_id, status, user, notes)
    return jsonify({"success": True})


@app.route("/api/notifications/<int:notification_id>/assign", methods=["POST"])
def api_assign(notification_id):
    data = request.json
    assigned_to = data.get("assigned_to")
    update_notification_assignment(notification_id, assigned_to)
    return jsonify({"success": True})


@app.route("/api/notifications/<int:notification_id>/note", methods=["POST"])
def api_add_note(notification_id):
    data = request.json
    note_text = data.get("note", "")
    user = data.get("user", "Unknown")
    if note_text:
        add_note(notification_id, note_text, user)
    return jsonify({"success": True})


@app.route("/api/stats")
def api_stats():
    stats = get_stats()
    stats["last_sync"] = last_sync_status
    stats["sync_interval_minutes"] = sync_interval
    if last_sync_time:
        stats["last_sync_time"] = last_sync_time.isoformat()
        next_sync = last_sync_time + timedelta(minutes=sync_interval)
        stats["next_sync_time"] = next_sync.isoformat()
    else:
        stats["last_sync_time"] = None
        stats["next_sync_time"] = None
    return jsonify(stats)


@app.route("/api/sync", methods=["POST"])
def api_sync():
    count = sync_emails()
    return jsonify({
        "success": count >= 0,
        "new_count": count,
        "status": last_sync_status,
    })


@app.route("/api/workspace-sync", methods=["POST"])
def api_workspace_sync():
    results = sync_workspaces()
    if results is None:
        return jsonify({"success": False, "status": last_workspace_sync_status})
    return jsonify({
        "success": True,
        "created": results["created"],
        "exists": results["exists"],
        "errors": results["errors"],
        "processed": results["processed"],
        "status": last_workspace_sync_status,
    })


@app.route("/api/debug-emails")
def api_debug_emails():
    """List emails in the Post Exchange Automation folder + search inbox/junk/all folders."""
    try:
        emails = workspace_creator.fetch_emails(max_results=20)
        inbox_hits = workspace_creator.search_inbox_for_actionstep(max_results=20)
        all_folder_search = workspace_creator.search_all_folders_for_actionstep(max_results=5)
        mailbox_search = workspace_creator.search_mailbox_for_actionstep(max_results=20)
        return jsonify({
            "success": True,
            "mailbox": workspace_creator.gc.mailbox,
            "folder_email_count": len(emails),
            "folder_emails": [
                {
                    "id": e["id"][:20] + "...",
                    "subject": e["subject"],
                    "has_body": bool(e.get("body_text") or e.get("body_html")),
                }
                for e in emails
            ],
            "inbox_recent": inbox_hits,
            "junk_deleted_archive": all_folder_search,
            "mailbox_search_actionstep": mailbox_search,
            "last_workspace_sync_status": last_workspace_sync_status,
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


@app.route("/api/keepalive")
def api_keepalive():
    """GET endpoint pinged by UptimeRobot every 5 min.
    Runs both syncs so they work even if APScheduler jobs have died."""
    notif_count = sync_emails()
    ws_results   = sync_workspaces()
    return jsonify({
        "ok": True,
        "notifications": notif_count,
        "workspaces": ws_results or {},
        "workspace_status": last_workspace_sync_status,
    })


@app.route("/api/connection")
def api_connection():
    status = graph_client.test_connection()
    return jsonify(status)


def _settlement_date_only(settlement_date_str):
    """Extract just the date portion from a settlement date string.
    E.g. '14/04/2026 02:30 PM AEST' -> '14/04/2026'"""
    import re as _re
    if not settlement_date_str:
        return "N/A"
    match = _re.match(r"(\d{1,2}/\d{1,2}/\d{4})", settlement_date_str)
    return match.group(1) if match else settlement_date_str


def _extract_pexa_message(full_body, notification_type="", subject=""):
    """Extract the actual message content from a PEXA notification.

    For Workspace Update / Workspace Invitation / Signing Required / Loan Proceeds / Mortgage Activity
    and similar non-message types: use the subject line (stripped of matter number prefix).

    For New Message types: extract the message between 'Subject:' and 'SUBSCRIBER REF' in the body."""
    import re as _re

    # For non-"New Message" types, the subject line is more useful
    non_message_types = ("workspace update", "workspace invitation", "signing required",
                         "loan proceeds created", "mortgage activity", "workspace status change",
                         "financial settlement", "lodgement", "lodgment")
    if notification_type and notification_type.strip().lower() in non_message_types:
        if subject:
            # Strip the matter number prefix like "71688 PURCHASE - " or "71688 PURCHASE: "
            cleaned = _re.sub(r"^\d+\s+(?:PURCHASE|SALE)\s*[-:]\s*", "", subject, flags=_re.IGNORECASE).strip()
            if cleaned and len(cleaned) > 5:
                if len(cleaned) > 300:
                    cleaned = cleaned[:297] + "..."
                return cleaned
        # Fall back to summary/body first line
        if full_body:
            first_line = full_body.split("\n")[0].strip()
            if first_line and len(first_line) > 5:
                if len(first_line) > 300:
                    first_line = first_line[:297] + "..."
                return first_line
        return ""

    # For "New Message" type: extract between Subject: and SUBSCRIBER REF / Note:
    if not full_body:
        return ""
    lines = full_body.split("\n")
    subject_idx = -1
    end_idx = len(lines)

    for i, line in enumerate(lines):
        stripped = line.strip().lower()
        if stripped.startswith("subject:") and subject_idx == -1:
            subject_idx = i
        if subject_idx >= 0 and i > subject_idx:
            if stripped.startswith("note:") and "sensitive data" in stripped:
                end_idx = i
                break
            if _re.match(r"^subscriber\s+ref", stripped):
                end_idx = i
                break

    if subject_idx >= 0:
        msg_lines = lines[subject_idx + 1:end_idx]
        while msg_lines and not msg_lines[0].strip():
            msg_lines.pop(0)
        while msg_lines and not msg_lines[-1].strip():
            msg_lines.pop()
        message = " ".join(l.strip() for l in msg_lines if l.strip())
        if len(message) > 300:
            message = message[:297] + "..."
        return message
    return ""


def _is_settlement_today_or_tomorrow(settlement_date_str):
    """Check if the settlement date is today or tomorrow."""
    import re as _re
    if not settlement_date_str:
        return False
    match = _re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", settlement_date_str)
    if not match:
        return False
    try:
        day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        settlement = datetime(year, month, day, tzinfo=SYDNEY_TZ)
        now = _now_sydney()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        diff_days = (settlement - today).total_seconds() / 86400
        return 0 <= diff_days <= 1
    except Exception:
        return False


def _is_settlement_urgent(settlement_date_str):
    """Check if the settlement date is within 3 days from now.
    Parses Australian format: '14/04/2026 02:30 PM AEST' or just '14/04/2026'."""
    import re as _re
    if not settlement_date_str:
        return False
    match = _re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", settlement_date_str)
    if not match:
        return False
    try:
        day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        settlement = datetime(year, month, day, tzinfo=SYDNEY_TZ)
        now = _now_sydney()
        diff = (settlement - now).total_seconds() / 86400  # days
        return 0 <= diff <= 3
    except Exception:
        return False


def _build_html_email(message, done_link="", settlement_date=""):
    """Convert a plain-text task message into an HTML email.
    Inside the PEXA message block, only the actual message content (between Subject:
    and Note:/SUBSCRIBER REF) is shown in red. Everything else is normal black text."""
    import re as _re

    urgent = _is_settlement_urgent(settlement_date)

    # Split out the PEXA message section
    pexa_pattern = r"(--- Full PEXA Message ---\s*\n)(.*?)(\n\s*--- End of Message ---)"
    match = _re.search(pexa_pattern, message, _re.DOTALL)

    if match:
        before = message[:match.start()]
        pexa_header = match.group(1).strip()
        pexa_content = match.group(2).strip()
        pexa_footer = match.group(3).strip()
        after = message[match.end():]

        # Within the PEXA content, find the actual message (between Subject: line
        # and Note:/SUBSCRIBER REF) and colour only that part red
        pexa_lines = pexa_content.split("\n")
        subject_idx = -1
        end_idx = len(pexa_lines)
        for i, line in enumerate(pexa_lines):
            stripped = line.strip().lower()
            if stripped.startswith("subject:") and subject_idx == -1:
                subject_idx = i
            if subject_idx >= 0 and i > subject_idx:
                if stripped.startswith("note:") and "sensitive data" in stripped:
                    end_idx = i
                    break
                if _re.match(r"^subscriber\s+ref", stripped):
                    end_idx = i
                    break

        # Build PEXA content with red message section
        if subject_idx >= 0:
            before_msg = pexa_lines[:subject_idx + 1]  # Up to and including Subject:
            msg_lines = pexa_lines[subject_idx + 1:end_idx]
            after_msg = pexa_lines[end_idx:]

            # Strip leading/trailing blank lines from the message
            while msg_lines and not msg_lines[0].strip():
                msg_lines.pop(0)
            while msg_lines and not msg_lines[-1].strip():
                msg_lines.pop()

            def _esc(t):
                return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

            before_msg_html = "<br>\n".join(_esc(l) for l in before_msg)
            msg_html = "<br>\n".join(_esc(l) for l in msg_lines)
            after_msg_html = "<br>\n".join(_esc(l) for l in after_msg)

            pexa_content_html = f"""{before_msg_html}
<br>
<div style="color: #cc0000; padding: 8px 0; margin: 4px 0;">
{msg_html}
</div>
{after_msg_html}"""
        else:
            # Couldn't find Subject: line — show entire PEXA content normally
            pexa_content_html = pexa_content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>\n")

        # Escape the surrounding text
        before_html = before.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>\n")
        after_html = after.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>\n")

        body_html = f"""{before_html}
<br><b>{pexa_header}</b><br><br>
{pexa_content_html}
<br><b>{pexa_footer}</b><br>
{after_html}"""
    else:
        # No PEXA section found — just convert the whole message
        body_html = message.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>\n")

    # Add urgent settlement warning banner at top if within 3 days
    urgent_banner = ""
    if urgent:
        safe_date = (settlement_date or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        urgent_banner = f"""<div style="background: #cc0000; color: white; padding: 14px 20px; border-radius: 8px; margin-bottom: 16px; text-align: center; font-size: 16px; font-weight: bold;">
⚠️ URGENT — SETTLEMENT DATE IS WITHIN 3 DAYS: {safe_date} ⚠️
</div>
"""

    # Add the "Mark as Done" button if we have a link
    if done_link:
        body_html += f"""<br>
<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">
<div style="text-align: center; margin: 20px 0; padding: 16px; background: #f0fff4; border: 2px solid #27ae60; border-radius: 8px;">
    <p style="font-size: 18px; font-weight: bold; color: #1a7a3a;">✅ PLEASE MARK THIS TASK AS COMPLETE</p>
    <a href="{done_link}" style="display: inline-block; background: #27ae60; color: white; padding: 14px 32px; font-size: 16px; font-weight: bold; text-decoration: none; border-radius: 8px; margin: 8px 0;">Click Here When Done</a>
    <p style="color: #333; font-size: 14px; font-weight: bold; margin-top: 14px;">You must click the button above once you have completed this task.</p>
    <p style="color: #cc0000; font-size: 13px; font-weight: bold; margin-top: 8px;">⚠️ If this task is not marked as complete within 24 hours, a reminder email will be sent automatically.</p>
</div>
<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">"""

    # Wrap in a basic HTML template — always black text, no bold
    return f"""<html>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
{urgent_banner}{body_html}
</body>
</html>"""


@app.route("/api/send-task", methods=["POST"])
def api_send_task():
    data = request.json
    notification_id = data.get("notification_id")
    to_email = data.get("to_email")  # Can be a single string or a list of strings
    subject = data.get("subject")
    message = data.get("message")
    from_user = data.get("from_user", "Unknown")

    # Normalise to_email to a list
    if isinstance(to_email, str):
        to_list = [e.strip() for e in to_email.split(",") if e.strip()]
    elif isinstance(to_email, list):
        to_list = [e.strip() for e in to_email if e.strip()]
    else:
        to_list = []

    if not to_list or not subject:
        return jsonify({"error": "At least one recipient and subject required"}), 400

    try:
        # Generate "Mark as Done" link if we have a notification ID
        done_link = ""
        settlement_date = ""
        if notification_id:
            token = generate_action_token(notification_id)
            base_url = request.host_url.rstrip("/")
            done_link = f"{base_url}/done/{notification_id}?token={token}"
            # Look up settlement date for urgent styling
            notif = get_notification(notification_id)
            if notif:
                settlement_date = notif.get("settlement_date", "") or ""

        # Build HTML email with PEXA message highlighted in bold red
        # If settlement is within 3 days, entire body will be red + bold
        html_body = _build_html_email(message, done_link, settlement_date=settlement_date)

        # Send via Graph API using the PEXA mailbox (HTML format)
        send_mailbox = os.getenv("SEND_FROM_MAILBOX", graph_client.mailbox)
        cc_address = os.getenv("CC_MAILBOX", "teams@legalworld.com.au")
        graph_client.send_email(to_list, subject, message, from_mailbox=send_mailbox, cc_emails=cc_address, body_html=html_body)

        # Add a note and auto-set status to "reviewed" (To Review)
        to_display = ", ".join(to_list)
        if notification_id:
            add_note(notification_id, f"Task emailed to {to_display} by {from_user} (with Mark as Done link)", from_user)
            update_notification_status(notification_id, "reviewed", from_user)
            # Track the first recipient for 24-hour reminder follow-up
            update_emailed_info(notification_id, to_display, datetime.utcnow().isoformat())

        logger.info(f"Task email sent to {to_display} for notification {notification_id} by {from_user} - status set to reviewed")
        return jsonify({"success": True})
    except Exception as e:
        logger.error(f"Failed to send task email: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/bulk-action", methods=["POST"])
def api_bulk_action():
    data = request.json
    ids = data.get("ids", [])
    action = data.get("action")
    user = data.get("user", "Unknown")

    if action not in ("reviewed", "actioned", "dismissed", "new"):
        return jsonify({"error": "Invalid action"}), 400

    for nid in ids:
        update_notification_status(nid, action, user)

    return jsonify({"success": True, "count": len(ids)})


# --- Mark as Done (from email link) ---

def generate_action_token(notification_id):
    """Generate a secure token for the 'Mark as Done' email link."""
    secret = app.secret_key or "fallback-secret"
    msg = f"done-{notification_id}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:20]


def verify_action_token(notification_id, token):
    """Verify a 'Mark as Done' token."""
    expected = generate_action_token(notification_id)
    return hmac.compare_digest(expected, token)


@app.route("/done/<int:notification_id>")
def mark_done_from_email(notification_id):
    """Handle the 'Mark as Done' link from task emails."""
    token = request.args.get("token", "")

    if not verify_action_token(notification_id, token):
        return make_response("""
        <!DOCTYPE html>
        <html><head><title>Invalid Link</title>
        <style>body{font-family:Arial,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;background:#f5f5f5}
        .card{background:white;padding:40px;border-radius:12px;box-shadow:0 2px 12px rgba(0,0,0,0.1);text-align:center;max-width:500px}
        h2{color:#e74c3c}p{color:#666}</style></head>
        <body><div class="card"><h2>Invalid Link</h2><p>This link is invalid or has expired. Please use the PEXA Tracker dashboard instead.</p></div></body></html>
        """, 403)

    notification = get_notification(notification_id)
    if not notification:
        return make_response("""
        <!DOCTYPE html>
        <html><head><title>Not Found</title>
        <style>body{font-family:Arial,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;background:#f5f5f5}
        .card{background:white;padding:40px;border-radius:12px;box-shadow:0 2px 12px rgba(0,0,0,0.1);text-align:center;max-width:500px}
        h2{color:#e74c3c}p{color:#666}</style></head>
        <body><div class="card"><h2>Notification Not Found</h2><p>This notification no longer exists.</p></div></body></html>
        """, 404)

    # Check if already actioned
    if notification["status"] == "actioned":
        return make_response(_build_done_page(notification, already_done=True), 200)

    # Mark as actioned
    update_notification_status(notification_id, "actioned", user="Via Email Link")
    add_note(notification_id, "Marked as done via email link", "Email Link")
    logger.info(f"Notification {notification_id} marked as done via email link")

    return make_response(_build_done_page(notification, already_done=False), 200)


def _build_done_page(notification, already_done=False):
    """Build a fun congratulations page with a random meme when tasks are marked done."""
    import random

    matter = notification["matter_number"]
    actioned_by = notification.get("actioned_by", "Unknown")
    actioned_at = notification.get("actioned_at", "Unknown")

    # Fun rotating meme GIFs - a mix of celebration & motivation
    memes = [
        "https://media.giphy.com/media/3o7abB06u9bNzA8lu8/giphy.gif",       # The Office - celebrate
        "https://media.giphy.com/media/l0MYt5jPR6QX5pnqM/giphy.gif",       # High five
        "https://media.giphy.com/media/xT0xezQGU5xCDJuCPe/giphy.gif",      # Thumbs up kid
        "https://media.giphy.com/media/3oEjHFOscgNwdSRRDy/giphy.gif",      # Success kid
        "https://media.giphy.com/media/26u4cqiYI30juCOGY/giphy.gif",       # Celebrate
        "https://media.giphy.com/media/l3q2Z6S6n38zjPswo/giphy.gif",       # You got this
        "https://media.giphy.com/media/fdyZ3qI0GVZC0/giphy.gif",           # Minion cheer
        "https://media.giphy.com/media/3oz8xRF0v9WMAUG1IQ/giphy.gif",      # Dwight celebrate
        "https://media.giphy.com/media/xUPGGDNsLvqsBOhuU0/giphy.gif",      # Cat thumbs up
        "https://media.giphy.com/media/l0HlMSVVw9zqmClLq/giphy.gif",       # Awesome
        "https://media.giphy.com/media/5GoVLqeAOo6PK/giphy.gif",           # Proud
        "https://media.giphy.com/media/YRuFixSNWFVcXaxpmX/giphy.gif",      # Great job
    ]
    meme_url = random.choice(memes)

    # Fun rotating messages
    messages = [
        "You're on fire today!",
        "Another one bites the dust!",
        "Keep smashing it!",
        "Legend status confirmed!",
        "Productivity level: BEAST MODE!",
        "That's how it's done!",
        "You make it look easy!",
        "Crushing it!",
        "Efficiency at its finest!",
        "One less thing to worry about!",
    ]
    fun_msg = random.choice(messages)

    if already_done:
        heading = "Thank you! Good Work on Marking Another One Done!"
        sub_text = f'<p style="color:#888;font-size:14px;margin-top:4px">Actioned by {actioned_by} at {actioned_at}</p>'
    else:
        heading = "Thank you! Good Work on Marking Another One Done!"
        sub_text = ""

    return f"""<!DOCTYPE html>
<html><head><title>Task Complete!</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
body{{font-family:Arial,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;background:linear-gradient(135deg,#667eea 0%,#764ba2 100%)}}
.card{{background:white;padding:40px 36px;border-radius:16px;box-shadow:0 8px 32px rgba(0,0,0,0.2);text-align:center;max-width:480px;width:90%;animation:popIn 0.4s ease}}
@keyframes popIn{{0%{{transform:scale(0.8);opacity:0}}100%{{transform:scale(1);opacity:1}}}}
.check{{font-size:72px;margin-bottom:8px}}
h2{{color:#27ae60;font-size:22px;margin:8px 0 4px}}
.fun-msg{{color:#6c5ce7;font-size:18px;font-weight:600;margin:8px 0 16px}}
.matter{{background:#f0fff4;padding:14px 20px;border-radius:10px;margin:16px 0;font-size:20px;font-weight:700;color:#1a7a3a;border:2px solid #27ae60}}
.meme{{margin:20px 0 12px;border-radius:12px;overflow:hidden;display:inline-block;box-shadow:0 4px 16px rgba(0,0,0,0.1)}}
.meme img{{max-width:100%;height:auto;max-height:280px;display:block}}
p{{color:#666;font-size:13px;line-height:1.5}}
</style></head>
<body><div class="card">
<div class="check">🎉</div>
<h2>{heading}</h2>
<div class="fun-msg">{fun_msg}</div>
<div class="matter">Matter #{matter}</div>
<div class="meme"><img src="{meme_url}" alt="Celebration meme"></div>
{sub_text}
</div></body></html>"""


# --- 24-Hour Reminder Check ---

def check_overdue_tasks():
    """Check for tasks emailed more than 24 hours ago that haven't been actioned.
    Sends a reminder email to the original recipient with the Mark as Done link
    and asks them to contact Sheriff/Jai if they need help."""
    try:
        logger.info("Running 24-hour overdue check...")
        overdue = get_overdue_emailed_tasks(hours=24)
        if not overdue:
            logger.info("Overdue check: no tasks need reminders right now")
            return
        logger.info(f"Found {len(overdue)} overdue task(s) needing reminders")

        # Base URL for Mark as Done links (no request context in scheduled jobs)
        base_url = os.getenv("APP_URL", "https://pexa-notification-tracker.onrender.com")
        send_mailbox = os.getenv("SEND_FROM_MAILBOX", graph_client.mailbox)

        reminder_count = 0
        for task in overdue:
            try:
                nid = task["id"]
                # emailed_to may contain multiple comma-separated addresses
                to_email = [e.strip() for e in task["emailed_to"].split(",") if e.strip()]
                matter = task.get("matter_number", "Unknown")
                ntype = task.get("notification_type", "PEXA Notification")
                summary = task.get("summary", "")[:200]
                settlement_date = task.get("settlement_date", "") or "N/A"

                # Generate Mark as Done link
                token = generate_action_token(nid)
                done_link = f"{base_url}/done/{nid}?token={token}"

                # Build reminder email (HTML)
                urgent_prefix = "URGENT - " if _is_settlement_today_or_tomorrow(settlement_date) else ""
                subject = f"REMINDER: {urgent_prefix}{matter} - Settlement Date {_settlement_date_only(settlement_date)} - PEXA Action Required"
                # Escape HTML in dynamic content
                safe_matter = str(matter).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                safe_ntype = str(ntype).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                safe_summary = str(summary).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")

                reminder_html = f"""<html>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
<p>Hi,</p>
<p>This is a reminder that the following PEXA task was sent to you over 24 hours ago and has not yet been marked as complete:</p>

<div style="color: #cc0000; font-weight: bold; font-size: 15px; padding: 12px 16px; background: #fff5f5; border-left: 4px solid #cc0000; margin: 12px 0;">
    Matter #: {safe_matter}<br>
    Type: {safe_ntype}<br>
    Summary: {safe_summary}
</div>

<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">
<div style="text-align: center; margin: 20px 0; padding: 16px; background: #f0fff4; border: 2px solid #27ae60; border-radius: 8px;">
    <p style="font-size: 18px; font-weight: bold; color: #1a7a3a;">✅ PLEASE MARK THIS TASK AS COMPLETE</p>
    <a href="{done_link}" style="display: inline-block; background: #27ae60; color: white; padding: 14px 32px; font-size: 16px; font-weight: bold; text-decoration: none; border-radius: 8px; margin: 8px 0;">Click Here To Mark As Done</a>
    <p style="color: #333; font-size: 14px; font-weight: bold; margin-top: 14px;">You must click the button above once you have completed this task.</p>
</div>
<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">

<p>If this task has <b>NOT</b> been completed, or if you need help, please email:</p>
<ul>
    <li><a href="mailto:sheriff@legalworld.com.au">sheriff@legalworld.com.au</a></li>
    <li><a href="mailto:jai@legalworld.com.au">jai@legalworld.com.au</a></li>
</ul>
<p>Please let them know what is happening with this task and if you require any assistance.</p>

<p>Thank you,<br>PEXA Notification Tracker</p>
</body>
</html>"""

                # Send reminder - CC Sheriff and Jai so they're aware
                cc_emails = "sheriff@legalworld.com.au,jai@legalworld.com.au"
                graph_client.send_email(to_email, subject, "", from_mailbox=send_mailbox, cc_emails=cc_emails, body_html=reminder_html)

                # Mark reminder as sent so we don't send again
                mark_reminder_sent(nid)
                to_display = ", ".join(to_email) if isinstance(to_email, list) else to_email
                add_note(nid, f"24-hour reminder sent to {to_display}", "System")

                reminder_count += 1
                logger.info(f"Reminder sent to {to_display} for notification {nid} (Matter #{matter})")

            except Exception as e:
                logger.error(f"Failed to send reminder for notification {task['id']}: {e}")

        logger.info(f"Overdue check complete: {reminder_count} reminders sent out of {len(overdue)} overdue tasks")

    except Exception as e:
        logger.error(f"Overdue task check failed: {e}")


def check_overdue_tasks_force():
    """Force-send reminders to all reviewed+emailed tasks where reminder_sent=0,
    regardless of how long ago they were emailed (used by manual Send Reminders button)."""
    try:
        logger.info("Running FORCED reminder send for all reviewed tasks...")
        from database import get_all_unremindered_emailed_tasks
        overdue = get_all_unremindered_emailed_tasks()
        if not overdue:
            logger.info("Force reminder: no tasks to remind")
            return
        logger.info(f"Force reminder: found {len(overdue)} task(s) to send reminders for")

        base_url = os.getenv("APP_URL", "https://pexa-notification-tracker.onrender.com")
        send_mailbox = os.getenv("SEND_FROM_MAILBOX", graph_client.mailbox)

        reminder_count = 0
        for task in overdue:
            try:
                nid = task["id"]
                to_email = [e.strip() for e in task["emailed_to"].split(",") if e.strip()]
                matter = task.get("matter_number", "Unknown")
                ntype = task.get("notification_type", "PEXA Notification")
                summary = task.get("summary", "")[:200]
                settlement_date = task.get("settlement_date", "") or "N/A"

                token = generate_action_token(nid)
                done_link = f"{base_url}/done/{nid}?token={token}"

                urgent_prefix = "URGENT - " if _is_settlement_today_or_tomorrow(settlement_date) else ""
                subject = f"REMINDER: {urgent_prefix}{matter} - Settlement Date {_settlement_date_only(settlement_date)} - PEXA Action Required"
                safe_matter = str(matter).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                safe_ntype = str(ntype).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                safe_summary = str(summary).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")

                reminder_html = f"""<html>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
<p>Hi,</p>
<p>This is a reminder that the following PEXA task was sent to you and has not yet been marked as complete:</p>

<div style="color: #cc0000; font-weight: bold; font-size: 15px; padding: 12px 16px; background: #fff5f5; border-left: 4px solid #cc0000; margin: 12px 0;">
    Matter #: {safe_matter}<br>
    Type: {safe_ntype}<br>
    Summary: {safe_summary}
</div>

<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">
<div style="text-align: center; margin: 20px 0; padding: 16px; background: #f0fff4; border: 2px solid #27ae60; border-radius: 8px;">
    <p style="font-size: 18px; font-weight: bold; color: #1a7a3a;">✅ PLEASE MARK THIS TASK AS COMPLETE</p>
    <a href="{done_link}" style="display: inline-block; background: #27ae60; color: white; padding: 14px 32px; font-size: 16px; font-weight: bold; text-decoration: none; border-radius: 8px; margin: 8px 0;">Click Here To Mark As Done</a>
    <p style="color: #333; font-size: 14px; font-weight: bold; margin-top: 14px;">You must click the button above once you have completed this task.</p>
</div>
<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">

<p>If this task has <b>NOT</b> been completed, or if you need help, please email:</p>
<ul>
    <li><a href="mailto:sheriff@legalworld.com.au">sheriff@legalworld.com.au</a></li>
    <li><a href="mailto:jai@legalworld.com.au">jai@legalworld.com.au</a></li>
</ul>
<p>Please let them know what is happening with this task and if you require any assistance.</p>

<p>Thank you,<br>PEXA Notification Tracker</p>
</body>
</html>"""

                cc_emails = "sheriff@legalworld.com.au,jai@legalworld.com.au"
                graph_client.send_email(to_email, subject, "", from_mailbox=send_mailbox, cc_emails=cc_emails, body_html=reminder_html)

                mark_reminder_sent(nid)
                to_display = ", ".join(to_email) if isinstance(to_email, list) else to_email
                add_note(nid, f"Manual reminder sent to {to_display}", "System")

                reminder_count += 1
                logger.info(f"Force reminder sent to {to_display} for notification {nid} (Matter #{matter})")

            except Exception as e:
                logger.error(f"Failed to send force reminder for notification {task['id']}: {e}")

        logger.info(f"Force reminder complete: {reminder_count} reminders sent out of {len(overdue)} tasks")

    except Exception as e:
        logger.error(f"Force reminder check failed: {e}")


@app.route("/api/check-reminders", methods=["POST"])
def api_check_reminders():
    """Manually trigger the 24-hour overdue reminder check."""
    check_overdue_tasks()
    return jsonify({"success": True, "message": "Reminder check completed - see server logs for details"})


@app.route("/api/send-reminders", methods=["POST"])
def api_send_reminders():
    """Send reminders for specific selected notification IDs.
    Expects JSON body with 'ids' list of notification IDs."""
    try:
        data = request.json or {}
        ids = data.get("ids", [])
        if not ids:
            return jsonify({"success": False, "error": "No notification IDs provided"}), 400

        from database import get_notification, reset_reminder_sent

        # Gather valid tasks that have been emailed
        tasks = []
        for nid in ids:
            n = get_notification(nid)
            if n and n.get("emailed_to"):
                tasks.append(n)

        if not tasks:
            return jsonify({"success": True, "count": 0, "message": "No emailed tasks found in selection"})

        # Reset reminder_sent for selected tasks so they get picked up
        for task in tasks:
            reset_reminder_sent(task["id"])

        logger.info(f"Manual reminder trigger for {len(tasks)} selected task(s): {[t['id'] for t in tasks]}")

        # Send reminders for these specific tasks
        _send_reminders_for_tasks(tasks)

        return jsonify({"success": True, "count": len(tasks), "message": f"Reminders sent for {len(tasks)} selected task(s)"})
    except Exception as e:
        logger.error(f"Manual reminder send failed: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


def _send_reminders_for_tasks(tasks):
    """Send reminder emails for a specific list of task dicts."""
    base_url = os.getenv("APP_URL", "https://pexa-notification-tracker.onrender.com")
    send_mailbox = os.getenv("SEND_FROM_MAILBOX", graph_client.mailbox)

    for task in tasks:
        try:
            nid = task["id"]
            to_email = [e.strip() for e in task["emailed_to"].split(",") if e.strip()]
            matter = task.get("matter_number", "Unknown")
            ntype = task.get("notification_type", "PEXA Notification")
            summary = task.get("summary", "")[:200]
            settlement_date = task.get("settlement_date", "") or "N/A"

            token = generate_action_token(nid)
            done_link = f"{base_url}/done/{nid}?token={token}"

            urgent_prefix = "URGENT - " if _is_settlement_today_or_tomorrow(settlement_date) else ""
            subject = f"REMINDER: {urgent_prefix}{matter} - Settlement Date {_settlement_date_only(settlement_date)} - PEXA Action Required"
            safe_matter = str(matter).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            safe_ntype = str(ntype).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            safe_summary = str(summary).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")

            reminder_html = f"""<html>
<body style="font-family: Arial, sans-serif; font-size: 14px; color: #333; line-height: 1.5;">
<p>Hi,</p>
<p>This is a reminder that the following PEXA task was sent to you and has not yet been marked as complete:</p>

<div style="color: #cc0000; padding: 12px 16px; background: #fff5f5; border-left: 4px solid #cc0000; margin: 12px 0;">
    Matter #: {safe_matter}<br>
    Type: {safe_ntype}<br>
    Summary: {safe_summary}
</div>

<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">
<div style="text-align: center; margin: 20px 0; padding: 16px; background: #f0fff4; border: 2px solid #27ae60; border-radius: 8px;">
    <p style="font-size: 18px; font-weight: bold; color: #1a7a3a;">✅ PLEASE MARK THIS TASK AS COMPLETE</p>
    <a href="{done_link}" style="display: inline-block; background: #27ae60; color: white; padding: 14px 32px; font-size: 16px; font-weight: bold; text-decoration: none; border-radius: 8px; margin: 8px 0;">Click Here To Mark As Done</a>
    <p style="color: #333; font-size: 14px; font-weight: bold; margin-top: 14px;">You must click the button above once you have completed this task.</p>
</div>
<hr style="border: none; border-top: 2px solid #333; margin: 20px 0;">

<p>If this task has <b>NOT</b> been completed, or if you need help, please email:</p>
<ul>
    <li><a href="mailto:sheriff@legalworld.com.au">sheriff@legalworld.com.au</a></li>
    <li><a href="mailto:jai@legalworld.com.au">jai@legalworld.com.au</a></li>
</ul>
<p>Please let them know what is happening with this task and if you require any assistance.</p>

<p>Thank you,<br>PEXA Notification Tracker</p>
</body>
</html>"""

            cc_emails = "sheriff@legalworld.com.au,jai@legalworld.com.au"
            graph_client.send_email(to_email, subject, "", from_mailbox=send_mailbox, cc_emails=cc_emails, body_html=reminder_html)

            mark_reminder_sent(nid)
            to_display = ", ".join(to_email) if isinstance(to_email, list) else to_email
            add_note(nid, f"Manual reminder sent to {to_display}", "System")
            logger.info(f"Reminder sent to {to_display} for notification {nid} (Matter #{matter})")

        except Exception as e:
            logger.error(f"Failed to send reminder for notification {task['id']}: {e}")


# --- Push to SharePoint Excel: RETIRED (Jai, 2026-10-01) ---
#
# The old "Push to Spreadsheet" path wrote PEXA notifications into a "PEXA
# Notes" column. That header was deleted from the workbook on 2026-08-23, and
# when this code could not find it, it INSERTED a new column G on every weekly
# tab — one click would have shifted SD and every column to its right across
# the whole workbook. The buttons are gone from the dashboard, the endpoints
# answer 410, and the column-inserting code is deleted rather than left to be
# switched back on. Apollo's notes go through /api/adj-note (found by header,
# formula-guarded) instead.
PUSH_RETIRED_REASON = (
    "Push to Spreadsheet is retired (2026-10-01): the PEXA Notes column it wrote "
    "to was deleted on 2026-08-23, and without it this push inserted a new "
    "column G on every weekly tab. Apollo writes the sheet through /api/adj-note."
)


def _do_push_to_excel(ids, skip_complete=False, auto_push=False):
    """Retired — see PUSH_RETIRED_REASON. Writes nothing, inserts nothing."""
    logger.warning("Push to Spreadsheet called but retired (%d id(s)) - nothing written",
                   len(ids or []))
    return {"success": False, "retired": True, "error": PUSH_RETIRED_REASON}


# --- Adjustment notes from Apollo (the PE Portal) -------------------------------
# Apollo posts here after it serves the draft adjustment sheet on the other side, so
# the shared settlements spreadsheet shows it next to the matter without anyone
# re-keying it. Deliberately a DEDICATED column (D) — the PEXA Notes column above is
# owned by the notification push and the two must not fight over one cell.
ADJ_COL_LETTER = "D"

# Apollo may only write to columns it owns. Anything else is rejected, so a typo
# or a bad payload can never scribble over the lookup-formula columns
# (B, C, G, K, L, O, P, Q) or the PEXA Notes column (H).
#   D — adjustments served on the other side
#   I — FSO / breakdown of settlement sent to the client
# The fill is per-column, because the two columns mean different things:
#   D had no colour convention, so light blue flags "Apollo wrote this".
#   I is ALREADY colour-coded by the team — green where the FSO has gone out,
#     purple where it hasn't — so Apollo uses the same green a person would,
#     and the cell flips from outstanding to done exactly as if typed by hand.
# Keyed by column LETTER, which is positional — deleting a column to the left of
# one of these silently retargets Apollo at whatever moved into the slot. That is
# what happened on 2026-08-23: the PEXA Notes column (G) was removed, everything
# right of it shifted one left, and FSO notes addressed to I started landing in
# Sign off, a column the team writes by hand. Both entries must match the letters
# in Apollo's sheetNotes.js.
# Apollo's columns, found by HEADER TEXT rather than by letter.
#
# Letters are positional. Deleting the PEXA Notes column on 2026-08-23 shifted
# everything right of it one place left, and notes Apollo addressed to "I"
# started landing in Sign Off — a column the team writes by hand. Nothing warned
# anyone; Sheriff spotted it two days later.
#
# The header row on the weekly tabs (row 10) read, on 2026-08-23:
#   B Settlement Date | C Jurisdiction | D Adjustments | E SD | F JM Bank Notes
#   G TTB Check | H Draft FSO Sent | I Sign Off | J Status | ...
# (Possession was inserted at D on 2026-08-26 and shifted the rest right; the
# letters are illustrative — the header text is what is matched.)
#
# Matching the name means columns can be inserted, deleted or reordered and
# Apollo follows. If the header is NOT found we refuse to write: guessing a
# letter is exactly the failure this replaces, and a note in the wrong column
# looks like success.
# Apollo's notes keep a pale fill per column, with black text.
#
# Briefly (10-11 Sep 2026) every Apollo note was #A02B93 purple with white text.
# That purple is THOMAS'S OWN COLOUR in the workbook — each person has one — so
# every Apollo note read as if Thomas had written it, and the FSO column lost
# the green the team scans for to see an FSO has gone (Zane, 2026-09-11). The
# lesson: a colour found in the sheet may belong to a person. Never pick one
# from the workbook without asking whose it is.
APOLLO_FONT = "#000000"   # black on the pale fills below

APOLLO_KINDS = {
    "adjustments": {
        "headers": ["adjustments", "adjustments served", "adj served"],
        "fill": "#ADD8E6",   # light blue
    },
    "fso": {
        "headers": ["draft fso sent", "draft fso", "fso sent", "fso"],
        "fill": "#C6EFCE",   # the team's existing "FSO sent" green — the one people scan for
    },
    # Stamp duty forms received from the client — written by Apollo the moment
    # the last purchaser's form is in, so nobody checks the SharePoint folder
    # to find out (Jai, 2026-09-07).
    "sd": {
        "headers": ["sd", "stamp duty", "sd forms", "stamp duty forms"],
        "fill": "#FFF2CC",   # light amber
    },
    # JM Bank Notes (Jai, 2026-09-09): the incoming bank invited / cash, and on
    # a sale the mortgagee on title invited / ready in PEXA. Four Apollo kinds
    # share this one column.
    "bank": {
        "headers": ["jm bank notes", "bank notes", "jm bank", "bank"],
        "fill": "#E4DFEC",   # light lavender
    },
    # TTB Check (Jai, 2026-09-09): what the Trust Trial Balance says is held,
    # written by Apollo when an upload shows the figure new or changed.
    "ttb": {
        "headers": ["ttb check", "ttb", "trust balance"],
        "fill": "#DDEBF7",   # light blue-grey
    },

    # ── Colour by what the note SAYS, not only by column (Jai, 2026-09-11) ──
    # Keys are LOWER CASE: every incoming kind is lower-cased before lookup,
    # so a camelCase key here can never match (it did not, on the first
    # deploy — caught before Apollo started sending these kinds).
    # These land in the same column as the kind above them, but in a colour of
    # their own. "Searches all received" and "SAS received" are Thomas's cue —
    # the adjustments are his next job — so they are in Thomas's colour, white
    # on purple, exactly as he shades his own cells. "MOT ready in PEXA" is a
    # sale that is ready to go, so it is the team's done-green.
    "searchesreceived": {
        "headers": ["adjustments", "adjustments served", "adj served"],
        "fill": "#A02B93", "font": "#FFFFFF",   # Thomas's colour
    },
    "sasreceived": {
        "headers": ["adjustments", "adjustments served", "adj served"],
        "fill": "#A02B93", "font": "#FFFFFF",   # Thomas's colour
    },
    # ACT / WA / SA sale (Jai, 22 Oct 2026): there the vendor prepares the
    # SAS, so Apollo's toggle means ours was prepared and sent — "SAS prepared
    # & sent to O/S". Light blue with black text, like "Adj served": the ball
    # is with the other side.
    "sasprepared": {
        "headers": ["adjustments", "adjustments served", "adj served"],
        "fill": "#ADD8E6",                      # light blue
    },
    # "Adjustments agreed" (Jai, 22 Oct 2026) — finished, so the team's own
    # done-green, the one they already turn this cell by hand.
    "adjagreed": {
        "headers": ["adjustments", "adjustments served", "adj served"],
        "fill": "#C6EFCE",                      # the team's done-green
    },
    "motready": {
        "headers": ["jm bank notes", "bank notes", "jm bank", "bank"],
        "fill": "#C6EFCE",                      # the team's done-green
    },

    # ── The SD cell says whose turn it is (Jai, 2026-09-22) ──
    # The cell takes the colour of its latest line. Forms / DOL / SVD received
    # and "drafted" are the paralegals' to act on: their grey, white text (the
    # "Paralegal to draft" key in the workbook's colour guide). A draft sent
    # for review goes into the reviewer's own colour — the same three the
    # Responsible column uses (Apollo's responsible.js). Lodged is finished:
    # the pale done-green. The old "sd" kind above stays for any older caller.
    "sdtodo": {
        "headers": ["sd", "stamp duty", "sd forms", "stamp duty forms"],
        "fill": "#A5A5A5", "font": "#FFFFFF",   # paralegals
    },
    "sdreviewsheriff": {
        "headers": ["sd", "stamp duty", "sd forms", "stamp duty forms"],
        "fill": "#98FC04", "font": "#000000",   # Sheriff
    },
    "sdreviewzane": {
        "headers": ["sd", "stamp duty", "sd forms", "stamp duty forms"],
        "fill": "#156082", "font": "#FFFFFF",   # Zane
    },
    "sdreviewthomas": {
        "headers": ["sd", "stamp duty", "sd forms", "stamp duty forms"],
        "fill": "#A02B93", "font": "#FFFFFF",   # Thomas
    },
    "sdlodged": {
        "headers": ["sd", "stamp duty", "sd forms", "stamp duty forms"],
        "fill": "#C6EFCE",                      # the team's done-green
    },
}
# Legacy letter->fill, still honoured when a caller sends an explicit column.
APOLLO_COLS = {
    "D": "#ADD8E6",
    "H": "#C6EFCE",
}


def _col_letter(idx):
    """0-based column index -> Excel letter. Mirrors _col_index."""
    letters = ""
    n = int(idx) + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _find_col_by_header(values, names):
    """Column index whose header cell matches one of `names`, or None.

    Scans the top of the sheet: the weekly tabs open with a summary block and
    the header row sits below it (row 10 today), so this looks further than the
    first couple of rows but not so far that it starts matching matter data.
    """
    wanted = {n.strip().lower() for n in names}
    for ri in range(min(20, len(values))):
        for ci in range(len(values[ri])):
            if str(values[ri][ci] or "").strip().lower() in wanted:
                return ci
    return None


def _col_index(col_letter):
    """0-based index for a single-letter column, e.g. "D" -> 3."""
    return ord(col_letter.upper()) - ord("A")


# ---------------------------------------------------------------------------
#  The formula guard (Jai, 2026-10-01: "go for it").
#
#  Apollo's TTB note was matched to the "TTB Check" header and written into
#  it — but that column is the team's =IF(ISNUMBER(MATCH(...TTB!G:G...)),
#  "YES","NO") formula. The note read the cell's DISPLAYED value ("YES"),
#  prepended its line and wrote the lot back as plain text, so the formula was
#  gone and the cell could never turn to NO again (75680, 74745, 70149, 75874,
#  75785). Matching by header cannot prevent that: the header was right, the
#  cell was a formula.
#
#  So nothing Apollo-driven writes into a cell holding a formula — notes,
#  Possession, Responsible. The formulas come back in the same usedRange read
#  as the values (no extra Graph call), and a refused cell is reported, never
#  quietly skipped. Apollo treats this refusal as final and does not retry.
# ---------------------------------------------------------------------------
FORMULA_REFUSED = "formula cell — not written"


def _is_formula_cell(formulas, ri, ci):
    """True when the used range's `formulas` says row ri, column ci holds a
    formula. For a constant cell Graph returns the value itself; a number or an
    empty string is never a formula."""
    try:
        f = formulas[ri][ci]
    except (IndexError, TypeError):
        return False
    return isinstance(f, str) and f.lstrip().startswith("=")


def _range_start_row(address):
    """First row number of a used-range address like "'28 Sep-2 Oct'!A1:S400"."""
    import re
    if address and "!" in address:
        m = re.match(r"\$?[A-Z]+\$?(\d+)", address.split("!")[-1])
        if m:
            return int(m.group(1))
    return 1


def _workbook_not_configured():
    """None when the settlements workbook can be opened, else the error to
    return. Since 4dc6ab1 the workbook is found by SHAREPOINT_ITEM_ID (+
    SHAREPOINT_DRIVE_ID) when set, so those two are enough on their own; the
    sharing link (SHAREPOINT_EXCEL_URL) is only needed without them. Every
    entry point used to return early on an empty SHAREPOINT_EXCEL_URL even when
    the ids were set, so clearing the stale link would have silently switched
    every note and sync off (field-map FIX 8, 2026-10-01)."""
    if os.getenv("SHAREPOINT_EXCEL_URL", "").strip():
        return None
    if os.getenv("SHAREPOINT_ITEM_ID", "").strip() and os.getenv("SHAREPOINT_DRIVE_ID", "").strip():
        return None
    return "SHAREPOINT_EXCEL_URL not configured (nor SHAREPOINT_ITEM_ID + SHAREPOINT_DRIVE_ID)"


def _note_already_in(existing, note_text):
    """True when the cell's text already holds note_text as whole line(s):
    each line stripped, compared exactly. A note of several lines must appear
    as the same run of lines. Part of a line never counts — "FSO sent 21/09"
    is not in "FSO sent 21/09 by Pat"."""
    want = [ln.strip() for ln in str(note_text or "").splitlines() if ln.strip()]
    if not want:
        return False
    have = [ln.strip() for ln in str(existing or "").splitlines()]
    n = len(want)
    return any(have[i:i + n] == want for i in range(len(have) - n + 1))


def _repaint_if_top(drive_id, item_id, sheet, cell, existing, note_text, spec, fill, font):
    """A note already in its cell is not written twice — but its COLOUR may never
    have landed: the words were put in the cell and the paint was not (a worker
    killed between the two, or the row re-added on a new tab as text). The cell
    then says "SD lodged" in the paralegals' grey for good, because every retry
    finds the line and stops.

    So when the note is the cell's TOP line (the cell takes its latest line's
    colour), give the cell that note's colour — only when the cell has no
    colour, or has one of Apollo's own colours for this column. Any other colour
    is one a person chose and is left alone. The text is never touched.
    Returns True when the cell was painted, False when it needed none, and None
    when it needed paint and Graph refused (the caller asks to be sent the note
    again). Never raises: the note is there."""
    try:
        want = [ln.strip() for ln in str(note_text or "").splitlines() if ln.strip()]
        have = [ln.strip() for ln in str(existing or "").splitlines() if ln.strip()]
        if not want or have[:len(want)] != want:
            return False
        ours = {str(k["fill"]).upper() for k in APOLLO_KINDS.values()
                if set(k["headers"]) & set(spec["headers"])}
        now = str(graph_client.get_excel_cell_fill(drive_id, item_id, sheet, cell) or "").upper()
        if now == str(fill).upper() or now not in (ours | {"", "#FFFFFF"}):
            return False
    except Exception as e:
        # The colour could not be READ: nothing says it is wrong. The note stands.
        logger.warning(f"Apollo note repaint failed for {sheet}!{cell}: {e}")
        return False
    try:
        graph_client.set_excel_range_fill(drive_id, item_id, sheet, cell, fill)   # raises when Graph refuses
        graph_client.set_excel_range_font(drive_id, item_id, sheet, cell, font)
        logger.info(f"Apollo note repainted: {sheet}!{cell} {now or 'no fill'} -> {fill} (its line was already on top)")
        return True
    except Exception as e:
        logger.warning(f"Apollo note repaint failed for {sheet}!{cell}: {e}")
        return None


# Which matters are on which weekly tab — column A of every tab in one Graph
# request, kept two minutes (Jai, 11 Dec 2026: "lets do 1-4"). A note read all
# 13 weekly tabs to find one row; it now reads only the tab(s) its matter is on.
# The sheet is the guide, not Apollo's settlement date: rows are moved between
# tabs by hand. A row added in the last two minutes is not seen until the list
# is read again — its note is queued and lands on Apollo's next try.
_TAB_MATTERS = {"at": 0.0, "key": None, "tabs": {}}
_TAB_MATTERS_TTL = 120


def _tabs_with_matter(drive_id, item_id, week_tabs, matter_num):
    """The weekly tabs with a row for this matter, in the workbook's order.
    Every weekly tab when the list cannot be read (the old way: still right)."""
    import re
    import time
    try:
        key = (drive_id, item_id, tuple(week_tabs))
        if _TAB_MATTERS["key"] != key or time.time() - _TAB_MATTERS["at"] > _TAB_MATTERS_TTL:
            col_a = graph_client.get_column_a(drive_id, item_id, week_tabs)
            if set(col_a) != set(week_tabs):
                return list(week_tabs)          # a tab could not be read: do not guess
            tabs = {}
            for name, cells in col_a.items():
                found = set()
                for v in cells:
                    m = re.match(r"\d+", str(v or "").strip())
                    if m:
                        found.add(m.group(0))
                tabs[name] = found
            _TAB_MATTERS.update({"at": time.time(), "key": key, "tabs": tabs})
        return [t for t in week_tabs if matter_num in _TAB_MATTERS["tabs"].get(t, ())]
    except Exception as e:
        logger.warning(f"tab list for notes could not be read ({e}) — reading every weekly tab")
        return list(week_tabs)


def _push_sheet_note(matter_number, note_text, col_letter=None, kind=None, late=False):
    """Write note_text into Apollo's column on every weekly tab row for this
    matter. Prepends to whatever is already there, so history is never lost.

    Pass `kind` ("fso" / "adjustments") and the column is found per sheet by its
    HEADER TEXT — see APOLLO_KINDS. `col_letter` is the older, positional way and
    is kept for callers that still send one.

    `late` (Apollo's retry queue, 2026-10-01): the note failed when it happened
    (the week's tab did not exist yet, or this service was down) and Apollo has
    since written a NEWER note into the same cell. So it goes at the BOTTOM of
    the cell and the cell keeps its colour; only an empty cell is painted.
    Prepending and repainting would put e.g. a grey "SD forms received 07/09"
    over a green "SD lodged 25/09" and tell the team the duty is not done. A
    replayed note with nothing newer in the cell is written like any other.
    Apollo sends every note from its replay tool as late, whatever the cell
    holds: those are days or weeks old, and the team has had the cell since.

    IDEMPOTENT (2026-10-01): a cell that already holds the note — one of its
    lines is exactly note_text — is not written again. It is reported in
    `already` and counts as success. A note takes ~20 s on this single worker,
    so a worker kill or a restart after the write but before the answer leaves
    Apollo with a 502 or no answer for a note that DID land; its retry queue
    sends it again, and two queue runs that overlap send the same notes. Live
    and queued notes are composed identically (the event's date is fixed when
    it happens), so the second write is recognised here and skipped.
    """
    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return {"success": False, "error": missing}

    matter_num = str(matter_number or "").strip()
    note_text = str(note_text or "").strip()
    kind = str(kind or "").strip().lower() or None
    if not matter_num:
        return {"success": False, "error": "matterNumber is required"}
    if not note_text:
        return {"success": False, "error": "note is required"}

    spec = None
    if kind:
        spec = APOLLO_KINDS.get(kind)
        if not spec:
            return {"success": False,
                    "error": f"unknown kind {kind} (known: {', '.join(sorted(APOLLO_KINDS))})"}
        fill = spec["fill"]
        font = spec.get("font", APOLLO_FONT)
        col_idx = None                      # resolved per sheet, from the header
        col_letter = None
    else:
        col_letter = str(col_letter or ADJ_COL_LETTER).strip().upper()
        if col_letter not in APOLLO_COLS:
            return {"success": False,
                    "error": f"column {col_letter} is not writable by Apollo "
                             f"(allowed: {', '.join(sorted(APOLLO_COLS))})"}
        col_idx = _col_index(col_letter)
        fill = APOLLO_COLS[col_letter]
        font = APOLLO_FONT

    import re
    try:
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        updated, errors, refused, already, repainted, unpainted = [], [], [], [], [], []

        # Weekly tabs ONLY (a name that is a date range) — never PEXA CHECK,
        # Import, TTB, Master Data, invoices or whatever helper tab the next
        # monthly file brings. See _is_week_tab. And of those, only the tab(s)
        # this matter is on (_tabs_with_matter) — every tab was read for every
        # note, about a minute a note on the December workbook.
        for sheet in _tabs_with_matter(drive_id, item_id, _week_tabs(sheets), matter_num):
            try:
                # Values AND formulas in the one read — the formula guard below
                # needs no extra Graph call.
                used = graph_client.get_excel_used_range_with_formulas(drive_id, item_id, sheet)
                values, formulas, address = used["values"], used["formulas"], used["address"]
                if not values or len(values) < 2:
                    continue

                # Resolve Apollo's column on THIS sheet, by header. Done per
                # sheet rather than once, because a tab that has been edited
                # differently is exactly the case letters get wrong.
                if kind:
                    found = _find_col_by_header(values, spec["headers"])
                    if found is None:
                        errors.append(f"{sheet}: no column headed "
                                      f"{' / '.join(spec['headers'])}")
                        continue
                    sheet_col_idx = found
                    sheet_col_letter = _col_letter(found)
                else:
                    sheet_col_idx = col_idx
                    sheet_col_letter = col_letter

                range_start_row = 1
                if address and "!" in address:
                    m = re.match(r"[A-Z]+(\d+)", address.split("!")[1])
                    if m:
                        range_start_row = int(m.group(1))

                for ri in range(len(values)):
                    cell_val = str(values[ri][0] or "").strip()
                    if not cell_val or not cell_val.startswith(matter_num):
                        continue
                    # "75017" must not match "750171" — the next char has to be a
                    # separator, not another digit.
                    tail = cell_val[len(matter_num):len(matter_num) + 1]
                    if tail.isdigit():
                        continue

                    excel_row = range_start_row + ri
                    target_cell = f"{sheet_col_letter}{excel_row}"

                    # The formula guard: a cell holding a formula is the team's
                    # (a lookup, a YES/NO check). Writing a note into it turns
                    # the formula into frozen text — refuse, and say so.
                    if _is_formula_cell(formulas, ri, sheet_col_idx):
                        refused.append(f"{sheet}!{target_cell}")
                        errors.append(f"{sheet}!{target_cell}: {FORMULA_REFUSED}")
                        logger.warning(f"Apollo note REFUSED: {sheet}!{target_cell} holds a formula "
                                       f"(matter {matter_num}, kind {kind or col_letter})")
                        continue

                    existing = ""
                    if sheet_col_idx < len(values[ri]):
                        existing = str(values[ri][sheet_col_idx] or "").strip()
                    # Already there (a retry of a note that landed): not twice.
                    if _note_already_in(existing, note_text):
                        already.append(f"{sheet}!{target_cell}")
                        # Its words are there but maybe not its colour (Jai, 10 Dec
                        # 2026: "SD lodged ... should be automarked" green — 76318,
                        # 76685, 76615 said SD lodged in the paralegals' grey). See
                        # _repaint_if_top.
                        painted = spec and _repaint_if_top(drive_id, item_id, sheet, target_cell,
                                                           existing, note_text, spec, fill, font)
                        if painted:
                            repainted.append(f"{sheet}!{target_cell}")
                        elif painted is None and spec:
                            unpainted.append(f"{sheet}!{target_cell}")   # it needed paint and Graph refused
                        logger.info(f"Apollo note already in {sheet}!{target_cell} for matter {matter_num} — not written twice: {note_text}")
                        continue
                    if late and existing:
                        # Late: under what is there, and the cell's colour stays.
                        new_value = f"{existing}\n{note_text}"
                        cell_fill = cell_font = None
                    else:
                        new_value = f"{note_text}\n{existing}" if existing else note_text
                        cell_fill, cell_font = fill, font

                    try:
                        graph_client.update_excel_cell(drive_id, item_id, sheet, target_cell,
                                                       new_value, fill=cell_fill, font=cell_font)
                    except ColourNotSet as colour_err:
                        # The words are in. Say so (never "not written"), and say
                        # the colour is owed: the answer is then a 503, Apollo
                        # sends the note again, and that finds the words and paints.
                        unpainted.append(f"{sheet}!{target_cell}")
                        logger.warning(f"Apollo note written WITHOUT its colour: {colour_err}")
                    updated.append(f"{sheet}!{target_cell}")
                    logger.info(f"Apollo note{' (late)' if late else ''}: {sheet}!{target_cell} for matter {matter_num}: {note_text}")
            except Exception as sheet_err:
                errors.append(f"{sheet}: {sheet_err}")

        # Nothing written because every row found was a formula cell: that is a
        # refusal, not "not found" — Apollo must not queue it to try again.
        # A note that was already in its cell(s) is a success: it is there.
        if unpainted:
            error, code = "the note is in its cell but its colour is not — send it again", "colour_not_set"
        elif updated or already:
            error, code = None, None
        elif refused:
            error, code = FORMULA_REFUSED, "formula_cell"
        else:
            error, code = "matter not found on any weekly tab", None
        return {
            "success": bool(updated or already) and not unpainted,
            "matter": matter_num,
            "column": col_letter,
            "note": note_text,
            "late": bool(late),
            "updated": updated,
            "already": already,
            "repainted": repainted,
            "unpainted": unpainted,
            "refused": refused,
            "errors": errors,
            "error": error,
            "code": code,
        }
    except Exception as e:
        logger.error(f"Apollo note push failed: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


@app.route("/api/apollo-backfill", methods=["POST"])
def api_apollo_backfill():
    """POST [?limit=N][&matter=74806] — replay stored notifications into Apollo.

    New notifications are pushed as they arrive; this is for the history that
    was already in the database when the push was added, and for replaying
    anything a Render restart dropped mid-flight. Safe to run repeatedly:
    Apollo keys each one on its PEXA email id, so a second run updates rather
    than duplicates."""
    if not APOLLO_INGEST_TOKEN:
        return jsonify({"success": False, "error": "APOLLO_INGEST_TOKEN not set"}), 400

    # The limit goes into the SQL, not a slice afterwards. There are ~18,000
    # notifications; loading them all to keep the newest 300 is what took this
    # 512MB instance down the first time it was tried. Default to a sane batch
    # rather than "everything" for the same reason — run it repeatedly, or pass
    # a date_from, to walk further back.
    try:
        limit = int(request.args.get("limit", "200"))
    except ValueError:
        limit = 200
    # 50 takes about 16 seconds; 100 does not come back. Each notification is a
    # separate HTTPS round trip to Apollo, and this instance is already unhealthy
    # (see the hourly out-of-memory events). Capped so a well-meant ?limit=1000
    # cannot take the service down.
    filters = {"limit": max(1, min(limit, 50))}
    if request.args.get("matter"):
        filters["matter_number"] = request.args.get("matter")
    # Walk backwards a batch at a time: the response returns `oldest`, which you
    # pass as the next call's date_to. Without it, repeated calls re-push the
    # same newest 50 for ever.
    if request.args.get("date_from"):
        filters["date_from"] = request.args.get("date_from")
    if request.args.get("date_to"):
        filters["date_to"] = request.args.get("date_to")
    rows = get_notifications(filters)

    counts = {}
    for row in rows:
        d = dict(row)
        status = push_to_apollo({
            "email_id":          d.get("email_id"),
            "received_at":       str(d.get("received_at") or ""),
            "subject":           d.get("subject"),
            "matter_number":     d.get("matter_number"),
            "settlement_date":   str(d.get("settlement_date") or ""),
            "workspace_number":  d.get("workspace_number"),
            "workspace_status":  d.get("workspace_status"),
            "notification_type": d.get("notification_type"),
            "summary":           d.get("summary"),
            "full_body":         d.get("full_body"),
            "sender":            d.get("sender"),
            "category":          d.get("category"),
            "message_from":      d.get("message_from"),
        })
        counts[status] = counts.get(status, 0) + 1

    oldest = None
    if rows:
        oldest = str(dict(rows[-1]).get("received_at") or "") or None

    logger.info("Apollo backfill: %s (oldest %s)", counts, oldest)
    return jsonify({
        "success": True,
        "considered": len(rows),
        "results": counts,
        # Feed this back as ?date_to= to get the next batch further back.
        "oldest": oldest,
    })


@app.route("/api/adj-note", methods=["POST"])
def api_adj_note():
    """POST {matterNumber, note[, column][, token]} — called by Apollo when it does
    something worth recording next to the matter on the weekly tab: adjustments
    served on the other side (column D, the default) or the FSO sent to the client
    (column I). If APOLLO_NOTE_TOKEN is set in the environment a matching token is
    required; if it isn't set the endpoint is open, matching the rest of this app's
    API (recommend setting it)."""
    data = request.get_json(silent=True) or {}
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required and str(data.get("token", "")) != required:
        return jsonify({"success": False, "error": "unauthorized"}), 401

    # `kind` ("fso" / "adjustments") is the way in: the column is found by its
    # header text, so the sheet can be reorganised without silently redirecting
    # Apollo. `column` is the older positional form, still accepted.
    # `late: true` — a replayed note older than what Apollo has already put in
    # the cell, or any note from Apollo's replay tool: written under the text,
    # colour left alone (_push_sheet_note). A note already in the cell is not
    # written twice and answers 200 with it in `already`.
    result = _push_sheet_note(
        data.get("matterNumber"), data.get("note"),
        col_letter=(None if data.get("kind") else (data.get("column") or ADJ_COL_LETTER)),
        kind=data.get("kind"),
        late=data.get("late") is True,
    )
    if result.get("success"):
        return jsonify(result), 200
    err = result.get("error") or ""
    if result.get("code") == "formula_cell":
        # 409: the request was fine, the cell is the team's formula. Final —
        # Apollo records it and does not retry.
        return jsonify(result), 409
    if result.get("code") == "colour_not_set":
        return jsonify(result), 503      # Apollo sends it again in ten minutes; that one only paints
    if err == "matter not found on any weekly tab":
        return jsonify(result), 404
    # A bad request, not an outage: Apollo retries a 5xx, so an unknown kind
    # must not answer 500 (it would be retried for a fortnight).
    if "is not writable by Apollo" in err or "required" in err or err.startswith("unknown kind"):
        return jsonify(result), 400
    return jsonify(result), 500


# ---------------------------------------------------------------------------
#  Possession — vacant vs tenanted, filled from Apollo.
#
#  Zane checked this by hand on every matter before settlement. Apollo already
#  parses the answer out of the Actionstep email, so the sheet carries it and the
#  check becomes a glance (Jai/Sheriff, 2026-08-25). The Possession column was
#  added at D on 2026-08-25 — found by HEADER here, like the note columns, so it
#  survives the next insert.
#
#  Three rules, all of them about not making things worse:
#
#   • A matter Apollo has no answer for is LEFT ALONE, never blanked. Today that
#     is every purchase — Actionstep's purchase template carries no equivalent of
#     [[masterdatas_VacantPossesion]].
#   • A cell holding something a human typed is left alone and reported. Only
#     Apollo's own three words are ever overwritten.
#   • One PATCH per tab, not one per row. This instance has 512MB and already
#     logs hourly out-of-memory events.
# ---------------------------------------------------------------------------
APOLLO_POSSESSION_URL = os.getenv(
    "APOLLO_POSSESSION_URL",
    "https://australia-southeast1-post-exchange-lw-platform.cloudfunctions.net/possessionLookup",
)
POSSESSION_HEADERS = ["possession", "vacant possession", "possession / tenancies"]
# The only values Apollo will overwrite. Anything else in the cell is someone's
# own note and is left exactly where it is.
POSSESSION_OURS = {"vacant", "tenanted", "not sure", ""}
# Tenanted is the answer that changes what anyone does, so it is the one that
# gets shaded. Vacant is the default expectation and stays plain.
POSSESSION_FILL = {"TENANTED": "#FFE0B2"}


def _fetch_possession_map():
    """Ask Apollo what it knows. { "75318": "Vacant", ... }"""
    token = os.getenv("FIREBASE_WORKSPACE_TOKEN", "") or APOLLO_INGEST_TOKEN
    if not token:
        raise RuntimeError("FIREBASE_WORKSPACE_TOKEN not set")
    r = requests.get(APOLLO_POSSESSION_URL, params={"token": token}, timeout=90)
    r.raise_for_status()
    data = r.json()
    return data.get("matters", {}) or {}


def _sync_possession(dry_run=False, only_sheet=None):
    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return {"success": False, "error": missing}

    import re
    try:
        mapping = _fetch_possession_map()
    except Exception as e:
        return {"success": False, "error": "could not reach Apollo: %s" % e}
    if not mapping:
        return {"success": False, "error": "Apollo returned no possession data"}

    try:
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        tabs, errors = [], []

        for sheet in _week_tabs(sheets):
            if only_sheet and sheet.strip().lower() != only_sheet.strip().lower():
                continue
            try:
                used = graph_client.get_excel_used_range_with_formulas(drive_id, item_id, sheet)
                values, formulas, address = used["values"], used["formulas"], used["address"]
                if not values or len(values) < 2:
                    continue

                # Header row AND column — the row is needed to know where the
                # matter rows start, so this cannot use _find_col_by_header.
                hr = hc = None
                wanted = {n.lower() for n in POSSESSION_HEADERS}
                for ri in range(min(20, len(values))):
                    for ci in range(len(values[ri])):
                        if str(values[ri][ci] or "").strip().lower() in wanted:
                            hr, hc = ri, ci
                            break
                    if hr is not None:
                        break
                if hr is None:
                    errors.append("%s: no Possession column" % sheet)
                    continue

                range_start_row = 1
                if address and "!" in address:
                    m = re.match(r"[A-Z]+(\d+)", address.split("!")[1])
                    if m:
                        range_start_row = int(m.group(1))

                letter = _col_letter(hc)
                changed, kept, unknown, formula_cells = [], [], 0, []
                for ri in range(hr + 1, len(values)):
                    row = values[ri]
                    existing = str(row[hc] or "").strip() if hc < len(row) else ""
                    cell_a = str(row[0] or "").strip() if row else ""
                    m = re.match(r"(\d{3,})", cell_a)
                    want = mapping.get(m.group(1)) if m else None

                    if not want:
                        if m:
                            unknown += 1
                    elif _is_formula_cell(formulas, ri, hc):
                        # The formula guard — never write over a formula.
                        formula_cells.append("%s%d" % (letter, range_start_row + ri))
                    elif existing and existing.lower() not in POSSESSION_OURS:
                        # Someone typed their own note here. Theirs wins.
                        kept.append("%s%d=%s" % (letter, range_start_row + ri, existing))
                    elif existing != want:
                        changed.append((range_start_row + ri, want))

                # Write CONTIGUOUS RUNS of changed cells, not the whole column.
                #
                # Writing the column in one PATCH would mean sending back every
                # untouched cell's own value to preserve it — and for the blank
                # ones that writes an empty STRING where Excel currently has a
                # genuinely blank cell. ISBLANK and COUNTBLANK stop agreeing, and
                # the used range on these tabs runs 400+ rows past the data, so
                # one 10-cell update would have rewritten 412 cells.
                #
                # Runs keep every write to a cell we actually mean to change. The
                # matters for a settlement week sit together, so this is a handful
                # of calls, not one per row.
                runs = []
                for excel_row, want in changed:
                    if runs and excel_row == runs[-1][0] + len(runs[-1][1]):
                        runs[-1][1].append([want])
                    else:
                        runs.append((excel_row, [[want]]))

                written_ranges = []
                for start_row, block in runs:
                    addr = ("%s%d" % (letter, start_row) if len(block) == 1
                            else "%s%d:%s%d" % (letter, start_row, letter,
                                                start_row + len(block) - 1))
                    written_ranges.append(addr)
                    if not dry_run:
                        graph_client.update_excel_range(drive_id, item_id, sheet, addr, block)
                if changed and not dry_run:
                    # Shade only the tenanted ones, and only the ones just
                    # written — a handful per tab, so the round trips are bounded.
                    for excel_row, want in changed:
                        fill = POSSESSION_FILL.get(want)
                        if fill:
                            try:
                                graph_client.set_excel_cell_fill(
                                    drive_id, item_id, sheet,
                                    "%s%d" % (letter, excel_row), fill)
                            except Exception:
                                pass  # the value landed; the colour is decoration
                    logger.info("Possession: %s - %d written in %d run(s)",
                                sheet, len(changed), len(runs))

                tabs.append({
                    "sheet": sheet,
                    "column": letter,
                    "ranges": written_ranges,
                    "written": len(changed),
                    "values": sorted({w for _, w in changed}),
                    "left_alone_human": kept,
                    "formula_cells_not_written": formula_cells,
                    "no_answer_from_apollo": unknown,
                })
            except Exception as sheet_err:
                errors.append("%s: %s" % (sheet, sheet_err))

        return {
            "success": True,
            "dry_run": dry_run,
            "apollo_knows": len(mapping),
            "tabs": tabs,
            "total_written": sum(t["written"] for t in tabs),
            "errors": errors,
        }
    except Exception as e:
        logger.error("Possession sync failed: %s", e, exc_info=True)
        return {"success": False, "error": str(e)}


@app.route("/api/possession-sync", methods=["POST", "GET"])
def api_possession_sync():
    """POST [?dry=1][&sheet=<tab name>][&token=] - fill the Possession column on
    the weekly tabs from what Apollo knows. Safe to re-run: it only writes cells
    that would change, and never touches one a human has written in."""
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required:
        supplied = request.args.get("token") or (request.get_json(silent=True) or {}).get("token")
        if supplied != required:
            return jsonify({"success": False, "error": "unauthorized"}), 401
    result = _sync_possession(
        dry_run=request.args.get("dry") == "1",
        only_sheet=request.args.get("sheet"),
    )
    return jsonify(result), (200 if result.get("success") else 400)


# ---------------------------------------------------------------------------
#  Responsible — who owns the matter, filled from Apollo (Jai, 2026-09-15).
#
#  Purchases are Zane's, sales Thomas's, and matters Sheriff chooses are his
#  alone. Apollo decides (responsible.js); this writes the NAME in that person's
#  own workbook colour — the colours in the tab's colour guide (MS / Z / TR) —
#  so the column reads the way each person already shades their cells.
#
#  Same rules as Possession above: found by HEADER; a matter Apollo does not
#  answer for is left alone; a cell holding anything but one of Apollo's
#  names (its `people` list, see _responsible_ours) is someone's own note and
#  is left alone and reported; a formula cell is never written; only cells
#  that change are written, in contiguous runs.
# ---------------------------------------------------------------------------
APOLLO_RESPONSIBLE_URL = os.getenv(
    "APOLLO_RESPONSIBLE_URL",
    "https://australia-southeast1-post-exchange-lw-platform.cloudfunctions.net/responsibleLookup",
)
RESPONSIBLE_HEADERS = ["responsible", "responsible person"]
# The names this tracker always treats as Apollo's own. NOT the whole list any
# more: Apollo sends its `people` with the lookup (below), so a person added
# there is rewritable here without a tracker change. Before that, "Nate"
# (transfers, 2026-09-26) was missing from this set: the first write landed,
# and every hourly run after treated it as a human note — a transfer moved to
# Sheriff or Zane in Apollo never changed on the sheet (Jai, 2026-10-01).
RESPONSIBLE_OURS = {"zane", "thomas", "sheriff", ""}


def _fetch_responsible_map():
    """Ask Apollo. Returns (matters, people):
        matters = { "75318": {"value": "Zane", "fill": "#156082", "font": "#FFFFFF"}, ... }
        people  = ["Zane", "Thomas", "Sheriff", "Nate"]  — every name Apollo may write
    `people` is empty from an Apollo that predates it; the sync copes."""
    token = os.getenv("FIREBASE_WORKSPACE_TOKEN", "") or APOLLO_INGEST_TOKEN
    if not token:
        raise RuntimeError("FIREBASE_WORKSPACE_TOKEN not set")
    r = requests.get(APOLLO_RESPONSIBLE_URL, params={"token": token}, timeout=90)
    r.raise_for_status()
    data = r.json() or {}
    people = data.get("people") or []
    if not isinstance(people, list):
        people = []
    return (data.get("matters", {}) or {}), people


def _responsible_ours(mapping, people):
    """Lower-cased names a Responsible cell may hold and still be Apollo's to
    rewrite: the fixed set, every name in Apollo's `people`, and every name
    Apollo is sending right now (each of those is one Apollo writes, so a cell
    holding it was written by Apollo — this also covers an Apollo that has not
    started sending `people` yet)."""
    ours = set(RESPONSIBLE_OURS)
    for p in people or []:
        name = str(p or "").strip().lower()
        if name:
            ours.add(name)
    for want in (mapping or {}).values():
        name = str((want or {}).get("value") or "").strip().lower() if isinstance(want, dict) else ""
        if name:
            ours.add(name)
    return ours


def _sync_responsible(dry_run=False, only_sheet=None, recolour=False):
    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return {"success": False, "error": missing}

    import re
    try:
        mapping, people = _fetch_responsible_map()
    except Exception as e:
        return {"success": False, "error": "could not reach Apollo: %s" % e}
    if not mapping:
        return {"success": False, "error": "Apollo returned no responsible data"}
    ours = _responsible_ours(mapping, people)

    try:
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        tabs, errors = [], []
        wanted = {n.lower() for n in RESPONSIBLE_HEADERS}

        for sheet in _week_tabs(sheets):
            if only_sheet and sheet.strip().lower() != only_sheet.strip().lower():
                continue
            try:
                used = graph_client.get_excel_used_range_with_formulas(drive_id, item_id, sheet)
                values, formulas, address = used["values"], used["formulas"], used["address"]
                if not values or len(values) < 2:
                    continue

                hr = hc = None
                for ri in range(min(20, len(values))):
                    for ci in range(len(values[ri])):
                        if str(values[ri][ci] or "").strip().lower() in wanted:
                            hr, hc = ri, ci
                            break
                    if hr is not None:
                        break
                if hr is None:
                    # Older tabs pre-date the column. Not an error worth an alarm.
                    continue

                range_start_row = 1
                if address and "!" in address:
                    m = re.match(r"[A-Z]+(\d+)", address.split("!")[1])
                    if m:
                        range_start_row = int(m.group(1))

                letter = _col_letter(hc)
                changed, kept, unknown, repaint, formula_cells = [], [], 0, [], []
                for ri in range(hr + 1, len(values)):
                    row = values[ri]
                    existing = str(row[hc] or "").strip() if hc < len(row) else ""
                    cell_a = str(row[0] or "").strip() if row else ""
                    m = re.match(r"(\d{3,})", cell_a)
                    want = mapping.get(m.group(1)) if m else None
                    value = str((want or {}).get("value") or "").strip()

                    if not value:
                        if m:
                            unknown += 1
                    elif _is_formula_cell(formulas, ri, hc):
                        # The formula guard — never write over (or repaint) a formula.
                        formula_cells.append("%s%d" % (letter, range_start_row + ri))
                    elif existing and existing.lower() not in ours:
                        kept.append("%s%d=%s" % (letter, range_start_row + ri, existing))
                    elif existing != value:
                        changed.append((range_start_row + ri, value, want.get("fill"), want.get("font")))
                    elif recolour:
                        # Already Apollo's name — re-shade it without rewriting it.
                        repaint.append((range_start_row + ri, value, want.get("fill"), want.get("font")))

                runs = []
                for excel_row, value, _f, _t in changed:
                    if runs and excel_row == runs[-1][0] + len(runs[-1][1]):
                        runs[-1][1].append([value])
                    else:
                        runs.append((excel_row, [[value]]))

                written_ranges = []
                for start_row, block in runs:
                    addr = ("%s%d" % (letter, start_row) if len(block) == 1
                            else "%s%d:%s%d" % (letter, start_row, letter,
                                                start_row + len(block) - 1))
                    written_ranges.append(addr)
                    if not dry_run:
                        graph_client.update_excel_range(drive_id, item_id, sheet, addr, block)
                # Colour in RUNS of the same person, not cell by cell. Two Graph
                # calls per cell was ~150 round trips on one tab, which outlived
                # the request and got the worker killed part-way through the
                # colouring (2026-09-14: names landed, white text did not).
                colour_runs = []
                for excel_row, v, fill, font in sorted(changed + repaint):
                    last = colour_runs[-1] if colour_runs else None
                    if last and excel_row == last[1] + 1 and v == last[2]:
                        last[1] = excel_row
                    else:
                        colour_runs.append([excel_row, excel_row, v, fill, font])
                if colour_runs and not dry_run:
                    for start, end, _v, fill, font in colour_runs:
                        addr = ("%s%d" % (letter, start) if start == end
                                else "%s%d:%s%d" % (letter, start, letter, end))
                        try:
                            if fill:
                                graph_client.set_excel_cell_fill(drive_id, item_id, sheet, addr, fill)
                            if font:
                                graph_client.set_excel_cell_font_color(drive_id, item_id, sheet, addr, font)
                        except Exception:
                            pass  # the name landed; the colour is decoration
                    logger.info("Responsible: %s - %d written, %d coloured in %d run(s)",
                                sheet, len(changed), len(changed) + len(repaint), len(colour_runs))

                tabs.append({
                    "sheet": sheet,
                    "column": letter,
                    "ranges": written_ranges,
                    "written": len(changed),
                    "values": sorted({v for _, v, _f, _t in changed}),
                    "coloured": len(changed) + len(repaint),
                    "colour_runs": len(colour_runs),
                    "left_alone_human": kept,
                    "formula_cells_not_written": formula_cells,
                    "no_answer_from_apollo": unknown,
                })
            except Exception as sheet_err:
                errors.append("%s: %s" % (sheet, sheet_err))

        return {
            "success": True,
            "dry_run": dry_run,
            "apollo_knows": len(mapping),
            "apollo_names": sorted(n for n in ours if n),
            "tabs": tabs,
            "total_written": sum(t["written"] for t in tabs),
            "errors": errors,
        }
    except Exception as e:
        logger.error("Responsible sync failed: %s", e, exc_info=True)
        return {"success": False, "error": str(e)}


@app.route("/api/responsible-sync", methods=["POST", "GET"])
def api_responsible_sync():
    """POST [?dry=1][&sheet=<tab name>][&token=] - fill the Responsible column on
    the weekly tabs from Apollo. Safe to re-run: writes only cells that would
    change, never one a human has written in."""
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required:
        supplied = request.args.get("token") or (request.get_json(silent=True) or {}).get("token")
        if supplied != required:
            return jsonify({"success": False, "error": "unauthorized"}), 401
    # recolour=1 also re-shades cells already holding Apollo's name (one-off
    # repair after the 2026-09-14 first run lost its white text).
    dry = request.args.get("dry") == "1"
    kwargs = dict(dry_run=dry, only_sheet=request.args.get("sheet"),
                  recolour=request.args.get("recolour") == "1")
    if not dry:
        # A real run is dozens of Graph writes. Inside the request it outlived
        # gunicorn's 30s worker timeout and was killed part-way (2026-09-14), so
        # it runs in the background — like the hourly job — and is read back
        # with /api/adj-note/peek.
        import threading
        threading.Thread(target=lambda: logger.info("Responsible sync (manual): %s",
                                                    _sync_responsible(**kwargs)),
                         daemon=True).start()
        return jsonify({"success": True, "started": True, "note": "running in the background"}), 202
    result = _sync_responsible(**kwargs)
    return jsonify(result), (200 if result.get("success") else 400)


@app.route("/api/sheet-headers", methods=["GET"])
def api_sheet_headers():
    """GET — dump the header row of each weekly tab.

    Diagnostic. Exists because Apollo used to address its notes by column LETTER,
    which is positional: deleting the PEXA Notes column on 2026-08-23 shifted
    everything right of it one place left and Apollo's FSO notes started landing
    in Sign off. Knowing what the headers actually say is what lets us find the
    column by name instead of by position."""
    import re
    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        want = _week_tabs(sheets)
        # Apollo's daily health check reads this: a workbook with no weekly tab
        # at all (the wrong file, or a new month not set up) is a failure too.
        if not want:
            return jsonify({"success": False, "error": "no weekly tab in the workbook (tabs: %s)" % ", ".join(sheets[:30]),
                            "sheets": []}), 500
        # One tab is enough to read the layout, and reading them all is what took
        # this 512MB instance down before.
        only = request.args.get("sheet")
        if only:
            want = [s for s in want if s == only]
        want = want[:2]
        out = []
        for sheet in want:
            values, address = graph_client.get_excel_used_range(drive_id, item_id, sheet)
            # The weekly tabs open with a summary block (settlement counts, day
            # names, standing notes) and the real header sits above the first
            # matter row, further down than you would guess — row 12 was not far
            # enough. Caller can widen it.
            try:
                upto = int(request.args.get("rows", "30"))
            except ValueError:
                upto = 30
            rows = []
            for ri in range(min(max(1, upto), len(values))):
                cells = [(chr(65 + ci) if ci < 26 else "?" + str(ci), str(values[ri][ci] or "").strip())
                         for ci in range(min(20, len(values[ri])))]
                cells = [c for c in cells if c[1]]
                if cells:
                    rows.append({"row": ri + 1, "cells": cells})
            out.append({"sheet": sheet, "address": address, "topRows": rows})
            del values
        return jsonify({"success": True, "sheets": out})
    except Exception as e:
        logger.error("sheet-headers failed: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


# ── Physical settlements tab (Sheriff/Zane, 19 Oct 2026) ─────────────────────
# Sheriff added a "Physicals" tab to the settlements workbook. When a matter is
# set to Physical in Apollo, Apollo asks for it to be put on that tab: the
# matter ("76228 PHYSICAL"), its jurisdiction and its settlement date. Every
# other column (Transfer, Adjustments, Agent, Bank + shortfall, Stamp Duty,
# Sign Off, Reason for Physical) is the team's — never written. A matter
# already on the tab is left exactly as it is.

def _physicals_tab(sheets):
    """The tab named "Physicals" (any case; "Physical" too), or None."""
    for s in sheets or []:
        if str(s).strip().lower() in ("physicals", "physical", "physical settlements"):
            return s
    return None


def _physical_row_plan(values, address, matter, state, settle):
    """Where the matter goes on the Physicals tab, from the tab's used range.
    -> {"already": row} | {"row": n, "cells": {"A": .., "B": .., "C": ..}} | {"error": ..}

    The header row is the one with "Jurisdiction" in it. Column A is the matter;
    the jurisdiction and settlement date columns are found by their header
    ("Settlement Date" that is not column A). The new row goes under the last
    row with anything in column A."""
    import re
    m = re.search(r"!\$?([A-Z]+)\$?(\d+)", str(address or ""))
    first_row = int(m.group(2)) if m else 1
    first_col = m.group(1) if m else "A"
    if first_col != "A":
        return {"error": "the Physicals tab does not start in column A (%s)" % address}
    head_i = None
    for i, row in enumerate(values or []):
        if any(str(c or "").strip().lower() == "jurisdiction" for c in row):
            head_i = i
            break
    if head_i is None:
        return {"error": "no header row with \"Jurisdiction\" on the Physicals tab"}
    head = [str(c or "").strip().lower() for c in values[head_i]]
    j_col = head.index("jurisdiction")
    s_col = next((i for i, h in enumerate(head) if i > 0 and h.startswith("settlement date")), None)
    if s_col is None:
        return {"error": "no \"Settlement Date\" column on the Physicals tab"}
    last = head_i
    for i in range(head_i + 1, len(values)):
        a = str(values[i][0] if values[i] else "").strip()
        if a:
            last = i
            if re.match(r"^%s\b" % re.escape(matter), a):
                return {"already": first_row + i}
    cells = {"A": "%s PHYSICAL" % matter, _col_letter(j_col): state or ""}
    if settle:
        cells[_col_letter(s_col)] = settle
    return {"row": first_row + last + 1, "cells": cells}


@app.route("/api/physicals/add", methods=["POST"])
def api_physicals_add():
    """POST {matterNumber, state, settlementDate ('YYYY-MM-DD'), token} — put the
    matter on the Physicals tab unless it is already there. dry: true → plan only."""
    import re
    data = request.get_json(silent=True) or {}
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required and str(data.get("token", "")) != required:
        return jsonify({"success": False, "error": "unauthorized"}), 401
    matter = str(data.get("matterNumber") or "").strip()
    if not re.fullmatch(r"\d{3,}", matter):
        return jsonify({"success": False, "error": "matterNumber is required"}), 400
    state = str(data.get("state") or "").strip().upper()[:3]
    settle = str(data.get("settlementDate") or "").strip()[:10]
    if settle and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", settle):
        settle = ""
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        drive_id, item_id = graph_client.resolve_sharing_url(os.getenv("SHAREPOINT_EXCEL_URL", ""))
        tab = _physicals_tab(graph_client.get_excel_worksheets(drive_id, item_id))
        if not tab:
            return jsonify({"success": False, "code": "no_tab", "error": "no Physicals tab in this month's workbook"}), 404
        values, address = graph_client.get_excel_used_range(drive_id, item_id, tab)
        plan = _physical_row_plan(values, address, matter, state, settle)
        del values
        if plan.get("error"):
            return jsonify({"success": False, "error": plan["error"]}), 409
        if plan.get("already"):
            return jsonify({"success": True, "already": True, "row": plan["already"], "sheet": tab}), 200
        if data.get("dry") is True:
            return jsonify({"success": True, "dry": True, "row": plan["row"], "cells": plan["cells"], "sheet": tab}), 200
        for col, val in plan["cells"].items():
            graph_client.update_excel_range(drive_id, item_id, tab, "%s%d" % (col, plan["row"]), [[val]])
        logger.info("physicals: %s added to %s row %d", matter, tab, plan["row"])
        return jsonify({"success": True, "added": True, "row": plan["row"], "cells": plan["cells"], "sheet": tab}), 200
    except Exception as e:
        logger.error("physicals/add failed: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500



# ── Physicals tab: keeping the row up to date (Jai, 19 Oct 2026) ────────────
# Apollo sends what changed on a physical matter: a step ticked (a note for its
# column), the settlement date, the reason. A note goes ABOVE the team's text in
# the cell (never replaces it) and is never written twice; the settlement date
# is Apollo's (Key Dates owns it) and is overwritten. A matter not on the tab yet
# is added first.

PHYSICALS_COLUMNS = ("transfer", "adjustments", "agent", "bank + shortfall", "stamp duty", "sign off",
                     "reason for physical")


def _physicals_header(values):
    """-> (header row index, {name: col index}) for the Physicals tab, or (None, {})."""
    for i, row in enumerate(values or []):
        head = [str(c or "").strip().lower() for c in row]
        if "jurisdiction" in head:
            cols = {h: j for j, h in enumerate(head) if h in PHYSICALS_COLUMNS}
            cols["jurisdiction"] = head.index("jurisdiction")
            s = next((j for j, h in enumerate(head) if j > 0 and h.startswith("settlement date")), None)
            if s is not None:
                cols["settlement date"] = s
            return i, cols
    return None, {}


def _physicals_update_plan(values, address, matter, state, settle, reason, notes):
    """Pure. -> {"row", "cells": {addr: value}, "written": [..], "already": [..], "skipped": [..],
    "added": bool} or {"error"}."""
    import re
    plan = _physical_row_plan(values, address, matter, state, settle)
    if plan.get("error"):
        return plan
    m = re.search(r"!\$?([A-Z]+)\$?(\d+)", str(address or ""))
    first_row = int(m.group(2)) if m else 1
    head_i, cols = _physicals_header(values)
    cells, written, already, skipped = {}, [], [], []
    if plan.get("already"):
        row, added = plan["already"], False
        current = values[row - first_row]
    else:
        row, added = plan["row"], True
        for col, val in plan["cells"].items():
            cells["%s%d" % (col, row)] = val
        current = []

    def cur(ci):
        return current[ci] if ci < len(current) else ""

    if settle and not added and "settlement date" in cols:
        cells["%s%d" % (_col_letter(cols["settlement date"]), row)] = settle
    text_for = {}
    for n in notes or []:
        col = str((n or {}).get("column") or "").strip().lower()
        text = str((n or {}).get("text") or "").strip()
        if not text:
            continue
        if col not in cols:
            skipped.append({"column": col, "text": text, "error": "no \"%s\" column on the Physicals tab" % col})
            continue
        text_for.setdefault(col, []).append(text)
    if reason:
        if "reason for physical" in cols:
            text_for.setdefault("reason for physical", []).append(str(reason).strip())
        else:
            skipped.append({"column": "reason for physical", "text": reason, "error": "no Reason for Physical column"})
    for col, texts in text_for.items():
        ci = cols[col]
        existing = str(cur(ci) or "")
        new = [t for t in texts if not _note_already_in(existing, t)]
        already += [{"column": col, "text": t} for t in texts if t not in new]
        if not new:
            continue
        # newest first, above the team's text
        cells["%s%d" % (_col_letter(ci), row)] = "\n".join(list(reversed(new)) + ([existing] if existing.strip() else []))
        written += [{"column": col, "text": t} for t in new]
    return {"row": row, "added": added, "cells": cells, "written": written, "already": already, "skipped": skipped}


@app.route("/api/physicals/update", methods=["POST"])
def api_physicals_update():
    """POST {matterNumber, state, settlementDate?, reason?, notes: [{column, text}], dry?, token?}."""
    import re
    data = request.get_json(silent=True) or {}
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required and str(data.get("token", "")) != required:
        return jsonify({"success": False, "error": "unauthorized"}), 401
    matter = str(data.get("matterNumber") or "").strip()
    if not re.fullmatch(r"\d{3,}", matter):
        return jsonify({"success": False, "error": "matterNumber is required"}), 400
    state = str(data.get("state") or "").strip().upper()[:3]
    settle = str(data.get("settlementDate") or "").strip()[:10]
    if settle and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", settle):
        settle = ""
    notes = data.get("notes") if isinstance(data.get("notes"), list) else []
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        drive_id, item_id = graph_client.resolve_sharing_url(os.getenv("SHAREPOINT_EXCEL_URL", ""))
        tab = _physicals_tab(graph_client.get_excel_worksheets(drive_id, item_id))
        if not tab:
            return jsonify({"success": False, "code": "no_tab", "error": "no Physicals tab in the workbook"}), 404
        values, address = graph_client.get_excel_used_range(drive_id, item_id, tab)
        plan = _physicals_update_plan(values, address, matter, state, settle, str(data.get("reason") or "").strip(), notes)
        del values
        if plan.get("error"):
            return jsonify({"success": False, "error": plan["error"]}), 409
        if data.get("dry") is not True:
            for addr, val in plan["cells"].items():
                graph_client.update_excel_range(drive_id, item_id, tab, addr, [[val]])
            if plan["cells"]:
                logger.info("physicals: %s row %d updated (%s)", matter, plan["row"], ", ".join(plan["cells"]))
        out = dict(plan, success=True, sheet=tab, dry=data.get("dry") is True)
        return jsonify(out), 200
    except Exception as e:
        logger.error("physicals/update failed: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


# ---------------------------------------------------------------------------
#  The two search-date columns (Jai, 11 Dec 2026).
#
#  "Dates Searches Ordered" and "Date Searches or Adjustment Sheet Received",
#  added by hand to the 21 December - 8 January tab (and to come on later tabs).
#  Apollo owns what is in them: for each matter row it sends what each cell
#  should hold — a date, "N/A", or nothing — and this writes it:
#    · a date or N/A  → the value, light green;
#    · nothing yet    → blank, light red.
#  A date goes in as a real Excel date (dd/mm/yyyy), so the column sorts.
#  Found by HEADER, per tab; a tab without the columns is skipped. A cell
#  holding a formula, or anything a person typed that is not a date or N/A,
#  is left alone. One tab per call: one read, then only the cells that changed
#  (with `paint`, every cell's colour is put right too, in runs).
SEARCH_DATE_COLS = {
    "f": ["dates searches ordered", "date searches ordered", "searches ordered"],
    "g": ["date searches or adjustment sheet received", "date searches received/adjustment sheet received",
          "date searches received / adjustment sheet received", "date searches received",
          "date searches or adjustment sheet recieved"],
    # "What is Outstanding" (Jai, 11 Dec 2026): TEXT, not a date — which searches
    # are not back yet. Apollo owns the column: the cell is replaced each run
    # (a formula is left). Red when the row says `oRed`, else green.
    "o": ["what is outstanding", "what is outstanding?", "whats outstanding", "what's outstanding"],
}
SEARCH_DATE_GREEN = "#92D050"   # the sheet's own bright green, black text (Jai, 11 Dec 2026)
SEARCH_DATE_RED = "#FFC7CE"


def _excel_serial(ddmmyyyy):
    """'10/12/2026' -> Excel's day number (46366), or None."""
    import re
    from datetime import date
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", str(ddmmyyyy or "").strip())
    if not m:
        return None
    try:
        return (date(int(m.group(3)), int(m.group(2)), int(m.group(1))) - date(1899, 12, 30)).days
    except ValueError:
        return None


def _search_date_cell_state(cur, formula, want):
    """What to do with one cell. `want` is '', 'N/A' or 'dd/mm/yyyy'.
    -> ("leave", why) | ("same", value) | ("write", value)   value: '' | 'N/A' | int serial"""
    import re
    if isinstance(formula, str) and formula.startswith("="):
        return "leave", "formula"
    want = str(want or "").strip()
    if want and want.upper() != "N/A":
        target = _excel_serial(want)
        if target is None:
            return "leave", "bad date sent"
    else:
        target = "N/A" if want else ""
    if cur is None or (isinstance(cur, str) and not cur.strip()):
        now = ""
    elif isinstance(cur, bool):
        return "leave", "typed by hand"
    elif isinstance(cur, (int, float)):
        now = int(cur)
    else:
        s = str(cur).strip()
        if s.upper() == "N/A":
            now = "N/A"
        elif re.fullmatch(r"\d{2}/\d{2}/\d{4}", s) and _excel_serial(s) is not None:
            now = _excel_serial(s)
        else:
            return "leave", "typed by hand"
    return ("same", target) if now == target else ("write", target)


def _sync_search_dates(drive_id, item_id, sheet, matters, dry=False, paint=False):
    import re
    data = graph_client.get_excel_used_range_with_formulas(drive_id, item_id, sheet)
    values, formulas, address = data["values"], data["formulas"], data["address"]
    out = {"sheet": sheet, "written": [], "painted": [], "left": [], "rows": 0, "columns": {}}
    if not values or len(values) < 2:
        out["skipped"] = "empty tab"
        return out
    cols = {k: _find_col_by_header(values, names) for k, names in SEARCH_DATE_COLS.items()}
    cols = {k: c for k, c in cols.items() if c is not None}
    out["columns"] = {k: _col_letter(c) for k, c in cols.items()}
    if not cols:
        out["skipped"] = "no search-date columns on this tab"
        return out
    start = 1
    if address and "!" in address:
        m = re.match(r"[A-Z]+(\d+)", address.split("!")[1])
        if m:
            start = int(m.group(1))
    header_row = 0
    for ri in range(min(20, len(values))):
        if any(str(values[ri][c] or "").strip().lower() in SEARCH_DATE_COLS[k] for k, c in cols.items() if c < len(values[ri])):
            header_row = ri
            break
    colour_of = {}   # (key, ri) -> fill, for the colour pass
    to_write = {}    # key -> {ri: value}
    for ri in range(header_row + 1, len(values)):
        m = re.match(r"(\d{3,6})(?!\d)", str(values[ri][0] or "").strip())
        if not m or m.group(1) not in matters:
            continue
        want_row = matters[m.group(1)] or {}
        out["rows"] += 1
        for key, c in cols.items():
            if key not in want_row or c >= len(values[ri]):
                continue
            cell = f"{_col_letter(c)}{start + ri}"
            formula = formulas[ri][c] if ri < len(formulas) and c < len(formulas[ri]) else None
            if key == "o":
                value = str(want_row[key] or "").strip()
                if isinstance(formula, str) and formula.startswith("="):
                    verdict, value = "leave", "formula"
                else:
                    verdict = "same" if str(values[ri][c] if values[ri][c] is not None else "").strip() == value else "write"
            else:
                verdict, value = _search_date_cell_state(values[ri][c], formula, want_row[key])
            if verdict == "leave":
                out["left"].append({"cell": cell, "why": value})
                continue
            fill = SEARCH_DATE_GREEN if value != "" else SEARCH_DATE_RED
            if key == "o" and want_row.get("oRed"):
                fill = SEARCH_DATE_RED
            if verdict == "write":
                to_write.setdefault(key, {})[ri] = value
                colour_of[(key, ri)] = fill
                out["written"].append({"cell": cell, "value": str(want_row[key] or ""), "fill": fill})
            elif paint:
                colour_of[(key, ri)] = fill
    # One call a column for the values: a block from the first changed row to the
    # last, with null for every cell that is not ours to change (Graph leaves a
    # null cell exactly as it is). Cell-by-cell was ~90 calls a tab and Microsoft
    # answered 429 Too Many Requests part-way (11 Dec 2026).
    for key, rows_vals in to_write.items():
        letter = _col_letter(cols[key])
        first, last = min(rows_vals), max(rows_vals)
        block = [[rows_vals.get(ri)] for ri in range(first, last + 1)]
        formats = [[("dd/mm/yyyy" if isinstance(rows_vals[ri], int) else "General") if ri in rows_vals else None]
                   for ri in range(first, last + 1)]
        if not dry:
            graph_client.patch_excel_range_values(drive_id, item_id, sheet, f"{letter}{start + first}:{letter}{start + last}", block, formats)
    # The colours, in runs of neighbouring rows of one colour. Black text is set
    # ONCE a column, from the first coloured row to the last (one call, not one a
    # run): the column had white text, unreadable on the fills.
    for key, c in cols.items():
        rows = sorted(ri for (k, ri) in colour_of if k == key)
        if rows and not dry:
            letter = _col_letter(c)
            graph_client.set_excel_range_font(drive_id, item_id, sheet, f"{letter}{start + rows[0]}:{letter}{start + rows[-1]}", "#000000")
        i = 0
        while i < len(rows):
            j = i
            while j + 1 < len(rows) and rows[j + 1] == rows[j] + 1 and colour_of[(key, rows[j + 1])] == colour_of[(key, rows[i])]:
                j += 1
            letter = _col_letter(c)
            addr = f"{letter}{start + rows[i]}" if i == j else f"{letter}{start + rows[i]}:{letter}{start + rows[j]}"
            out["painted"].append({"range": addr, "fill": colour_of[(key, rows[i])]})
            i = j + 1
    # Every run's fill in a few requests (20 a request), not one call a run: the
    # 116-row tab was some 60 calls and ran past the two-minute limit (11 Dec 2026).
    if out["painted"] and not dry:
        graph_client.set_excel_fills(drive_id, item_id, sheet, [(p["range"], p["fill"]) for p in out["painted"]])
    return out


@app.route("/api/search-dates/tabs", methods=["GET"])
def api_search_dates_tabs():
    """GET [?from=YYYY-MM-DD] — the weekly tabs that end on or after `from`
    (default: a week ago). Names only; no tab is read."""
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        since = str(request.args.get("from") or (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d"))[:10]
        tabs = [{"sheet": s, "end": _week_tab_end_iso(s)} for s in _week_tabs(sheets)]
        return jsonify({"success": True, "from": since, "tabs": [t for t in tabs if t["end"] and t["end"] >= since]})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/search-dates", methods=["POST"])
def api_search_dates():
    """POST {sheet, matters: {"76901": {"f": "10/12/2026"|"N/A"|"", "g": ...}}[, dry][, paint][, token]}
    — put the two search-date columns right on ONE weekly tab."""
    data = request.get_json(silent=True) or {}
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required and str(data.get("token", "")) != required:
        return jsonify({"success": False, "error": "unauthorized"}), 401
    sheet = str(data.get("sheet") or "").strip()
    matters = data.get("matters")
    if not sheet or not isinstance(matters, dict):
        return jsonify({"success": False, "error": "sheet and matters are required"}), 400
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        if sheet not in _week_tabs(sheets):
            return jsonify({"success": False, "error": "not a weekly tab of the workbook: %s" % sheet}), 400
        out = _sync_search_dates(drive_id, item_id, sheet, {str(k): v for k, v in matters.items()},
                                 dry=bool(data.get("dry")), paint=bool(data.get("paint")))
        out.update({"success": True, "dry": bool(data.get("dry"))})
        return jsonify(out)
    except Exception as e:
        logger.error("search-dates failed on %s: %s", sheet, e)
        return jsonify({"success": False, "error": str(e)}), 500


# ---------------------------------------------------------------------------
#  Colour check for Apollo's notes, a tab at a time (Jai, 11 Dec 2026).
#
#  A note's words can land without its colour (the paint call after the text
#  fails quietly when Microsoft or this service is struggling): 76824's
#  Adjustments cell said "Adj served on O/S" in Thomas's purple, and three SD
#  cells said "SD lodged" in the paralegals' grey. The cell takes the colour of
#  its TOP line, so this reads each Apollo column on one weekly tab, works out
#  from the top line what colour the cell should be, and repaints the ones that
#  are wrong — only over no colour or one of Apollo's own colours for that
#  column. A colour a person chose is left. The text is never touched.
NOTE_LINE_KINDS = [
    # (what the top line starts with, the kinds whose colour is right — the first is painted)
    ("adj served on o/s", ["adjustments"]),
    ("searches all received", ["searchesreceived"]),
    ("sas received from o/s", ["sasreceived"]),
    ("sas prepared & sent to o/s", ["sasprepared"]),
    ("adjustments agreed", ["adjagreed"]),
    ("sd lodged", ["sdlodged"]),
    ("sd forms received", ["sdtodo"]),
    ("dol received", ["sdtodo"]),
    ("svd received", ["sdtodo"]),
    ("sd drafted", ["sdtodo", "sdreviewzane"]),              # a VIC purchase is Zane's blue
    ("sd draft sent to sheriff", ["sdreviewsheriff"]),
    ("sd draft sent to zane", ["sdreviewzane"]),
    ("sd draft sent to thomas", ["sdreviewthomas"]),
    ("dol ready for signing", ["sdreviewzane"]),
    ("dol edited by the other side", ["sdreviewzane"]),
    ("dol signed by all", ["sdreviewzane"]),
    ("mot ready in pexa", ["motready"]),
    ("bank invited to pexa", ["bank"]),
    ("cash", ["bank"]),
    ("mot invited to pexa", ["bank"]),
]
NOTE_COLOUR_COLUMNS = ["adjustments", "sd", "bank", "fso"]   # one kind per Apollo column (TTB holds a formula)
NOTE_COLOUR_HAND_MARKS = {"#C6EFCE", "#98FC04"}   # done-green, review green
NOTE_COLOUR_START = "#A5A5A5"                     # the paralegals' grey


def _kinds_for_top_line(line, column_kind):
    """The kinds whose colour suits a cell whose top line is `line`, or None
    when the line is not one of Apollo's or has no single right colour."""
    s = str(line or "").strip().lower()
    if not s.endswith("(from apollo)"):
        return None
    if column_kind == "fso":
        return ["fso"] if "sent to client" in s else None
    heads = set(APOLLO_KINDS[column_kind]["headers"])
    for start, kinds in NOTE_LINE_KINDS:
        if s.startswith(start) and set(APOLLO_KINDS[kinds[0]]["headers"]) & heads:
            return kinds
    return None


def _check_note_colours(drive_id, item_id, sheet, dry=False):
    import re
    values, address = graph_client.get_excel_used_range(drive_id, item_id, sheet)
    out = {"sheet": sheet, "checked": 0, "repainted": [], "left": [], "columns": {}}
    if not values or len(values) < 2:
        out["skipped"] = "empty tab"
        return out
    start = 1
    if address and "!" in address:
        m = re.match(r"[A-Z]+(\d+)", address.split("!")[1])
        if m:
            start = int(m.group(1))
    todo = []   # (cell, kinds, column_kind)
    for column_kind in NOTE_COLOUR_COLUMNS:
        col = _find_col_by_header(values, APOLLO_KINDS[column_kind]["headers"])
        if col is None:
            continue
        out["columns"][column_kind] = _col_letter(col)
        for ri in range(len(values)):
            if col >= len(values[ri]) or not re.match(r"\d{3,6}(?!\d)", str(values[ri][0] or "").strip()):
                continue
            lines = [ln for ln in str(values[ri][col] or "").splitlines() if ln.strip()]
            kinds = _kinds_for_top_line(lines[0], column_kind) if lines else None
            if kinds:
                todo.append((f"{_col_letter(col)}{start + ri}", kinds, column_kind))
    out["checked"] = len(todo)
    fills = graph_client.get_excel_cell_fills(drive_id, item_id, sheet, [t[0] for t in todo])
    for cell, kinds, column_kind in todo:
        now = fills.get(cell)
        if now is None:
            out["left"].append({"cell": cell, "why": "colour could not be read"})
            continue
        now = str(now).upper()
        right = {str(APOLLO_KINDS[k]["fill"]).upper() for k in kinds}
        if now in right:
            continue
        ours = {str(k["fill"]).upper() for k in APOLLO_KINDS.values()
                if set(k["headers"]) & set(APOLLO_KINDS[column_kind]["headers"])}
        if now not in (ours | {"", "#FFFFFF"}):
            out["left"].append({"cell": cell, "why": "a colour a person chose", "fill": now})
            continue
        spec = APOLLO_KINDS[kinds[0]]
        # People use two of these colours themselves: the done-green and the
        # review green mark a cell finished or under review by hand, whatever its
        # top line says. And the paralegals' grey is where a cell STARTS, so a
        # cell is never taken back to it. (The first dry run would have turned
        # hand-marked green cells grey — 11 Dec 2026.)
        if now in NOTE_COLOUR_HAND_MARKS or str(spec["fill"]).upper() == NOTE_COLOUR_START:
            out["left"].append({"cell": cell, "why": "may be marked by hand", "fill": now})
            continue
        if not dry:
            graph_client.set_excel_range_fill(drive_id, item_id, sheet, cell, spec["fill"])
            graph_client.set_excel_range_font(drive_id, item_id, sheet, cell, spec.get("font", APOLLO_FONT))
        out["repainted"].append({"cell": cell, "from": now or "no fill", "to": spec["fill"], "kind": kinds[0]})
    return out


@app.route("/api/note-colours", methods=["POST"])
def api_note_colours():
    """POST {sheet[, dry][, token]} — put the colour of Apollo's cells right on ONE weekly tab."""
    data = request.get_json(silent=True) or {}
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required and str(data.get("token", "")) != required:
        return jsonify({"success": False, "error": "unauthorized"}), 401
    sheet = str(data.get("sheet") or "").strip()
    if not sheet:
        return jsonify({"success": False, "error": "sheet is required"}), 400
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        if sheet not in _week_tabs(sheets):
            return jsonify({"success": False, "error": "not a weekly tab of the workbook: %s" % sheet}), 400
        out = _check_note_colours(drive_id, item_id, sheet, dry=bool(data.get("dry")))
        out.update({"success": True, "dry": bool(data.get("dry"))})
        if out["repainted"] and not data.get("dry"):
            logger.info("note colours put right on %s: %s", sheet, ", ".join(r["cell"] for r in out["repainted"]))
        return jsonify(out)
    except Exception as e:
        logger.error("note-colours failed on %s: %s", sheet, e)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/adj-note/recolour", methods=["POST"])
def api_adj_note_recolour():
    """POST {matterNumber, kind, onlyIfFill[, dry][, token]} — re-shade Apollo's
    cell for this matter and kind on every weekly tab, WITHOUT touching its text.

    Written for 11 Sep 2026: for a day Apollo's notes went out in #A02B93, which
    turned out to be Thomas's own colour. Rewriting the note would prepend it a
    second time, so this only puts the colour back. `onlyIfFill` is required and
    a cell is changed only while it still has exactly that fill — a cell someone
    has recoloured since is left alone."""
    import re
    data = request.get_json(silent=True) or {}
    required = os.getenv("APOLLO_NOTE_TOKEN", "")
    if required and str(data.get("token", "")) != required:
        return jsonify({"success": False, "error": "unauthorized"}), 401
    matter_num = str(data.get("matterNumber") or "").strip()
    kind = str(data.get("kind") or "").strip().lower()
    only_if = str(data.get("onlyIfFill") or "").strip().upper()
    dry = bool(data.get("dry"))
    spec = APOLLO_KINDS.get(kind)
    if not matter_num or not spec:
        return jsonify({"success": False, "error": "matterNumber and a known kind are required"}), 400
    if not re.fullmatch(r"#[0-9A-F]{6}", only_if):
        return jsonify({"success": False, "error": "onlyIfFill (e.g. #A02B93) is required"}), 400

    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        done, left = [], []
        for sheet in _week_tabs(sheets):
            try:
                values, address = graph_client.get_excel_used_range(drive_id, item_id, sheet)
                if not values or len(values) < 2:
                    continue
                col = _find_col_by_header(values, spec["headers"])
                if col is None:
                    continue
                start = 1
                if address and "!" in address:
                    m = re.match(r"[A-Z]+(\d+)", address.split("!")[1])
                    if m:
                        start = int(m.group(1))
                for ri in range(len(values)):
                    a = str(values[ri][0] or "").strip()
                    if not a.startswith(matter_num) or a[len(matter_num):len(matter_num) + 1].isdigit():
                        continue
                    cell = f"{_col_letter(col)}{start + ri}"
                    now = str(graph_client.get_excel_cell_fill(drive_id, item_id, sheet, cell) or "").upper()
                    if now != only_if:
                        left.append({"cell": f"{sheet}!{cell}", "fill": now})
                        continue
                    if not dry:
                        graph_client.set_excel_cell_fill(drive_id, item_id, sheet, cell, spec["fill"])
                        graph_client.set_excel_cell_font_color(drive_id, item_id, sheet, cell, spec.get("font", APOLLO_FONT))
                    done.append({"cell": f"{sheet}!{cell}", "from": now, "to": spec["fill"]})
            except Exception as sheet_err:
                left.append({"sheet": sheet, "error": str(sheet_err)})
        return jsonify({"success": True, "dry": dry, "matter": matter_num, "kind": kind,
                        "recoloured": done, "leftAlone": left})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ---------------------------------------------------------------------------
#  One wrong Apollo line in a cell, put right (Jai, 22 Oct 2026).
#
#  Apollo's 06:45 row-move re-send dated notes by when they last LANDED, not
#  when they happened, so 28 cells on 12 matters got a second copy of a note
#  with the wrong date (75689: "Adj served on O/S 17/10/2026" under the right
#  "08/10/2026"). Apollo works out each wrong line and the right one from its
#  own audit trail and sends them here, one at a time.
#
#  What this is allowed to touch, and nothing else:
#   - only a line that is EXACTLY `from` (spaces at its ends ignored), and
#     only an Apollo line — both `from` and `to` must end "(From apollo)";
#   - where the right line is already in the cell, the wrong copy is taken
#     out; otherwise it becomes the right line, where it stood;
#   - every other line keeps its text, spacing and order; the cell's fill and
#     font are not written at all (a values-only write);
#   - a formula cell is refused, as for every Apollo write;
#   - only the matter's rows on the weekly tabs named (all weekly tabs if none).
#  A cell with no wrong line but the right one is "already_right" (put right
#  before — by an earlier run, or by the team), so Apollo counts it done.
#  One tab failing (a Graph error) does not lose what was done on the others:
#  its error is listed and the rest go on.
#  DRY BY DEFAULT: it writes only when the body says "dry": false.
# ---------------------------------------------------------------------------
def _replace_line_in(existing, old_line, new_line):
    """-> (new value, action) — action "replace", "remove_duplicate",
    "already_right" (no wrong line, the right one there: nothing to write, new
    value None), or None when no line of the cell is exactly old_line. Pure."""
    lines = ("" if existing is None else str(existing)).split("\n")
    hits = [i for i, ln in enumerate(lines) if ln.strip() == old_line]
    if not hits:
        if any(ln.strip() == new_line for ln in lines):
            return None, "already_right"
        return None, None
    if any(ln.strip() == new_line for ln in lines):
        return "\n".join(ln for i, ln in enumerate(lines) if i not in hits), "remove_duplicate"
    # The first copy becomes the right line where it stood; a second copy of
    # the very same wrong line (never seen, but possible) goes.
    out = [new_line if i == hits[0] else ln for i, ln in enumerate(lines) if i == hits[0] or i not in hits]
    return "\n".join(out), "replace"


def _replace_line(matter, spec, old_line, new_line, tabs=None, dry=True):
    """-> (result, http status). See the block above."""
    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
    week = _week_tabs(graph_client.get_excel_worksheets(drive_id, item_id))
    missing_tabs = []
    if tabs:
        wanted = {str(t).strip().lower() for t in tabs if str(t).strip()}
        have = {s.strip().lower() for s in week}
        missing_tabs = sorted(t for t in wanted if t not in have)
        week = [s for s in week if s.strip().lower() in wanted]
    results, errors, rows, failed = [], [], 0, []
    for sheet in week:
        # Per tab, as _push_sheet_note: a Graph error on one tab is listed and
        # the others still go — and what was already changed is still answered,
        # so Apollo records it.
        try:
            used = graph_client.get_excel_used_range_with_formulas(drive_id, item_id, sheet)
            values, formulas = used["values"], used["formulas"]
            col = _find_col_by_header(values, spec["headers"])
            if col is None:
                errors.append(f"{sheet}: no column headed {' / '.join(spec['headers'])}")
                continue
            start = _range_start_row(used["address"])
            for ri, row in enumerate(values):
                a = str((row or [""])[0] or "").strip()
                if not a.startswith(matter) or a[len(matter):len(matter) + 1].isdigit():
                    continue
                rows += 1
                cell = f"{_col_letter(col)}{start + ri}"
                ref = f"{sheet}!{cell}"
                if _is_formula_cell(formulas, ri, col):
                    results.append({"cell": ref, "action": "formula_cell", "error": FORMULA_REFUSED})
                    continue
                existing = row[col] if col < len(row) else ""
                new_value, action = _replace_line_in(existing, old_line, new_line)
                if not action:
                    results.append({"cell": ref, "action": "not_found"})
                    continue
                if action == "already_right":
                    results.append({"cell": ref, "action": action})
                    continue
                if not dry:
                    graph_client.update_excel_range(drive_id, item_id, sheet, cell, [[new_value]])
                    action = {"replace": "replaced", "remove_duplicate": "removed_duplicate"}[action]
                    logger.info("replace-line: %s (matter %s) %s: %s -> %s", ref, matter, action, old_line, new_line)
                results.append({"cell": ref, "action": action, "before": str(existing or ""), "after": new_value})
        except Exception as sheet_err:
            logger.error(f"replace-line: {sheet} (matter {matter}) failed: {sheet_err}")
            failed.append(sheet)
            errors.append(f"{sheet}: {sheet_err}")
    out = {"success": bool(rows), "dry": dry, "matter": matter, "from": old_line, "to": new_line,
           "results": results, "errors": errors, "missingTabs": missing_tabs, "failedTabs": failed,
           "changed": sum(1 for r in results if r["action"] in ("replaced", "removed_duplicate"))}
    if not rows and failed:
        # Nothing found, but a tab could not be read: that is the workbook
        # failing, not "not on those tabs" — Apollo stops and tries later.
        out.update(error=f"could not read {', '.join(failed)}", code="tab_failed")
        return out, 502
    if not rows:
        out.update(error="matter not found on " + ("those weekly tabs" if tabs else "any weekly tab"), code="not_found")
        return out, 404
    return out, 200


@app.route("/api/adj-note/replace-line", methods=["POST"])
def api_adj_note_replace_line():
    """POST {matterNumber, kind, from, to[, tabs][, dry][, token]} — see
    _replace_line. Token-guarded, always (as /api/repair-formula); dry unless
    "dry": false."""
    data = request.get_json(silent=True) or {}
    accepted = [t for t in (os.getenv("FIREBASE_WORKSPACE_TOKEN", ""), APOLLO_INGEST_TOKEN,
                            os.getenv("APOLLO_NOTE_TOKEN", "")) if t]
    if not accepted:
        return jsonify({"success": False, "error": "no token configured on this instance - replace disabled"}), 503
    supplied = str(data.get("token") or request.args.get("token") or "")
    if not supplied or not any(hmac.compare_digest(supplied, t) for t in accepted):
        return jsonify({"success": False, "error": "unauthorized"}), 401
    matter = str(data.get("matterNumber") or "").strip()
    kind = str(data.get("kind") or "").strip().lower()
    old_line = str(data.get("from") or "").strip()
    new_line = str(data.get("to") or "").strip()
    tabs = data.get("tabs") if isinstance(data.get("tabs"), list) else None
    spec = APOLLO_KINDS.get(kind)
    if not matter.isdigit() or not (3 <= len(matter) <= 7):
        return jsonify({"success": False, "error": "a numeric matterNumber is required"}), 400
    if not spec:
        return jsonify({"success": False, "error": f"unknown kind {kind}"}), 400
    if not old_line or not new_line or old_line == new_line or "\n" in old_line or "\n" in new_line:
        return jsonify({"success": False, "error": "from and to are required: one line each, and different"}), 400
    if not (old_line.endswith("(From apollo)") and new_line.endswith("(From apollo)")):
        return jsonify({"success": False, "error": "only Apollo's own lines (ending \"(From apollo)\") can be replaced"}), 400
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    # Writes only on an explicit false — a missing or odd value stays a dry run.
    dry = not (data.get("dry") is False or str(data.get("dry")).strip().lower() in ("0", "false", "no"))
    try:
        result, status = _replace_line(matter, spec, old_line, new_line, tabs=tabs, dry=dry)
        return jsonify(result), status
    except Exception as e:
        logger.error(f"replace-line failed: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/adj-note/peek", methods=["GET"])
def api_adj_note_peek():
    """GET ?matter=74254[&column=I] — read back column A and the target column for
    that matter on every weekly tab, with the cell's fill colour. Diagnostic only:
    lets us confirm a note actually landed (and is still there), and lets us look at
    a column BEFORE wiring Apollo to write to it. Read-only, so any column is fair
    game here — the write allow-list is what protects the sheet."""
    import re
    matter_num = str(request.args.get("matter", "")).strip()
    col_letter = str(request.args.get("column", ADJ_COL_LETTER)).strip().upper()
    if not matter_num:
        return jsonify({"success": False, "error": "matter is required"}), 400
    if not re.fullmatch(r"[A-Z]", col_letter):
        return jsonify({"success": False, "error": "column must be a single letter A-Z"}), 400
    col_idx = _col_index(col_letter)

    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500

    try:
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        rows = []
        for sheet in _week_tabs(sheets):
            try:
                values, address = graph_client.get_excel_used_range(drive_id, item_id, sheet)
                if not values:
                    continue
                range_start_row = 1
                if address and "!" in address:
                    m = re.match(r"[A-Z]+(\d+)", address.split("!")[1])
                    if m:
                        range_start_row = int(m.group(1))
                for ri in range(len(values)):
                    cell_val = str(values[ri][0] or "").strip()
                    if not cell_val or not cell_val.startswith(matter_num):
                        continue
                    if cell_val[len(matter_num):len(matter_num) + 1].isdigit():
                        continue
                    cell_addr = f"{col_letter}{range_start_row + ri}"
                    fill = font = None
                    try:
                        fill = graph_client.get_excel_cell_fill(drive_id, item_id, sheet, cell_addr)
                        font = graph_client.get_excel_cell_font_color(drive_id, item_id, sheet, cell_addr)
                    except Exception:
                        pass
                    rows.append({
                        "cell": f"{sheet}!{cell_addr}",
                        "colA": cell_val,
                        "value": str(values[ri][col_idx] or "") if col_idx < len(values[ri]) else "",
                        "fill": fill,
                        "font": font,
                    })
            except Exception as sheet_err:
                logger.warning(f"Adj peek {sheet}: {sheet_err}")
        return jsonify({"success": True, "matter": matter_num, "column": col_letter, "rows": rows})
    except Exception as e:
        logger.error(f"Adj peek failed: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/week-matters", methods=["GET"])
def api_week_matters():
    """GET — the matter numbers in column A of each weekly tab.

    Read-only. Apollo's sheet-note replay tool asks this which matters a late
    note could land on today (2026-10-01), instead of guessing from settlement
    dates — matters sit on tabs outside their settlement week, and some matters
    in a week are not on the sheet at all. Reads only A1:A600 of each weekly
    tab (not the used range), so it is light on this single worker. Returns
    numbers only — nothing else from the row.

    Each tab also carries `end`, the week's last day (YYYY-MM-DD, null when
    the name cannot be read as dates), so Apollo can take this week's and
    next week's tab by default instead of every tab in the file."""
    import re
    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return jsonify({"success": False, "error": missing}), 500
    try:
        drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
        sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        tabs, seen = [], []
        ref = _now_sydney()
        for sheet in _week_tabs(sheets):
            col = graph_client.get_excel_range(drive_id, item_id, sheet, "A1:A600")
            nums = []
            for row in col or []:
                m = re.match(r"(\d{3,})(?!\d)", str((row or [""])[0] or "").strip())
                if m and m.group(1) not in nums:
                    nums.append(m.group(1))
            tabs.append({"sheet": sheet, "end": _week_tab_end_iso(sheet, ref), "matters": nums})
            seen.extend(n for n in nums if n not in seen)
        return jsonify({"success": True, "tabs": tabs, "matters": seen})
    except Exception as e:
        logger.error("week-matters failed: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


# ---------------------------------------------------------------------------
#  Formula repair — put the team's TTB Check formula back on a matter's row.
#
#  Apollo's TTB note turned the TTB Check formula into frozen text on five
#  rows (75680, 74745, 70149, 75874 on 28 Sep-2 Oct; 75785 on 5-9 Oct) before
#  the formula guard existed. dragdown skips hand-typed cells, so nothing would
#  put them back. This copies the formula from a HEALTHY row of the same tab in
#  R1C1 form — "=IF(ISNUMBER(MATCH(LEFT(TRIM(RC[-8]),5),TTB!C[-2],0)),...)" —
#  so the reference to the row's own column A lands on THIS row, not the donor's.
#
#  Narrow on purpose: one column (found by its "TTB Check" header), one matter,
#  one tab per call; dry run unless {"dry": false}; refuses (409, dry or real)
#  unless EVERY healthy row holds the same R1C1 formula — a majority is not
#  enough, the answer lists each variant and its cells — and refuses when the
#  matter is on the tab more than once. A cell that already holds a formula is
#  left alone. The real run reads the cell back.
# ---------------------------------------------------------------------------
REPAIR_FORMULA_HEADERS = ["ttb check"]


def _r1c1_to_a1(formula, row, col):
    """Best-effort A1 reading of an R1C1 formula as it would sit in (row, col),
    both 1-based. ONLY for the dry run's preview: the write itself is the R1C1
    text, and the real run reports Excel's own A1 formula read back from the cell.
    String literals and quoted sheet names are left untouched."""
    import re
    if not isinstance(formula, str):
        return formula
    token = re.compile(
        r"(?<![A-Za-z0-9_.])"
        r"(R(?:\[-?\d+\]|\d+)?)?"
        r"(C(?:\[-?\d+\]|\d+)?)?"
        r"(?![A-Za-z0-9_(\[])"
    )

    def part(spec, here):
        """'R' / 'R[-2]' / 'R5' -> (number, is_absolute), relative to `here`."""
        body = spec[1:]
        if not body:
            return here, False
        if body.startswith("["):
            return here + int(body[1:-1]), False
        return int(body), True

    def a1_col(n):
        return _col_letter(n - 1)

    def convert(seg):
        def rep(m):
            r, c = m.group(1), m.group(2)
            if not r and not c:
                return m.group(0)
            s, e = m.start(), m.end()
            in_range = (s > 0 and seg[s - 1] == ":") or (e < len(seg) and seg[e] == ":")
            if r and c:
                rn, rabs = part(r, row)
                cn, cabs = part(c, col)
                return f"{'$' if cabs else ''}{a1_col(cn)}{'$' if rabs else ''}{rn}"
            if c:   # a whole column
                cn, cabs = part(c, col)
                one = f"{'$' if cabs else ''}{a1_col(cn)}"
                return one if in_range else f"{one}:{one}"
            rn, rabs = part(r, row)   # a whole row
            one = f"{'$' if rabs else ''}{rn}"
            return one if in_range else f"{one}:{one}"
        return token.sub(rep, seg)

    # Leave "string literals" and 'quoted sheet names' exactly as they are.
    out, i = [], 0
    for m in re.finditer(r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'', formula):
        out.append(convert(formula[i:m.start()]))
        out.append(m.group(0))
        i = m.end()
    out.append(convert(formula[i:]))
    return "".join(out)


def _week_key(name):
    """(start day, start month, end day, end month) from a week tab's name, so
    '28 Sep-2 Oct' finds '28 September - 2 October' and '5-9 Oct' finds
    '5 October - 9 October'. None when the name is not a date range."""
    import re
    m = re.search(r"(\d{1,2})\s*([A-Za-z]+)?\s*-\s*(\d{1,2})\s*([A-Za-z]+)", str(name or ""))
    if not m:
        return None
    end_m = m.group(4)[:3].lower()
    start_m = (m.group(2) or m.group(4))[:3].lower()
    if start_m not in _MONTH_MAP or end_m not in _MONTH_MAP:
        return None
    return int(m.group(1)), start_m, int(m.group(3)), end_m


# ---------------------------------------------------------------------------
#  Which tabs Apollo may write (field-map FIX 5, Jai, 2026-10-01).
#
#  Every write — notes, Possession, Responsible — and the diagnostics used to
#  walk every tab EXCEPT a hand-kept skip list (physicals, master data, mwsd,
#  sheet1, sheet2, import, 'ttb (2)', invoices, anything 'pexa check'). Each
#  monthly file brings helper tabs the list has never heard of — the October
#  file has a plain 'TTB' — and a skip list is always one tab behind: a note
#  could land on any of them whose column A happened to match. So the rule is
#  turned round: ONLY a tab whose whole name is a week's date range is a
#  weekly tab — '28 September - 2 October', '5 October - 9 October', '5-9 Oct',
#  '28 Sep-2 Oct' (an optional trailing year is allowed). Never 'PEXA CHECK …'
#  (its name carries the same dates), never a copy like '5 Oct - 9 Oct (2)',
#  never 'Physicals 5-9 Oct'.
# ---------------------------------------------------------------------------
import re as _re_week
_WEEK_TAB_RE = _re_week.compile(
    r"(\d{1,2})\s*([A-Za-z]+)?\.?\s*-\s*(\d{1,2})\s*([A-Za-z]+)\.?(?:\s+\d{4})?")


def _is_week_tab(name):
    """True when the tab's whole name is a week's date range."""
    s = str(name or "").strip()
    if not s or "pexa check" in s.lower():
        return False
    m = _WEEK_TAB_RE.fullmatch(s)
    if not m:
        return False
    end_m = m.group(4).lower()
    start_m = (m.group(2) or m.group(4)).lower()
    return start_m in _MONTH_MAP and end_m in _MONTH_MAP


def _week_tabs(sheets):
    """The weekly tabs of a workbook, in the workbook's order."""
    return [s for s in (sheets or []) if _is_week_tab(s)]


def _week_tab_end_iso(name, ref_date=None):
    """A weekly tab's last day as 'YYYY-MM-DD' — '28 September - 2 October'
    and '5-9 Oct' alike — with the year inferred as _parse_tab_end_date does.
    None when the name is not a weekly tab."""
    s = str(name or "").strip()
    if not _is_week_tab(s):
        return None
    m = _WEEK_TAB_RE.fullmatch(s)
    day, month = m.group(3), m.group(4)
    end = _parse_tab_end_date(f"{day} {month} - {day} {month}", ref_date=ref_date)
    return end.strftime("%Y-%m-%d") if end else None


def _find_weekly_tab(sheets, tab):
    """The exact tab (ignoring case and outer spaces), else the ONE tab whose
    date range matches. None when nothing, or more than one, matches."""
    want = str(tab or "").strip().lower()
    exact = [s for s in sheets if s.strip().lower() == want]
    if exact:
        return exact[0]
    key = _week_key(tab)
    if not key:
        return None
    # Deliberately wider than _is_week_tab: a near-copy ('5 Oct - 9 Oct (2)')
    # still counts here, so the repair refuses as ambiguous rather than guess.
    hits = [s for s in sheets if "pexa check" not in s.lower() and _week_key(s) == key]
    return hits[0] if len(hits) == 1 else None


def _repair_formula(tab, matter, dry=True):
    """See the block comment above. Returns (result_dict, http_status)."""
    import re
    from collections import Counter

    sharepoint_url = os.getenv("SHAREPOINT_EXCEL_URL", "")
    missing = _workbook_not_configured()
    if missing:
        return {"success": False, "error": missing}, 500

    drive_id, item_id = graph_client.resolve_sharing_url(sharepoint_url)
    sheets = graph_client.get_excel_worksheets(drive_id, item_id)
    sheet = _find_weekly_tab(sheets, tab)
    if not sheet:
        return {"success": False, "error": f"no tab named '{tab}' (or more than one matching it)",
                "tabs": sheets[:60]}, 404
    if not _is_week_tab(sheet):
        return {"success": False, "error": f"'{sheet}' is not a weekly tab"}, 400

    used = graph_client.get_excel_used_range_with_formulas(drive_id, item_id, sheet, r1c1=True)
    values, formulas, r1c1, address = used["values"], used["formulas"], used["formulasR1C1"], used["address"]
    if not values:
        return {"success": False, "error": f"'{sheet}' is empty"}, 404
    # Row/column arithmetic below assumes the used range starts in column A,
    # as on every weekly tab (column A is the matter). Refuse otherwise.
    first_cell = (address.split("!")[-1] if address else "A1").lstrip("$")
    if not first_cell.upper().startswith("A") or (len(first_cell) > 1 and first_cell[1].isalpha()):
        return {"success": False, "error": f"used range {address} does not start at column A"}, 409
    start_row = _range_start_row(address)

    wanted = {h.lower() for h in REPAIR_FORMULA_HEADERS}
    hr = hc = None
    for ri in range(min(20, len(values))):
        for ci in range(len(values[ri])):
            if str(values[ri][ci] or "").strip().lower() in wanted:
                hr, hc = ri, ci
                break
        if hr is not None:
            break
    if hr is None:
        return {"success": False, "error": f"'{sheet}' has no column headed {' / '.join(REPAIR_FORMULA_HEADERS)}"}, 404
    letter = _col_letter(hc)

    def is_matter(ri, num):
        a = str(values[ri][0] or "").strip() if values[ri] else ""
        return a.startswith(num) and not a[len(num):len(num) + 1].isdigit()

    targets = [ri for ri in range(hr + 1, len(values)) if is_matter(ri, matter)]
    if not targets:
        return {"success": False, "error": f"matter {matter} is not on '{sheet}'"}, 404
    if len(targets) > 1:
        return {"success": False, "error": f"matter {matter} is on '{sheet}' {len(targets)} times - repair by hand",
                "rows": [start_row + ri for ri in targets]}, 409
    ri = targets[0]
    cell = f"{letter}{start_row + ri}"
    cell_value = values[ri][hc] if hc < len(values[ri]) else ""
    out = {
        "success": True, "dry": dry, "tab": sheet, "matter": matter,
        "colA": str(values[ri][0] or "").strip(), "header": str(values[hr][hc] or "").strip(),
        "cell": cell, "currentValue": cell_value,
    }
    if _is_formula_cell(formulas, ri, hc):
        out.update(alreadyFormula=True, currentFormula=formulas[ri][hc],
                   note="the cell already holds a formula - nothing to do")
        return out, 200

    # Healthy rows: matter rows on this tab whose cell in the column IS a formula.
    donors = []
    for rj in range(hr + 1, len(values)):
        if rj == ri or not re.match(r"\d{3,}", str(values[rj][0] or "").strip() if values[rj] else ""):
            continue
        if not _is_formula_cell(formulas, rj, hc):
            continue
        try:
            f = r1c1[rj][hc]
        except (IndexError, TypeError):
            continue
        if isinstance(f, str) and f.startswith("="):
            donors.append((rj, f))
    if not donors:
        return {"success": False, "error": f"no healthy {letter} formula on '{sheet}' to copy from"}, 409
    counts = Counter(f for _, f in donors)
    # Unanimous or nothing: ONE healthy row with a different formula (say one
    # pointing at 'TTB (2)') means nobody can tell from here which one is
    # right, so a majority is NOT enough — refuse, dry or real, and show every
    # variant with the cells that hold it so a person can decide.
    if len(counts) > 1:
        return {"success": False, "dry": dry, "tab": sheet, "matter": matter, "cell": cell,
                "error": "the healthy rows do not agree on one formula - repair by hand",
                "healthyRows": len(donors),
                "variants": [{"r1c1": f, "rows": n,
                              "cells": [f"{letter}{start_row + rj}" for rj, g in donors if g == f][:10]}
                             for f, n in counts.most_common()]}, 409
    best, same = counts.most_common(1)[0]
    donor_ri = min((rj for rj, f in donors if f == best), key=lambda rj: abs(rj - ri))
    donor_cell = f"{letter}{start_row + donor_ri}"

    out.update(
        writeR1C1=best,
        expectedA1=_r1c1_to_a1(best, start_row + ri, hc + 1),
        donorCell=donor_cell,
        donorFormula=formulas[donor_ri][hc],
        healthyRows=len(donors), rowsWithThisFormula=same,
        willDiscard=cell_value,
    )

    # The note painted the cell in Apollo's TTB blue-grey. Take exactly THAT
    # paint off (back to no fill); any other fill is someone's and stays. Not
    # copied from the donor: on the live tabs (1 Oct) healthy rows differ —
    # some have no fill, some still carry an old Apollo blue-grey. Decoration
    # only: a failure here never blocks the formula.
    ttb_fill = APOLLO_KINDS["ttb"]["fill"].upper()
    look = {}
    try:
        look = {"fillNow": graph_client.get_excel_cell_fill(drive_id, item_id, sheet, cell)}
    except Exception as e:
        look = {"error": str(e)}
    clear_fill = str(look.get("fillNow") or "").upper() == ttb_fill
    look["clearApolloFill"] = clear_fill
    out["look"] = look

    if dry:
        return out, 200

    graph_client.set_excel_cell_formula_r1c1(drive_id, item_id, sheet, cell, best)
    logger.info(f"repair-formula: {sheet}!{cell} (matter {matter}) <- {best} (from {donor_cell})")
    if clear_fill:
        try:
            graph_client.clear_excel_cell_fill(drive_id, item_id, sheet, cell)
        except Exception as e:
            out["lookError"] = str(e)

    after = graph_client.get_excel_cell(drive_id, item_id, sheet, cell)
    out["after"] = after
    out["verified"] = after.get("formulaR1C1") == best
    out["success"] = out["verified"]
    if not out["verified"]:
        out["error"] = "read-back does not match the formula written - check the cell"
    return out, (200 if out["verified"] else 500)


@app.route("/api/repair-formula", methods=["POST"])
def api_repair_formula():
    """POST {tab, matter[, dry][, token]} — restore the TTB Check formula on one
    matter's row of one weekly tab, copied (R1C1) from a healthy row of that tab.

    DRY RUN BY DEFAULT: it writes only when the body says "dry": false, and the
    dry answer shows the cell, what it holds now (which is discarded), the R1C1
    formula it would write, its expected A1 reading and the donor row.

    Token-guarded, always: the token must match the secret this instance uses
    for Apollo's lookups (FIREBASE_WORKSPACE_TOKEN, else APOLLO_INGEST_TOKEN -
    Apollo's WORKSPACE_CREATE_SECRET) or APOLLO_NOTE_TOKEN; with none set on
    this instance the endpoint refuses."""
    data = request.get_json(silent=True) or {}
    accepted = [t for t in (os.getenv("FIREBASE_WORKSPACE_TOKEN", ""), APOLLO_INGEST_TOKEN,
                            os.getenv("APOLLO_NOTE_TOKEN", "")) if t]
    if not accepted:
        return jsonify({"success": False, "error": "no token configured on this instance - repair disabled"}), 503
    supplied = str(data.get("token") or request.args.get("token") or "")
    if not supplied or not any(hmac.compare_digest(supplied, t) for t in accepted):
        return jsonify({"success": False, "error": "unauthorized"}), 401

    tab = str(data.get("tab") or "").strip()
    matter = str(data.get("matter") or "").strip()
    if not tab or not matter.isdigit() or not (3 <= len(matter) <= 7):
        return jsonify({"success": False, "error": "tab and a numeric matter are required"}), 400
    # Writes only on an explicit false — a missing or odd value stays a dry run.
    dry = not (data.get("dry") is False or str(data.get("dry")).strip().lower() in ("0", "false", "no"))
    try:
        result, status = _repair_formula(tab, matter, dry=dry)
        return jsonify(result), status
    except Exception as e:
        logger.error(f"repair-formula failed: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/push-to-excel", methods=["POST"])
def api_push_to_excel():
    """Retired (2026-10-01) - see PUSH_RETIRED_REASON. 410 Gone."""
    return jsonify({"success": False, "retired": True, "error": PUSH_RETIRED_REASON}), 410


@app.route("/api/recover-missing-pushes", methods=["POST"])
def api_recover_missing_pushes():
    """Retired (2026-10-01) - it re-ran the same push. 410 Gone."""
    return jsonify({"success": False, "retired": True, "error": PUSH_RETIRED_REASON}), 410


def _col_letter(col_index):
    """Convert 0-based column index to Excel column letter (0=A, 1=B, ..., 25=Z, 26=AA)."""
    result = ""
    idx = col_index
    while True:
        result = chr(65 + idx % 26) + result
        idx = idx // 26 - 1
        if idx < 0:
            break
    return result


# --- Auto-push: hourly job that pushes 'new' notifications to the spreadsheet,
# gated by the end-date of the latest weekly tab (e.g. '6 July - 10 July' → 10 July).

_MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def _parse_tab_end_date(tab_name, ref_date=None):
    """Parse the END date from a weekly tab name like '22 June - 26 June' or
    '29 June - 3 July'. Returns a datetime at 23:59:59 Sydney time (inclusive
    end-of-day). Year is inferred from ref_date — if the parsed date is more
    than 6 months in the past, it's bumped a year forward to handle year-end
    rollover. Returns None if the name doesn't match the expected pattern."""
    import re as _re
    if not tab_name:
        return None
    m = _re.search(r"(\d{1,2})\s+(\w+)\s*-\s*(\d{1,2})\s+(\w+)", tab_name.strip())
    if not m:
        return None
    end_day_str, end_month_str = m.group(3), m.group(4)
    month = _MONTH_MAP.get(end_month_str.lower())
    if not month:
        return None
    try:
        day = int(end_day_str)
    except ValueError:
        return None
    ref = ref_date or _now_sydney()
    year = ref.year
    try:
        candidate = datetime(year, month, day, 23, 59, 59, tzinfo=SYDNEY_TZ)
    except ValueError:
        return None
    if (ref - candidate).days > 180:
        try:
            candidate = datetime(year + 1, month, day, 23, 59, 59, tzinfo=SYDNEY_TZ)
        except ValueError:
            return None
    elif (candidate - ref).days > 180:
        try:
            candidate = datetime(year - 1, month, day, 23, 59, 59, tzinfo=SYDNEY_TZ)
        except ValueError:
            return None
    return candidate


def _compute_push_max_date(sheets):
    """Given a list of worksheet names, return the latest weekly-tab end date,
    or None if no parseable weekly tab is found. Weekly tabs only
    (_is_week_tab)."""
    max_date = None
    max_tab = None
    ref = _now_sydney()
    for sheet in _week_tabs(sheets):
        end = _parse_tab_end_date(sheet, ref_date=ref)
        if end is None:
            continue
        if max_date is None or end > max_date:
            max_date = end
            max_tab = sheet
    if max_date:
        logger.info(f"Auto-push cap: {max_date.strftime('%d/%m/%Y')} (from tab '{max_tab}')")
    return max_date


def _parse_settlement_date(s):
    """Parse a settlement date string like '14/04/2026 02:30 PM AEST' or
    '14/04/2026'. Returns a datetime in Sydney TZ, or None."""
    import re as _re
    if not s:
        return None
    m = _re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(s).strip())
    if not m:
        return None
    try:
        return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)), tzinfo=SYDNEY_TZ)
    except ValueError:
        return None


def auto_push_notifications():
    """Hourly: push 'new' notifications to the spreadsheet, gated by the cap
    derived from the latest weekly tab name. Notifications without a parseable
    settlement date are pushed regardless (no future-date risk). Successfully
    pushed notifications get auto-marked 'actioned' by the existing push logic;
    those whose matter isn't found in any tab stay 'new' and retry next hour."""
    if not os.getenv("SHAREPOINT_EXCEL_URL"):
        logger.warning("Auto-push: SHAREPOINT_EXCEL_URL not configured, skipping")
        return

    try:
        eligible = get_auto_push_eligible()
        if not eligible:
            logger.info("Auto-push: no 'new' notifications to push")
            return

        logger.info(f"Auto-push: {len(eligible)} 'new' notification(s) — computing cap from spreadsheet tabs")

        try:
            drive_id, item_id = graph_client.resolve_sharing_url(os.getenv("SHAREPOINT_EXCEL_URL"))
            sheets = graph_client.get_excel_worksheets(drive_id, item_id)
        except Exception as e:
            logger.error(f"Auto-push: could not resolve sheets ({e}); skipping run")
            return

        max_date = _compute_push_max_date(sheets)
        if max_date is None:
            logger.warning("Auto-push: no parseable weekly tab end date, skipping run")
            return

        push_ids = []
        skipped = 0
        for n in eligible:
            sd = _parse_settlement_date(n.get("settlement_date"))
            if sd is None or sd <= max_date:
                push_ids.append(n["id"])
            else:
                skipped += 1

        logger.info(
            f"Auto-push: cap={max_date.strftime('%d/%m/%Y')}; "
            f"pushing {len(push_ids)} of {len(eligible)} eligible "
            f"({skipped} skipped — settlement beyond cap)"
        )

        if not push_ids:
            return

        result = _do_push_to_excel(push_ids, auto_push=True)
        logger.info(f"Auto-push complete: {result.get('message', 'done')}")

    except Exception as e:
        logger.error(f"Auto-push job failed: {e}", exc_info=True)


@app.route("/api/auto-push", methods=["POST"])
def api_auto_push():
    """Retired (2026-10-01) - it ran the same PEXA Notes push. 410 Gone."""
    return jsonify({"success": False, "retired": True, "error": PUSH_RETIRED_REASON}), 410


# --- Startup ---

# Always init the database and scheduler (works for both gunicorn and flask dev)
init_db()

sync_interval = int(os.getenv("SYNC_INTERVAL_MINUTES", "5"))

# TRACKER_ROLE controls which jobs this instance runs, so the same codebase can be
# deployed as two separate Render services without conflicting:
#   "all"           — everything (default; original single-service behaviour)
#   "notifications" — PEXA notification reading + overdue task reminders only
#   "workspaces"    — PE Portal workspace creation only
TRACKER_ROLE = os.getenv("TRACKER_ROLE", "all").strip().lower()
RUN_NOTIFICATIONS = TRACKER_ROLE in ("all", "notifications")
RUN_WORKSPACES    = TRACKER_ROLE in ("all", "workspaces")
print(f"TRACKER_ROLE={TRACKER_ROLE} | notifications={RUN_NOTIFICATIONS} | workspaces={RUN_WORKSPACES}")

@app.route("/api/apollo-health", methods=["GET"])
def api_apollo_health():
    """A fresh check of the 5 key functions (no email) plus the alarm's state — every
    function failing now, from the rotation (Jai, 26 Oct 2026 — audit) — for a look by hand."""
    run = apollo_health.run_checks(apollo_health.KEY_CHECKS)
    return jsonify({"now": run, "alarm": apollo_health.summary()})


scheduler = BackgroundScheduler()
if RUN_NOTIFICATIONS:
    scheduler.add_job(sync_emails, "interval", minutes=sync_interval, id="email_sync")
    scheduler.add_job(check_overdue_tasks, "interval", hours=1, id="overdue_check")
    # Every 30 minutes (Jai, 2026-12-15: was hourly). Unlike auto_push_notifications below, this reads one sheet at a
    # time and never caches the workbook, so it doesn't carry that job's OOM
    # risk (Jai, 2026-08-29).
    scheduler.add_job(_sync_possession, "interval", minutes=30, id="possession_sync")
    # Responsible (Zane / Thomas / Sheriff-only) — every 30 minutes too, so a
    # matter that moves onto a new weekly tab is filled without anyone asking
    # (Jai, 2026-09-15; 30 min since 2026-12-15). Starts 15 minutes after
    # Possession so the two workbook reads never share the one worker.
    scheduler.add_job(_sync_responsible, "interval", minutes=30, id="responsible_sync",
                      next_run_time=datetime.now(timezone.utc) + timedelta(minutes=15))
    # auto_push_notifications is NOT scheduled any more (Jai, 2026-08-23).
    #
    # It pushed PEXA notifications into the shared spreadsheet's PEXA Notes
    # column hourly. Nobody was reading that column, and the notifications now
    # live on the matter in Apollo, so the job was doing expensive work for no
    # reader — Jai is deleting the column.
    #
    # It is also what has been taking this service down every hour. To find the
    # matter's row it loaded every weekly tab of the workbook into a cache that
    # was never freed, so one run held the whole workbook in memory. That was a
    # reasonable trade in June 2026 when the sheet had ten tabs (see "Cache
    # sheet contents for ~10x speedup"); the workbook has gained a tab a week
    # since, and the instance has 512MB.
    #
    # Retired outright on 2026-10-01: _do_push_to_excel is now a stub and
    # /api/auto-push answers 410 - without the PEXA Notes header the old push
    # inserted a new column G on every weekly tab. Re-enabling this line does
    # nothing; a new push would have to be written against a header that exists.
    # scheduler.add_job(auto_push_notifications, "interval", hours=1, id="auto_push")
if RUN_NOTIFICATIONS:
    # Apollo health check (Jai, 23 Oct 2026): every 5 minutes, from outside Google, so an
    # outage like 23 Oct (every function 500 from 8:15am) emails Jai within ~10 minutes.
    # Since 26 Oct (audit): 30 of the 157 a run, so one function refused 3 checks in a
    # row (each ~25 minutes apart) is its own email too.
    scheduler.add_job(lambda: apollo_health.tick(graph_client, datetime.now(timezone.utc).isoformat()),
                      "interval", minutes=5, id="apollo_health")
if RUN_WORKSPACES:
    scheduler.add_job(sync_workspaces, "interval", minutes=5, id="workspace_sync")
scheduler.start()

# Initial sync (on startup) — only for the jobs this instance is responsible for
if RUN_NOTIFICATIONS:
    logger.info("Running initial email sync...")
    sync_emails()
    logger.info("Running initial possession sync...")
    _sync_possession()
if RUN_WORKSPACES:
    logger.info("Running initial workspace sync...")
    sync_workspaces()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    logger.info(f"Starting PEXA Tracker on port {port}")
    app.run(host="0.0.0.0", port=port, debug=False)
