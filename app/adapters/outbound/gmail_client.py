"""Outbound Gmail API adapter using google-api-python-client.

Handles OAuth2 token management (with automatic refresh) and translates
the InboundEmail domain model into Gmail API send requests.
"""

import asyncio
import base64
import json
import logging
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError

from app.domain.models.email import InboundEmail

logger = logging.getLogger(__name__)

# Gmail API scopes required for sending messages
_SCOPES: list[str] = ["https://www.googleapis.com/auth/gmail.send"]

# Default file paths (overridable via env vars)
_DEFAULT_TOKEN_PATH = "/app/secrets/token.json"
_DEFAULT_CREDENTIALS_PATH = "/app/secrets/credentials.json"
_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

_MANAGED_HEADERS: frozenset[str] = frozenset(
    {
        "from",
        "to",
        "cc",
        "bcc",
        "subject",
        "message-id",
        "content-type",
        "content-transfer-encoding",
        "content-disposition",
        "mime-version",
    }
)


# ---------------------------------------------------------------------------
# OAuth credential management
# ---------------------------------------------------------------------------


class GmailCredentialManager:
    """Manages OAuth2 credentials with automatic refresh.

    Loads persisted tokens from disk and transparently refreshes them
    when they expire. Falls back to the installed-app authorization
    flow when no valid token exists.
    """

    def __init__(
        self,
        token_path: str | None = None,
        credentials_path: str | None = None,
    ) -> None:
        self._token_path = Path(token_path or os.environ.get("GMAIL_TOKEN_PATH", _DEFAULT_TOKEN_PATH))
        self._credentials_path = Path(
            credentials_path or os.environ.get("GMAIL_CREDENTIALS_PATH", _DEFAULT_CREDENTIALS_PATH)
        )
        self._creds: Credentials | None = None
        self._lock = threading.Lock()

    def get_credentials(self) -> Credentials:
        """Return valid OAuth2 credentials, refreshing or re-authorizing as needed."""
        with self._lock:
            creds = self._creds
            if creds and creds.valid:
                return creds

            # Attempt to load persisted token
            if self._token_path.exists():
                creds = Credentials.from_authorized_user_file(str(self._token_path), _SCOPES)
                self._creds = creds

            # Refresh expired token
            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    self._persist_token()
                    logger.info("OAuth token refreshed successfully")
                    return creds
                except RefreshError as exc:
                    logger.error("Token refresh failed: %s", exc)
                    self._creds = None
                    creds = None

        # If still no valid creds, run the headless authorization flow outside the lock
        if not creds or not creds.valid:
            if not self._credentials_path.exists():
                raise FileNotFoundError(
                    f"Gmail credentials file not found: {self._credentials_path}. "
                    "Set GMAIL_CREDENTIALS_PATH or place credentials.json in /app/secrets/."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(self._credentials_path), _SCOPES)
            # http://localhost is always permitted for Desktop-type OAuth clients
            # and must be set before calling authorization_url() so Google
            # includes it in the redirect and does not return 400 invalid_request.
            flow.redirect_uri = "http://localhost"
            auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
            if not sys.stdin.isatty():
                raise RuntimeError(
                    "No valid OAuth token found and stdin is not a TTY. "
                    "Run the container interactively to complete the OAuth flow:\n"
                    "  docker-compose run --rm smtp2api"
                )
            print(
                "\n" + "=" * 72 + "\n"
                "Gmail OAuth2 Authorization Required\n"
                "=" * 72 + "\n"
                f"1. Open this URL in a browser:\n\n  {auth_url}\n\n"
                "2. Sign in and click Allow.\n\n"
                "3. The browser will show a connection error — that is expected.\n"
                "   Look at the address bar. The URL will contain ?code=XXXXX\n"
                "   Copy everything after 'code=' up to the next '&' (or end).\n",
                flush=True,
            )
            code = input("Paste the authorization code here: ").strip()
            flow.fetch_token(code=code)
            with self._lock:
                creds = flow.credentials
                self._creds = creds
                self._persist_token()
            logger.info("New OAuth token obtained and persisted")

        return creds  # type: ignore[return-value]

    def _persist_token(self) -> None:
        """Write current credentials to disk so they survive restarts."""
        if self._creds is None:
            return
        self._token_path.parent.mkdir(parents=True, exist_ok=True)
        self._token_path.write_text(self._creds.to_json())
        logger.debug("Token persisted to %s", self._token_path)

    def invalidate(self) -> None:
        """Discard cached credentials so the next call forces a refresh."""
        with self._lock:
            self._creds = None

    def check_status(self, timeout: float = 5.0) -> dict[str, Any]:
        """Non-interactively verify OAuth2 token validity and scope with Google."""
        with self._lock:
            creds = self._creds
            if creds is None:
                if not self._token_path.exists():
                    return {"ok": False, "status": "missing_token", "error": "OAuth token file not found"}
                try:
                    creds = Credentials.from_authorized_user_file(str(self._token_path), _SCOPES)
                    self._creds = creds
                except Exception as exc:
                    return {"ok": False, "status": "invalid_token_file", "error": str(exc)}

            if creds.expired:
                if not creds.refresh_token:
                    return {"ok": False, "status": "expired", "error": "OAuth token expired with no refresh token"}
                try:
                    creds.refresh(Request())
                    self._persist_token()
                except Exception as exc:
                    self._creds = None
                    return {"ok": False, "status": "refresh_failed", "error": str(exc)}

            token = getattr(creds, "token", None)
            if not token:
                return {"ok": False, "status": "missing_token", "error": "No access token available"}

        body = urllib.parse.urlencode({"access_token": token}).encode("ascii")
        req = urllib.request.Request(
            _TOKENINFO_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                info = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (400, 401):
                return {"ok": False, "status": "invalid_token", "error": f"Token rejected by Google (HTTP {code})"}
            return {"ok": False, "status": "unreachable", "error": f"Google tokeninfo returned HTTP {code}"}
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return {"ok": False, "status": "unreachable", "error": str(exc)}

        scopes = set(str(info.get("scope", "")).split())
        if not set(_SCOPES).issubset(scopes):
            return {"ok": False, "status": "missing_scope", "error": "Token lacks required gmail.send scope"}

        try:
            expires_in = int(info.get("expires_in", 0))
        except TypeError, ValueError:
            expires_in = 0
        return {"ok": True, "status": "ok", "expires_in": expires_in}


# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------


class GmailSendError(Exception):
    """Raised when sending via the Gmail API fails.

    Attributes
    ----------
    retryable:
        ``True`` if the caller should retry the operation.
    status_code:
        The HTTP status code from the Gmail API (0 if not applicable).
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        status_code: int = 0,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Gmail API client
# ---------------------------------------------------------------------------


class GmailClient:
    """Sends emails through the Gmail API.

    Parameters
    ----------
    credential_manager:
        Provides refreshable OAuth2 credentials.
    user_id:
        The Gmail user to send as. Defaults to ``"me"`` (the authenticated
        user) or the value of ``GMAIL_USER_ID``.
    """

    def __init__(
        self,
        credential_manager: GmailCredentialManager,
        user_id: str | None = None,
    ) -> None:
        self._cred_mgr = credential_manager
        self._user_id = user_id or os.environ.get("GMAIL_USER_ID", "me")
        self._service: Resource | None = None
        self._service_lock = threading.Lock()

    # -- public API ----------------------------------------------------------

    async def send(self, email_msg: InboundEmail) -> dict[str, Any]:
        """Send an InboundEmail via the Gmail API.

        Returns the Gmail API response dict on success.

        Raises
        ------
        GmailSendError
            Wraps authentication, HTTP, and unexpected errors with
            categorized severity.
        """
        # The google-api-python-client is synchronous, so we offload
        # the blocking call to a thread to keep the event loop free.
        return await asyncio.to_thread(self._send_sync, email_msg)

    # -- internal helpers ----------------------------------------------------

    def _get_service(self) -> Resource:
        """Build (or return cached) Gmail API service resource."""
        with self._service_lock:
            if self._service is not None:
                return self._service
            creds = self._cred_mgr.get_credentials()
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
            return self._service

    def _invalidate_service(self) -> None:
        """Force credential and service refresh on next call."""
        with self._service_lock:
            self._service = None
            self._cred_mgr.invalidate()

    def _build_mime(self, email_msg: InboundEmail) -> str:
        """Construct a MIME message and return its base64url-encoded form."""
        if email_msg.attachments or (email_msg.body_text and email_msg.body_html):
            mime = MIMEMultipart("mixed")
            # Attach body content only when present
            if email_msg.body_text or email_msg.body_html:
                alt = MIMEMultipart("alternative")
                if email_msg.body_text:
                    alt.attach(MIMEText(email_msg.body_text, "plain", "utf-8"))
                if email_msg.body_html:
                    alt.attach(MIMEText(email_msg.body_html, "html", "utf-8"))
                mime.attach(alt)
            # Add attachments
            for att in email_msg.attachments:
                part = MIMEApplication(att.content)
                del part["Content-Type"]  # remove default octet-stream before setting correct type
                part["Content-Type"] = att.content_type
                part.add_header("Content-Disposition", "attachment", filename=att.filename)
                mime.attach(part)
        elif email_msg.body_html:
            mime = MIMEText(email_msg.body_html, "html", "utf-8")  # type: ignore[assignment]
        else:
            mime = MIMEText(email_msg.body_text or "", "plain", "utf-8")  # type: ignore[assignment]

        mime["From"] = email_msg.sender
        if email_msg.recipients:
            mime["To"] = ", ".join(email_msg.recipients)
        if email_msg.bcc:
            mime["Bcc"] = ", ".join(email_msg.bcc)
        mime["Subject"] = email_msg.subject
        if email_msg.message_id:
            mime["Message-ID"] = email_msg.message_id
        for key, value in email_msg.headers.items():
            if key.lower() in _MANAGED_HEADERS or "\r" in key or "\n" in key:
                continue
            mime[key] = " ".join(str(value).splitlines())

        raw_bytes: bytes = mime.as_bytes()
        return base64.urlsafe_b64encode(raw_bytes).decode("ascii")

    def _send_sync(self, email_msg: InboundEmail) -> dict[str, Any]:
        """Blocking send executed inside ``asyncio.to_thread``."""
        raw_b64 = self._build_mime(email_msg)
        body: dict[str, str] = {"raw": raw_b64}

        try:
            service = self._get_service()
            result: dict[str, Any] = service.users().messages().send(userId=self._user_id, body=body).execute()
            logger.info(
                "Gmail API accepted message id=%s for %s",
                result.get("id"),
                email_msg.recipients,
            )
            return result

        except HttpError as exc:
            status = exc.resp.status if exc.resp else 0
            if status == 401:
                logger.warning("Gmail 401 — invalidating credentials and retrying")
                self._invalidate_service()
                raise GmailSendError(
                    "Authentication failed; credentials invalidated for retry",
                    retryable=True,
                    status_code=status,
                ) from exc
            if status == 429:
                logger.warning("Gmail 429 — rate limited")
                raise GmailSendError(
                    "Rate limited by Gmail API",
                    retryable=True,
                    status_code=status,
                ) from exc
            logger.error("Gmail API HTTP error %d: %s", status, exc)
            raise GmailSendError(
                f"Gmail API error (HTTP {status})",
                retryable=status >= 500,
                status_code=status,
            ) from exc

        except RefreshError as exc:
            logger.error("OAuth refresh failed during send: %s", exc)
            self._invalidate_service()
            raise GmailSendError(
                "OAuth token refresh failed",
                retryable=True,
                status_code=0,
            ) from exc

        except Exception as exc:
            logger.exception("Unexpected error sending via Gmail API")
            raise GmailSendError(
                f"Unexpected error: {exc}",
                retryable=False,
                status_code=0,
            ) from exc
