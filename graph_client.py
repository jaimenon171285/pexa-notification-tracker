import msal
import requests
import os
import logging

logger = logging.getLogger(__name__)

GRAPH_API_BASE = "https://graph.microsoft.com/v1.0"


class ColourNotSet(RuntimeError):
    """A note's words are in its cell but its colour could not be set."""


class GraphClient:
    def __init__(self):
        self.tenant_id = os.getenv("AZURE_TENANT_ID")
        self.client_id = os.getenv("AZURE_CLIENT_ID")
        self.client_secret = os.getenv("AZURE_CLIENT_SECRET")
        self.mailbox = os.getenv("PEXA_MAILBOX", "rahul@legalworld.com.au")
        self.folder_name = os.getenv("PEXA_FOLDER_NAME", "PEXA Notifications")
        self.archive_folder_name = "Processed"
        self._token = None
        self._folder_id = None
        self._archive_folder_id = None

    def _get_token(self):
        """Acquire an access token using client credentials flow."""
        authority = f"https://login.microsoftonline.com/{self.tenant_id}"
        app = msal.ConfidentialClientApplication(
            self.client_id,
            authority=authority,
            client_credential=self.client_secret,
        )
        result = app.acquire_token_for_client(
            scopes=["https://graph.microsoft.com/.default"]
        )
        if "access_token" in result:
            self._token = result["access_token"]
            return self._token
        else:
            error = result.get("error_description", result.get("error", "Unknown error"))
            logger.error(f"Failed to acquire token: {error}")
            raise Exception(f"Failed to acquire Graph API token: {error}")

    def _headers(self):
        if not self._token:
            self._get_token()
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

    def _request(self, method, url, **kwargs):
        """Make an authenticated Graph API request with token refresh on 401."""
        response = requests.request(method, url, headers=self._headers(), **kwargs)
        if response.status_code == 401:
            self._get_token()
            response = requests.request(method, url, headers=self._headers(), **kwargs)
        response.raise_for_status()
        return response.json()

    def _find_folder_id(self):
        """Find the mail folder ID by name."""
        if self._folder_id:
            return self._folder_id

        url = f"{GRAPH_API_BASE}/users/{self.mailbox}/mailFolders"
        data = self._request("GET", url, params={"$top": 100})

        for folder in data.get("value", []):
            if folder["displayName"].lower() == self.folder_name.lower():
                self._folder_id = folder["id"]
                return self._folder_id

        # Check child folders (one level deep)
        for folder in data.get("value", []):
            child_url = f"{GRAPH_API_BASE}/users/{self.mailbox}/mailFolders/{folder['id']}/childFolders"
            try:
                child_data = self._request("GET", child_url, params={"$top": 100})
                for child in child_data.get("value", []):
                    if child["displayName"].lower() == self.folder_name.lower():
                        self._folder_id = child["id"]
                        return self._folder_id
            except Exception:
                continue

        raise Exception(
            f"Folder '{self.folder_name}' not found in mailbox {self.mailbox}. "
            f"Available folders: {[f['displayName'] for f in data.get('value', [])]}"
        )

    def fetch_emails(self, since=None, max_results=50):
        """
        Fetch emails from the PEXA notifications folder.
        Returns a list of email objects with id, subject, body, receivedDateTime, sender.
        """
        folder_id = self._find_folder_id()
        url = f"{GRAPH_API_BASE}/users/{self.mailbox}/mailFolders/{folder_id}/messages"

        params = {
            "$top": max_results,
            "$orderby": "receivedDateTime desc",
            "$select": "id,subject,body,bodyPreview,receivedDateTime,from,isRead",
        }

        if since:
            params["$filter"] = f"receivedDateTime ge {since}"

        data = self._request("GET", url, params=params)
        emails = []

        for msg in data.get("value", []):
            sender_email = ""
            sender_name = ""
            if msg.get("from", {}).get("emailAddress"):
                sender_email = msg["from"]["emailAddress"].get("address", "")
                sender_name = msg["from"]["emailAddress"].get("name", "")

            body = msg.get("body", {})
            emails.append({
                "id": msg["id"],
                "subject": msg.get("subject", ""),
                "body_html": body.get("content", "") if body.get("contentType") == "html" else "",
                "body_text": body.get("content", "") if body.get("contentType") == "text" else "",
                "body_preview": msg.get("bodyPreview", ""),
                "received_at": msg.get("receivedDateTime", ""),
                "sender_email": sender_email,
                "sender_name": sender_name,
            })

        # Check for pagination
        next_link = data.get("@odata.nextLink")
        while next_link and len(emails) < max_results:
            data = self._request("GET", next_link)
            for msg in data.get("value", []):
                sender_email = ""
                sender_name = ""
                if msg.get("from", {}).get("emailAddress"):
                    sender_email = msg["from"]["emailAddress"].get("address", "")
                    sender_name = msg["from"]["emailAddress"].get("name", "")
                body = msg.get("body", {})
                emails.append({
                    "id": msg["id"],
                    "subject": msg.get("subject", ""),
                    "body_html": body.get("content", "") if body.get("contentType") == "html" else "",
                    "body_text": body.get("content", "") if body.get("contentType") == "text" else "",
                    "body_preview": msg.get("bodyPreview", ""),
                    "received_at": msg.get("receivedDateTime", ""),
                    "sender_email": sender_email,
                    "sender_name": sender_name,
                })
            next_link = data.get("@odata.nextLink")

        return emails

    def send_email(self, to_email, subject, body_text, from_mailbox=None, cc_emails=None, body_html=None):
        """Send an email via Graph API using the specified mailbox.
        If body_html is provided, sends as HTML. Otherwise sends as plain text.
        to_email can be a single address string or a list of addresses."""
        sender = from_mailbox or self.mailbox
        url = f"{GRAPH_API_BASE}/users/{sender}/sendMail"
        if body_html:
            body_payload = {"contentType": "HTML", "content": body_html}
        else:
            body_payload = {"contentType": "Text", "content": body_text}

        # Support single or multiple TO recipients
        if isinstance(to_email, str):
            to_list = [to_email]
        else:
            to_list = list(to_email)

        message = {
            "subject": subject,
            "body": body_payload,
            "toRecipients": [
                {"emailAddress": {"address": addr.strip()}} for addr in to_list if addr.strip()
            ],
        }

        # Add CC recipients if provided
        if cc_emails:
            if isinstance(cc_emails, str):
                cc_emails = [cc_emails]
            message["ccRecipients"] = [
                {"emailAddress": {"address": email}} for email in cc_emails
            ]

        payload = {
            "message": message,
            "saveToSentItems": True,
        }
        response = requests.post(url, headers=self._headers(), json=payload)
        if response.status_code == 401:
            self._get_token()
            response = requests.post(url, headers=self._headers(), json=payload)
        if response.status_code == 202:
            return True
        response.raise_for_status()
        return True

    def _get_or_create_archive_folder(self):
        """Find or create the 'Processed' subfolder inside the PEXA folder."""
        if self._archive_folder_id:
            return self._archive_folder_id

        parent_folder_id = self._find_folder_id()

        # Check if 'Processed' subfolder already exists
        url = f"{GRAPH_API_BASE}/users/{self.mailbox}/mailFolders/{parent_folder_id}/childFolders"
        try:
            data = self._request("GET", url, params={"$top": 100})
            for folder in data.get("value", []):
                if folder["displayName"].lower() == self.archive_folder_name.lower():
                    self._archive_folder_id = folder["id"]
                    logger.info(f"Found existing archive folder: {self.archive_folder_name}")
                    return self._archive_folder_id
        except Exception as e:
            logger.warning(f"Error checking for archive folder: {e}")

        # Create the subfolder if it doesn't exist
        try:
            create_url = f"{GRAPH_API_BASE}/users/{self.mailbox}/mailFolders/{parent_folder_id}/childFolders"
            result = self._request("POST", create_url, json={
                "displayName": self.archive_folder_name,
            })
            self._archive_folder_id = result["id"]
            logger.info(f"Created archive folder: {self.archive_folder_name}")
            return self._archive_folder_id
        except Exception as e:
            logger.error(f"Failed to create archive folder: {e}")
            raise

    def move_email_to_archive(self, message_id):
        """Move an email to the Processed/archive subfolder."""
        try:
            archive_id = self._get_or_create_archive_folder()
            url = f"{GRAPH_API_BASE}/users/{self.mailbox}/messages/{message_id}/move"
            self._request("POST", url, json={
                "destinationId": archive_id,
            })
            return True
        except Exception as e:
            logger.warning(f"Failed to move email {message_id[:20]}... to archive: {e}")
            return False

    def fetch_emails_from_archive(self, since=None, max_results=200):
        """Fetch emails from the Processed/archive subfolder.
        Used for re-importing when database is empty but emails were already archived."""
        try:
            archive_id = self._get_or_create_archive_folder()
        except Exception as e:
            logger.info(f"No archive folder found, skipping archive import: {e}")
            return []

        url = f"{GRAPH_API_BASE}/users/{self.mailbox}/mailFolders/{archive_id}/messages"
        params = {
            "$top": max_results,
            "$orderby": "receivedDateTime desc",
            "$select": "id,subject,body,bodyPreview,receivedDateTime,from,isRead",
        }
        if since:
            params["$filter"] = f"receivedDateTime ge {since}"

        try:
            data = self._request("GET", url, params=params)
        except Exception as e:
            logger.warning(f"Failed to fetch from archive: {e}")
            return []

        emails = []
        for msg in data.get("value", []):
            sender_email = ""
            sender_name = ""
            if msg.get("from", {}).get("emailAddress"):
                sender_email = msg["from"]["emailAddress"].get("address", "")
                sender_name = msg["from"]["emailAddress"].get("name", "")
            body = msg.get("body", {})
            emails.append({
                "id": msg["id"],
                "subject": msg.get("subject", ""),
                "body_html": body.get("content", "") if body.get("contentType") == "html" else "",
                "body_text": body.get("content", "") if body.get("contentType") == "text" else "",
                "body_preview": msg.get("bodyPreview", ""),
                "received_at": msg.get("receivedDateTime", ""),
                "sender_email": sender_email,
                "sender_name": sender_name,
            })

        # Handle pagination
        next_link = data.get("@odata.nextLink")
        while next_link and len(emails) < max_results:
            try:
                data = self._request("GET", next_link)
            except Exception:
                break
            for msg in data.get("value", []):
                sender_email = ""
                sender_name = ""
                if msg.get("from", {}).get("emailAddress"):
                    sender_email = msg["from"]["emailAddress"].get("address", "")
                    sender_name = msg["from"]["emailAddress"].get("name", "")
                body = msg.get("body", {})
                emails.append({
                    "id": msg["id"],
                    "subject": msg.get("subject", ""),
                    "body_html": body.get("content", "") if body.get("contentType") == "html" else "",
                    "body_text": body.get("content", "") if body.get("contentType") == "text" else "",
                    "body_preview": msg.get("bodyPreview", ""),
                    "received_at": msg.get("receivedDateTime", ""),
                    "sender_email": sender_email,
                    "sender_name": sender_name,
                })
            next_link = data.get("@odata.nextLink")

        logger.info(f"Fetched {len(emails)} emails from archive/Processed folder")
        return emails

    # --- SharePoint / Excel methods ---

    _sp_drive_id = None
    _sp_item_id = None

    def resolve_sharing_url(self, sharing_url):
        """Resolve a SharePoint sharing URL to driveId and itemId.
        Caches the result so subsequent calls don't re-resolve."""
        if self._sp_drive_id and self._sp_item_id:
            return self._sp_drive_id, self._sp_item_id

        # The workbook by its ids, when set (Jai, 2026-10-01: the settlements
        # spreadsheet moves to a new file each month). SHAREPOINT_ITEM_ID wins
        # over the sharing link; the drive comes from SHAREPOINT_DRIVE_ID, else
        # from the sharing link (the library does not change).
        #
        # SHAREPOINT_EXCEL_URL: with SHAREPOINT_ITEM_ID AND SHAREPOINT_DRIVE_ID
        # both set it is not needed (app._workbook_not_configured, 2026-10-01).
        # With only SHAREPOINT_ITEM_ID set it MUST stay non-empty — the drive
        # is then read from it — and the retired auto-push still checks it. The
        # simplest rule on Render: leave it set, change SHAREPOINT_ITEM_ID each
        # month, then "Save, rebuild, and deploy" (the ids are cached below for
        # the life of the process).
        env_item = os.getenv("SHAREPOINT_ITEM_ID", "").strip()
        if env_item:
            env_drive = os.getenv("SHAREPOINT_DRIVE_ID", "").strip()
            if not env_drive:
                env_drive, _ = self._resolve_share(sharing_url)
            self._sp_drive_id, self._sp_item_id = env_drive, env_item
            logger.info(f"SharePoint file from SHAREPOINT_ITEM_ID: driveId={env_drive[:20]}..., itemId={env_item[:20]}...")
            return self._sp_drive_id, self._sp_item_id

        self._sp_drive_id, self._sp_item_id = self._resolve_share(sharing_url)
        logger.info(f"Resolved SharePoint file: driveId={self._sp_drive_id[:20]}..., itemId={self._sp_item_id[:20]}...")
        return self._sp_drive_id, self._sp_item_id

    def _resolve_share(self, sharing_url):
        """A sharing URL → (driveId, itemId), uncached."""
        import base64
        # Encode sharing URL as base64url per MS Graph spec
        encoded = base64.b64encode(sharing_url.encode("utf-8")).decode("utf-8")
        encoded = encoded.rstrip("=").replace("/", "_").replace("+", "-")
        share_token = f"u!{encoded}"

        url = f"{GRAPH_API_BASE}/shares/{share_token}/driveItem"
        data = self._request("GET", url)
        return data["parentReference"]["driveId"], data["id"]

    def get_excel_worksheets(self, drive_id, item_id):
        """List all worksheet names in the Excel workbook."""
        url = f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets"
        data = self._request("GET", url)
        return [ws["name"] for ws in data.get("value", [])]

    def get_excel_range(self, drive_id, item_id, sheet_name, range_addr):
        """Read a range from a worksheet. Returns the values as a 2D list."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets/{safe_sheet}/range(address='{range_addr}')"
        data = self._request("GET", url)
        return data.get("values", [])

    def get_excel_used_range(self, drive_id, item_id, sheet_name):
        """Read the used range of a worksheet. Returns values as 2D list and the address."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets/{safe_sheet}/usedRange"
        data = self._request("GET", url, params={"$select": "values,address"})
        return data.get("values", []), data.get("address", "")

    def get_excel_used_range_with_formulas(self, drive_id, item_id, sheet_name, r1c1=False):
        """The used range's values AND formulas, in the SAME single call.

        Every Apollo write path reads the used range anyway (to find the header
        and the matter's row), so the formula guard rides on that read rather
        than costing a Graph call per cell — this instance has one worker.
        `formulas` holds the formula text ("=IF(...)") for a formula cell and
        the plain constant for any other cell. Pass r1c1=True to also get
        `formulasR1C1` (the repair tool copies a formula from row to row in
        that form, so its relative references stay right).

        Returns {"values", "formulas", "formulasR1C1", "address"}.
        """
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets/{safe_sheet}/usedRange"
        select = "values,formulas,address" + (",formulasR1C1" if r1c1 else "")
        data = self._request("GET", url, params={"$select": select})
        return {
            "values": data.get("values", []) or [],
            "formulas": data.get("formulas", []) or [],
            "formulasR1C1": data.get("formulasR1C1", []) or [],
            "address": data.get("address", "") or "",
        }

    def get_excel_cell(self, drive_id, item_id, sheet_name, cell_addr):
        """One cell's value, formula and R1C1 formula — the read-back after a repair."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets/"
               f"{safe_sheet}/range(address='{cell_addr}')")
        data = self._request("GET", url, params={"$select": "values,formulas,formulasR1C1,address"})
        cell = lambda k: ((data.get(k) or [[None]])[0] or [None])[0]
        return {"value": cell("values"), "formula": cell("formulas"),
                "formulaR1C1": cell("formulasR1C1"), "address": data.get("address", "")}

    def set_excel_cell_formula_r1c1(self, drive_id, item_id, sheet_name, cell_addr, formula_r1c1):
        """Put a formula into ONE cell, given in R1C1 form, so references relative
        to the row it was copied from land relative to this row."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{cell_addr}')")
        payload = {"formulasR1C1": [[formula_r1c1]]}
        response = requests.patch(url, headers=self._headers(), json=payload)
        if response.status_code == 401:
            self._get_token()
            response = requests.patch(url, headers=self._headers(), json=payload)
        response.raise_for_status()
        return response.json()

    def clear_excel_cell_fill(self, drive_id, item_id, sheet_name, cell_addr):
        """Take a cell's fill off entirely (back to no fill — not white)."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{cell_addr}')/format/fill/clear")
        response = requests.post(url, headers=self._headers())
        if response.status_code == 401:
            self._get_token()
            response = requests.post(url, headers=self._headers())
        response.raise_for_status()

    def _batch(self, reqs):
        """One Graph JSON batch (at most 20 requests). Returns {id: response}.
        Retries the whole batch when Graph itself is throttled or busy."""
        import time
        body = {"requests": reqs}
        for attempt in range(4):
            response = requests.post(f"{GRAPH_API_BASE}/$batch", headers=self._headers(), json=body)
            if response.status_code == 401:
                self._get_token()
                response = requests.post(f"{GRAPH_API_BASE}/$batch", headers=self._headers(), json=body)
            if response.status_code in (429, 503, 504) and attempt < 3:
                time.sleep(min(2 * (attempt + 1), 15))
                continue
            response.raise_for_status()
            return {str(r.get("id")): r for r in response.json().get("responses", [])}
        return {}

    def update_excel_cell(self, drive_id, item_id, sheet_name, cell_addr, value, fill=None, font=None):
        """Write a value to a specific cell in a worksheet, with no text wrapping.
        Pass fill="#RRGGBB" to also shade the cell (used to mark Apollo's notes),
        and font="#RRGGBB" for the text colour on that fill — white on Apollo's
        purple (Jai, 2026-09-10).

        ONE request since 11 Dec 2026 (Jai: "lets do 1-4"): the words, the fill
        and the text colour go to Graph together, where they were three calls and
        a failed colour call was swallowed — 76824 said "Adj served" in purple and
        three SD cells said "SD lodged" in grey. A part Graph throttles is sent
        again. The words not landing raises as before; the words landing WITHOUT
        their colour raises ColourNotSet, so the caller can say so and the note is
        sent again (the retry finds the words and only paints).

        The font is set whenever the fill is: writing a value does not reset the
        font colour, so white text from a dark fill stayed white on a light one
        and the note was invisible (Sheriff 2026-08-12)."""
        import time
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        rel = f"/drives/{drive_id}/items/{item_id}/workbook/worksheets/{safe_sheet}/range(address='{cell_addr}')"
        hdr = {"Content-Type": "application/json"}
        parts = {"value": {"id": "value", "method": "PATCH", "url": rel, "headers": hdr, "body": {"values": [[value]]}},
                 "wrap": {"id": "wrap", "method": "PATCH", "url": f"{rel}/format", "headers": hdr, "body": {"wrapText": False}}}
        if fill:
            parts["fill"] = {"id": "fill", "method": "PATCH", "url": f"{rel}/format/fill", "headers": hdr, "body": {"color": fill}}
            parts["font"] = {"id": "font", "method": "PATCH", "url": f"{rel}/format/font", "headers": hdr, "body": {"color": font or "#000000"}}
        pending, last = dict(parts), {}
        for attempt in range(4):
            try:
                got = self._batch(list(pending.values()))
            except Exception as e:
                if "value" in pending:
                    raise                      # the words did not land: as it always was
                got, last = {}, {k: str(e) for k in pending}
            for k in list(pending):
                status = (got.get(k) or {}).get("status")
                if status is not None and 200 <= int(status) < 300:
                    pending.pop(k)
                else:
                    last[k] = f"HTTP {status}" if status is not None else last.get(k, "no answer")
            if "value" in pending and (got.get("value") or {}).get("status") not in (429, 503, 504, None):
                raise RuntimeError(f"{sheet_name}!{cell_addr}: the cell was not written ({last.get('value')})")
            if not pending or attempt == 3:
                break
            time.sleep(min(2 * (attempt + 1), 15))
        if "value" in pending:
            raise RuntimeError(f"{sheet_name}!{cell_addr}: the cell was not written ({last.get('value')})")
        if "fill" in pending or "font" in pending:
            raise ColourNotSet(f"{sheet_name}!{cell_addr}: the words are in, the colour is not ({last.get('fill') or last.get('font')})")
        return {"address": cell_addr}

    def get_column_a(self, drive_id, item_id, sheet_names, rows=2000):
        """Column A of many tabs in few calls (20 tabs a request): which matters
        are on which tab, without reading the tabs. {tab: [cell, ...]}; a tab that
        could not be read is left out."""
        import urllib.parse
        out = {}
        names = list(sheet_names)
        for i in range(0, len(names), 20):
            chunk = names[i:i + 20]
            reqs = [{"id": str(n), "method": "GET",
                     "url": (f"/drives/{drive_id}/items/{item_id}/workbook/worksheets/"
                             f"{urllib.parse.quote(s, safe='')}/range(address='A1:A{rows}')?$select=values")}
                    for n, s in enumerate(chunk)]
            got = self._batch(reqs)
            for n, s in enumerate(chunk):
                r = got.get(str(n)) or {}
                if r.get("status") == 200:
                    out[s] = [row[0] if row else "" for row in ((r.get("body") or {}).get("values") or [])]
        return out

    def update_excel_range(self, drive_id, item_id, sheet_name, range_addr, values):
        """Write a block of cells in ONE call. `values` is a 2D list matching the
        shape of range_addr.

        update_excel_cell is a round trip per cell, which is fine for a note but
        not for filling a whole column: this instance has 512MB and already logs
        hourly out-of-memory events, and a 60-row column would be 60 HTTPS calls.
        The caller builds the full block INCLUDING the cells it is leaving alone,
        so nothing outside its intent changes.
        """
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{range_addr}')")
        payload = {"values": values}
        response = requests.patch(url, headers=self._headers(), json=payload)
        if response.status_code == 401:
            self._get_token()
            response = requests.patch(url, headers=self._headers(), json=payload)
        response.raise_for_status()
        return response.json()

    def _patch_with_retry(self, url, payload, tries=4):
        """PATCH that waits out Microsoft's throttle (429 / 503 with Retry-After)
        and raises if it still fails, so a write is never half-believed."""
        import time
        response = None
        for attempt in range(tries):
            response = requests.patch(url, headers=self._headers(), json=payload)
            if response.status_code == 401:
                self._get_token()
                response = requests.patch(url, headers=self._headers(), json=payload)
            if response.status_code in (429, 503, 504) and attempt < tries - 1:
                try:
                    wait = float(response.headers.get("Retry-After", "") or 0)
                except ValueError:
                    wait = 0
                time.sleep(min(max(wait, 2 * (attempt + 1)), 20))
                continue
            break
        response.raise_for_status()

    def patch_excel_range_values(self, drive_id, item_id, sheet_name, range_addr, values, number_formats=None):
        """Write a block's values (and number formats) in ONE call. A null cell in
        either list is left exactly as it is — Graph skips nulls."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{range_addr}')")
        payload = {"values": values}
        if number_formats is not None:
            payload["numberFormat"] = number_formats
        self._patch_with_retry(url, payload)

    def set_excel_range_fill(self, drive_id, item_id, sheet_name, range_addr, fill):
        """Shade a cell or a run of cells; waits out a throttle and raises on failure."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{range_addr}')/format/fill")
        self._patch_with_retry(url, {"color": fill})

    def set_excel_fills(self, drive_id, item_id, sheet_name, fills):
        """Shade many cells or runs — [(address, "#RRGGBB"), ...] — 20 a request.
        A part Graph throttles is sent again; raises when some never land."""
        import time
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        base = f"/drives/{drive_id}/items/{item_id}/workbook/worksheets/{safe_sheet}"
        fills = list(fills)
        for i in range(0, len(fills), 20):
            pending = {str(n): f for n, f in enumerate(fills[i:i + 20])}
            for attempt in range(4):
                got = self._batch([{"id": k, "method": "PATCH", "url": f"{base}/range(address='{addr}')/format/fill",
                                    "headers": {"Content-Type": "application/json"}, "body": {"color": colour}}
                                   for k, (addr, colour) in pending.items()])
                pending = {k: f for k, f in pending.items()
                           if not 200 <= int((got.get(k) or {}).get("status") or 0) < 300}
                if not pending:
                    break
                time.sleep(min(3 * (attempt + 1), 15))
            if pending:
                raise RuntimeError(f"{sheet_name}: {len(pending)} fill(s) not set, first {next(iter(pending.values()))[0]}")

    def set_excel_range_font(self, drive_id, item_id, sheet_name, range_addr, color):
        """The text colour of a cell or a block; waits out a throttle and raises on failure."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{range_addr}')/format/font")
        self._patch_with_retry(url, {"color": color})

    def set_excel_cell_fill(self, drive_id, item_id, sheet_name, cell_addr, fill):
        """Shade one cell, leaving its value alone."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{cell_addr}')/format/fill")
        requests.patch(url, headers=self._headers(), json={"color": fill})

    def set_excel_cell_font_color(self, drive_id, item_id, sheet_name, cell_addr, color):
        """Set one cell's font colour, leaving its value alone."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
               f"/workbook/worksheets/{safe_sheet}/range(address='{cell_addr}')/format/font")
        requests.patch(url, headers=self._headers(), json={"color": color})

    def get_excel_cell_font_color(self, drive_id, item_id, sheet_name, cell_addr):
        """Read a cell's font colour, e.g. "#000000". Diagnostic use."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets/"
               f"{safe_sheet}/range(address='{cell_addr}')/format/font")
        return self._request("GET", url).get("color")

    def get_excel_cell_fills(self, drive_id, item_id, sheet_name, cells):
        """Many cells' background colours in few calls: Graph JSON batching, 20
        reads a request. Returns {cell: "#RRGGBB" | "" | None} — None when that
        cell's colour could not be read (it is then left alone by the caller)."""
        import time
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        base = f"/drives/{drive_id}/items/{item_id}/workbook/worksheets/{safe_sheet}"
        out = {c: None for c in cells}
        cells = list(cells)
        for i in range(0, len(cells), 20):
            chunk = cells[i:i + 20]
            pending = {str(n): c for n, c in enumerate(chunk)}
            for attempt in range(4):
                body = {"requests": [{"id": k, "method": "GET", "url": f"{base}/range(address='{c}')/format/fill"}
                                     for k, c in pending.items()]}
                response = requests.post(f"{GRAPH_API_BASE}/$batch", headers=self._headers(), json=body)
                if response.status_code == 401:
                    self._get_token()
                    response = requests.post(f"{GRAPH_API_BASE}/$batch", headers=self._headers(), json=body)
                if response.status_code in (429, 503, 504):
                    time.sleep(min(2 * (attempt + 1), 15))
                    continue
                response.raise_for_status()
                again = {}
                for r in response.json().get("responses", []):
                    cell = pending.get(str(r.get("id")))
                    if cell is None:
                        continue
                    if r.get("status") == 200:
                        out[cell] = (r.get("body") or {}).get("color") or ""
                    elif r.get("status") in (429, 503, 504):
                        again[str(r.get("id"))] = cell
                pending = again
                if not pending:
                    break
                time.sleep(min(2 * (attempt + 1), 15))
        return out

    def get_excel_cell_fill(self, drive_id, item_id, sheet_name, cell_addr):
        """Read a cell's background colour, e.g. "#ADD8E6". Diagnostic use."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        url = (f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets/"
               f"{safe_sheet}/range(address='{cell_addr}')/format/fill")
        return self._request("GET", url).get("color")

    def insert_excel_column(self, drive_id, item_id, sheet_name, col_letter):
        """Insert a new column at the given column letter, shifting existing columns right."""
        import urllib.parse
        safe_sheet = urllib.parse.quote(sheet_name, safe="")
        range_addr = f"{col_letter}:{col_letter}"
        url = f"{GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}/workbook/worksheets/{safe_sheet}/range(address='{range_addr}')/insert"
        payload = {"shift": "Right"}
        response = requests.post(url, headers=self._headers(), json=payload)
        if response.status_code == 401:
            self._get_token()
            response = requests.post(url, headers=self._headers(), json=payload)
        response.raise_for_status()
        return response.json()

    def test_connection(self):
        """Test the Graph API connection and return status info."""
        try:
            self._get_token()
            folder_id = self._find_folder_id()
            url = f"{GRAPH_API_BASE}/users/{self.mailbox}/mailFolders/{folder_id}"
            data = self._request("GET", url)
            return {
                "connected": True,
                "mailbox": self.mailbox,
                "folder": data.get("displayName", self.folder_name),
                "total_items": data.get("totalItemCount", 0),
                "unread_items": data.get("unreadItemCount", 0),
            }
        except Exception as e:
            return {
                "connected": False,
                "error": str(e),
                "mailbox": self.mailbox,
            }
