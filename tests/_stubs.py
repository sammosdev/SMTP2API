"""Minimal sys.modules stubs for optional third-party packages during unit tests."""

import sys
import types


def install_stubs() -> None:
    """Register stubs for aiosmtpd and googleapiclient/google.auth when not installed."""
    try:
        import aiosmtpd.smtp  # noqa: F401
    except ModuleNotFoundError:

        class _AuthResult:
            def __init__(self, *, success: bool = False, handled: bool = True):
                self.success = success
                self.handled = handled

        stub_smtp = {
            "aiosmtpd": types.ModuleType("aiosmtpd"),
            "aiosmtpd.controller": types.ModuleType("aiosmtpd.controller"),
            "aiosmtpd.smtp": types.ModuleType("aiosmtpd.smtp"),
        }
        stub_smtp["aiosmtpd.controller"].Controller = object
        stub_smtp["aiosmtpd.smtp"].AuthResult = _AuthResult
        stub_smtp["aiosmtpd.smtp"].Envelope = object
        stub_smtp["aiosmtpd.smtp"].LoginPassword = object
        stub_smtp["aiosmtpd.smtp"].Session = object
        stub_smtp["aiosmtpd.smtp"].SMTP = object
        sys.modules.update(stub_smtp)

    try:
        import googleapiclient.errors  # noqa: F401
    except ModuleNotFoundError:

        class HttpError(Exception):
            def __init__(self, resp, content, uri=None):
                super().__init__(f"HttpError {getattr(resp, 'status', 0)}")
                self.resp = resp
                self.content = content
                self.uri = uri

        class RefreshError(Exception):
            pass

        stub_google = {
            "google": types.ModuleType("google"),
            "google.auth": types.ModuleType("google.auth"),
            "google.auth.exceptions": types.ModuleType("google.auth.exceptions"),
            "google.auth.transport": types.ModuleType("google.auth.transport"),
            "google.auth.transport.requests": types.ModuleType("google.auth.transport.requests"),
            "google.oauth2": types.ModuleType("google.oauth2"),
            "google.oauth2.credentials": types.ModuleType("google.oauth2.credentials"),
            "google_auth_oauthlib": types.ModuleType("google_auth_oauthlib"),
            "google_auth_oauthlib.flow": types.ModuleType("google_auth_oauthlib.flow"),
            "googleapiclient": types.ModuleType("googleapiclient"),
            "googleapiclient.discovery": types.ModuleType("googleapiclient.discovery"),
            "googleapiclient.errors": types.ModuleType("googleapiclient.errors"),
        }
        stub_google["google.auth.exceptions"].RefreshError = RefreshError
        stub_google["google.auth.transport.requests"].Request = object
        stub_google["google.oauth2.credentials"].Credentials = object
        stub_google["google_auth_oauthlib.flow"].InstalledAppFlow = object
        stub_google["googleapiclient.discovery"].Resource = object
        stub_google["googleapiclient.discovery"].build = lambda *a, **kw: None
        stub_google["googleapiclient.errors"].HttpError = HttpError
        sys.modules.update(stub_google)
