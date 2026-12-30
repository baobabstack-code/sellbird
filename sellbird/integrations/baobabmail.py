"""Baobab Mail API provider — send via REST API and read replies from catch-all inbox.

Uses https://baobabmail.dev (or BAOBAB_MAIL_API_URL):
- Sending: POST /api/emails
- Reading replies: GET /api/inboxes/messages?folder=inbox&unread=1
  and GET /api/inboxes/messages/{id} (returns full body and marks as read)
- Connection check: GET /api/inboxes

.env:
    BAOBAB_MAIL_API_KEY=   (Full Access API key, NOT Sending Only)
    BAOBAB_MAIL_API_URL=   (optional, defaults to https://baobabmail.dev)
"""

import logging
import os
import re
from email.utils import formataddr, make_msgid, parseaddr

import httpx

from sellbird.integrations.mail_provider import (
    InboundMessage,
    MailIdentity,
    MailProvider,
    SendResult,
    identity_from_config,
    looks_like_bounce,
)
from sellbird.integrations.signature import SignatureError, load_signature, render_html

DEFAULT_API_URL = "https://baobabmail.dev"
_AUTO_REPLY_HEADERS = (
    "Auto-Submitted", "X-Autoreply", "X-Autorespond", "X-Autoresponse", "Precedence",
)
logger = logging.getLogger("sellbird.baobabmail")


class BaobabMailReadError(Exception):
    """The inbox couldn't be read. Raised (not swallowed into 'no replies')
    so the Handler holds sending and Today says why."""


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def _extract_auto_headers(raw_headers) -> dict[str, str]:
    if not isinstance(raw_headers, dict):
        return {}
    lowered = {str(k).lower(): str(v) for k, v in raw_headers.items()}
    out: dict[str, str] = {}
    for name in _AUTO_REPLY_HEADERS:
        key = name.lower()
        if key in lowered and lowered[key]:
            out[key] = lowered[key]
    return out


class BaobabMailProvider(MailProvider):
    name = "baobabmail"
    carries_headers = True

    def __init__(self, config, env, *, identity: MailIdentity | None = None):
        self.config = config
        self.identity = identity or identity_from_config(config)
        self.api_key = (
            getattr(env, "baobab_mail_api_key", "")
            or os.getenv("BAOBAB_MAIL_API_KEY", "")
        ).strip()
        raw_url = (
            getattr(env, "baobab_mail_api_url", "")
            or os.getenv("BAOBAB_MAIL_API_URL", "")
            or DEFAULT_API_URL
        ).strip()
        self.api_url = (raw_url or DEFAULT_API_URL).rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }

    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        thread_ref: str = "",
        in_reply_to: str = "",
        headers=(),
    ) -> SendResult:
        if not self.is_configured():
            return SendResult(ok=False, error="BAOBAB_MAIL_API_KEY missing from .env")
        try:
            sig = load_signature(self.config)
        except SignatureError as e:
            return SendResult(ok=False, error=f"signature: {e}"[:300])

        address = (self.identity.address or "").strip()
        if not address or "@" not in address:
            return SendResult(ok=False, error="persona.email is not configured")

        from_addr = (
            formataddr((self.identity.display_name, address))
            if self.identity.display_name
            else address
        )
        message_id = make_msgid(domain=address.split("@")[-1])
        req_headers: dict[str, str] = {"Message-ID": message_id}
        if in_reply_to:
            req_headers["In-Reply-To"] = in_reply_to
            req_headers["References"] = in_reply_to
        for name, value in headers:
            req_headers[name] = value

        payload: dict = {
            "from": from_addr,
            "to": [to_email],
            "subject": subject,
            "text": body,
            "headers": req_headers,
        }
        if sig is not None:
            payload["html"] = render_html(body, sig)

        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    f"{self.api_url}/api/emails",
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json=payload,
                )
        except Exception as e:
            logger.error(f"Baobab Mail send failed to {to_email}: {e}")
            return SendResult(ok=False, error=str(e)[:300], uncertain=True)

        if 200 <= resp.status_code < 300:
            return SendResult(ok=True, message_id=message_id, thread_ref=message_id)

        detail = resp.text[:300]
        try:
            body_json = resp.json()
            if isinstance(body_json, dict) and body_json.get("error"):
                detail = str(body_json["error"])[:300]
        except Exception:
            pass
        uncertain = resp.status_code >= 500
        logger.error(f"Baobab Mail send HTTP {resp.status_code} to {to_email}: {detail}")
        return SendResult(
            ok=False,
            error=f"Baobab Mail HTTP {resp.status_code}: {detail}"[:300],
            uncertain=uncertain,
        )

    async def get_replies(self, limit: int = 50) -> list[InboundMessage]:
        if not self.is_configured():
            raise BaobabMailReadError("BAOBAB_MAIL_API_KEY missing from .env")

        sending_domain = self.identity.address.rpartition("@")[2].strip().lower()
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    f"{self.api_url}/api/inboxes/messages",
                    params={"folder": "inbox", "unread": "1"},
                    headers=self._headers(),
                )
                if resp.status_code in (401, 403):
                    raise BaobabMailReadError(
                        "Baobab Mail rejected the API key when reading replies "
                        "(ensure it is a Full Access key, not Sending Only)."
                    )
                if resp.status_code != 200:
                    raise BaobabMailReadError(
                        f"Baobab Mail inbox list failed (HTTP {resp.status_code})."
                    )
                data = resp.json()
                rows = (data.get("data") or {}).get("messages") if isinstance(data, dict) else None
                if not isinstance(rows, list):
                    raise BaobabMailReadError("Baobab Mail returned an unexpected inbox response.")

                out: list[InboundMessage] = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if str(row.get("direction") or "").lower() == "outbound":
                        continue
                    row_domain = str(row.get("domain_name") or "").strip().lower()
                    if sending_domain and row_domain and row_domain != sending_domain:
                        continue
                    msg_row_id = row.get("id")
                    if not msg_row_id:
                        continue
                    detail_resp = await client.get(
                        f"{self.api_url}/api/inboxes/messages/{msg_row_id}",
                        headers=self._headers(),
                    )
                    if detail_resp.status_code != 200:
                        logger.warning(
                            f"Baobab Mail message {msg_row_id} fetch returned {detail_resp.status_code}"
                        )
                        continue
                    detail_json = detail_resp.json()
                    msg = ((detail_json.get("data") or {}).get("message")
                           if isinstance(detail_json, dict) else None)
                    if not isinstance(msg, dict):
                        continue
                    raw_from = str(msg.get("from_email") or "")
                    from_email = (parseaddr(raw_from)[1] or raw_from).strip().lower()
                    if not from_email:
                        continue
                    subject = str(msg.get("subject") or "")
                    text_body = str(msg.get("text_content") or "").strip()
                    if not text_body and msg.get("html_content"):
                        text_body = _strip_html(str(msg.get("html_content") or ""))
                    raw_headers = msg.get("headers") if isinstance(msg.get("headers"), dict) else {}
                    hdr_lower = {str(k).lower(): str(v).strip() for k, v in raw_headers.items()}
                    message_id = (
                        str(msg.get("message_id") or "").strip()
                        or hdr_lower.get("message-id", "")
                    )
                    in_reply_to = (
                        str(msg.get("in_reply_to") or "").strip()
                        or hdr_lower.get("in-reply-to", "")
                    )
                    out.append(InboundMessage(
                        provider_id=str(msg.get("id") or msg_row_id),
                        from_email=from_email,
                        subject=subject,
                        body=text_body[:5000],
                        message_id=message_id,
                        in_reply_to=in_reply_to,
                        thread_ref=str(msg.get("thread_id") or in_reply_to or "").strip(),
                        date=str(msg.get("received_at") or msg.get("created_at") or ""),
                        is_bounce=looks_like_bounce(from_email, subject),
                        headers=_extract_auto_headers(raw_headers),
                    ))
                    if len(out) >= limit:
                        break
                return out
        except BaobabMailReadError:
            raise
        except Exception as e:
            logger.error(f"Baobab Mail reply fetch failed: {e}")
            raise BaobabMailReadError(f"Couldn't read Baobab Mail inbox: {str(e)[:200]}") from e

    async def test_connection(self) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "BAOBAB_MAIL_API_KEY missing from .env"
        sending_domain = self.identity.address.rpartition("@")[2].strip().lower()
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(
                    f"{self.api_url}/api/inboxes",
                    headers=self._headers(),
                )
        except Exception as e:
            return False, f"Could not reach Baobab Mail ({self.api_url}): {str(e)[:200]}"
        if resp.status_code in (401, 403):
            return (
                False,
                "Baobab Mail rejected the API key (make sure it is a Full Access key, not Sending Only).",
            )
        if resp.status_code != 200:
            return False, f"Baobab Mail returned HTTP {resp.status_code}: {resp.text[:200]}"
        try:
            body = resp.json()
            inboxes = (body.get("data") or {}).get("inboxes") if isinstance(body, dict) else []
            if not isinstance(inboxes, list):
                inboxes = body.get("inboxes", []) if isinstance(body, dict) else []
        except Exception:
            inboxes = []
        domains = {
            str(i.get("domain_name") or i.get("domain") or str(i.get("address") or "").rpartition("@")[2]).strip().lower()
            for i in inboxes if isinstance(i, dict)
        }
        if sending_domain and sending_domain in domains:
            return True, f"Baobab Mail connected ({len(inboxes)} inbox(es), {sending_domain} found)"
        if sending_domain and domains:
            return True, f"Baobab Mail connected ({len(inboxes)} inbox(es); note: {sending_domain} not listed yet)"
        return True, f"Baobab Mail connected ({len(inboxes)} inbox(es))"
