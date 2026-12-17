"""Google Drive integration (the only cloud provider for now).

Documents live in each user's own Drive account under a ``StudyHub/`` tree::

    StudyHub/
    ├── My Documents/<Subject>/<Topic>/<files>   (the user's own library)
    └── Shared/<Sender>/<Collection>/<files>     (copies received from others)

StudyHub's database stores only references (Drive file IDs) plus the small
extracted-text index — never the document bytes. Uploads from the browser go
to Google via resumable-upload sessions created here. Files larger than the
deployment's request limit are sent to StudyHub in chunks and relayed chunk
by chunk to Google, so they bypass the server size cap without browser CORS
issues and are still stored only in the user's Drive.

OAuth uses the ``drive.file`` scope: the app can only see files/folders it
created or the user picked with the Picker, which keeps both the permission
errors and Google's verification burden small. Refresh tokens are stored
Fernet-encrypted; access tokens live briefly in Django's cache.
"""

import base64
import hashlib
import logging
import mimetypes
import os
import re
import secrets
import tempfile

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
FOLDER_MIME = "application/vnd.google-apps.folder"
SCOPES = "openid email profile https://www.googleapis.com/auth/drive.file"
ACCESS_TOKEN_CACHE_SECONDS = 3000  # Google access tokens last ~1 hour.
# Google resumable uploads require every non-final chunk to be a multiple of
# 256 KiB. 3 MiB stays below Vercel's ~4.5 MB request-body cap (including
# HTTP overhead) while reducing the number of chunk requests.
RESUMABLE_UPLOAD_CHUNK_UNIT = 256 * 1024
RESUMABLE_UPLOAD_CHUNK_BYTES = 3 * 1024 * 1024

STUDYHUB_ROOT_NAME = "StudyHub"
MAIN_FOLDER_NAME = "My Documents"
SHARED_FOLDER_NAME = "Shared"

# Google Workspace "native" files have no binary content to copy/download;
# they must be exported to a regular format. PDF is viewable in StudyHub
# without a server-side Office converter.
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"
GOOGLE_EXPORT_FORMATS = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf"),
}
GOOGLE_NATIVE_KIND_NAMES = {
    "application/vnd.google-apps.document": "Google Docs",
    "application/vnd.google-apps.spreadsheet": "Google Sheets",
    "application/vnd.google-apps.presentation": "Google Slides",
    "application/vnd.google-apps.drawing": "Google Drawing",
    "application/vnd.google-apps.form": "Google Forms",
    "application/vnd.google-apps.site": "Google Sites",
    "application/vnd.google-apps.jam": "Google Jamboard",
}


class GoogleDriveError(Exception):
    """User-safe Drive failure (message is shown to the user)."""


# ── Token encryption ──────────────────────────────────────────────────────


def _fernet():
    from cryptography.fernet import Fernet

    raw = (
        getattr(settings, "GOOGLE_TOKEN_ENCRYPTION_KEY", "")
        or settings.SECRET_KEY
    )
    try:
        return Fernet(raw.encode())
    except Exception:
        # Any raw secret (env value or SECRET_KEY) is stretched into a valid
        # Fernet key so dev setups work without generating a separate key.
        key = base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest())
        return Fernet(key)


def encrypt_text(raw):
    if not raw:
        return ""
    return _fernet().encrypt(raw.encode()).decode()


def decrypt_text(encrypted):
    if not encrypted:
        return ""
    try:
        return _fernet().decrypt(encrypted.encode()).decode()
    except Exception:
        logger.warning("Could not decrypt a stored Google refresh token")
        return ""


def _app_config():
    """DB-stored app OAuth config (set from the admin setup page), if any."""
    try:
        from .models import GoogleDriveAppConfig

        # The setup page writes the singleton at pk=1, but a row created via
        # the Django admin could have any pk. Always read the lowest one so
        # both paths agree on which configuration is active.
        return GoogleDriveAppConfig.objects.order_by("pk").first()
    except Exception:
        # Table not migrated yet (or DB unavailable during startup checks).
        return None


def get_oauth_client_id():
    config = _app_config()
    if config is not None and config.client_id:
        return config.client_id
    return getattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "")


def get_oauth_client_secret():
    config = _app_config()
    if config is not None and config.client_secret_encrypted:
        return config.get_client_secret()
    return getattr(settings, "GOOGLE_DRIVE_CLIENT_SECRET", "")


def _clean_google_setting(value):
    """Trim copied whitespace and accidental surrounding quotes."""
    value = str(value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def get_picker_api_key():
    config = _app_config()
    if config is not None and config.picker_api_key:
        return _clean_google_setting(config.picker_api_key)
    return _clean_google_setting(getattr(settings, "GOOGLE_PICKER_API_KEY", ""))


def get_picker_app_id():
    """Cloud project number passed to the Picker as its App ID.

    Google requires ``PickerBuilder.setAppId`` for the ``drive.file`` scope,
    so the Picker needs the project number (not the OAuth client ID).
    """
    config = _app_config()
    if config is not None and config.picker_app_id:
        return _clean_google_setting(config.picker_app_id)
    return _clean_google_setting(getattr(settings, "GOOGLE_PICKER_APP_ID", ""))


def picker_api_key_format_valid():
    return get_picker_api_key().startswith("AIza")


def picker_app_id_format_valid():
    return get_picker_app_id().isdigit()


def picker_config_issues():
    """Actionable Picker setup warnings; never includes secret values."""
    issues = []
    api_key = get_picker_api_key()
    app_id = get_picker_app_id()
    if api_key and not picker_api_key_format_valid():
        issues.append(
            "The Picker API key does not look like a Google API key "
            "(it should start with AIza...). Copy the API key from "
            "Google Cloud Console -> APIs & Services -> Credentials, "
            "not the OAuth client ID or secret."
        )
    if app_id and not picker_app_id_format_valid():
        issues.append(
            "The Picker App ID must be the Google Cloud project number "
            "(digits only), not the OAuth client ID."
        )
    return issues


def google_configured():
    """True when an app-level OAuth client is available (DB config or env).

    This is the *app's* client — every user still connects their own Google
    account with it and gets their own CloudAccount/folders.
    """
    return bool(get_oauth_client_id() and get_oauth_client_secret())


def google_config_source():
    """Where the active OAuth client comes from: ``database``, ``environment``
    or ``none``. Used by the /health/ diagnostic (never reveals the secret)."""
    config = _app_config()
    if config is not None and (config.client_id or config.client_secret_encrypted):
        return "database"
    if getattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "") or getattr(
        settings, "GOOGLE_DRIVE_CLIENT_SECRET", ""
    ):
        return "environment"
    return "none"


# ── OAuth ─────────────────────────────────────────────────────────────────


def build_authorize_url(state, redirect_uri):
    from urllib.parse import urlencode

    params = {
        "client_id": get_oauth_client_id(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent",  # always mint a refresh token on (re)connect
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def _google_token_error(response):
    """Turn Google's OAuth error payload into an actionable message."""
    try:
        payload = response.json() or {}
    except ValueError:
        payload = {}
    code = str(payload.get("error") or "")
    description = str(payload.get("error_description") or "")
    if code == "redirect_uri_mismatch":
        return (
            "Google rejected the redirect URI. In Google Auth Platform → "
            "Clients (formerly APIs & Services → Credentials), open your web "
            "client and add the exact URI ending in "
            "/integrations/google/callback/ that matches the address you use in "
            "the browser (scheme, host and port must match exactly, e.g. "
            "http://localhost:8000 vs http://127.0.0.1:8000), then try again."
        )
    if code == "invalid_client":
        return (
            "Google didn't recognise this app's OAuth client. Check the client "
            "ID and secret on /integrations/google/setup/."
        )
    if code == "access_denied":
        return (
            "Google denied access. If you didn't cancel, this Google account "
            "may not be allowed to use the app yet — in Google Auth Platform → "
            "Audience, add the account as a Test user (or Publish app so every "
            "user can connect)."
        )
    if code == "invalid_grant":
        return (
            "Google no longer accepts this connection (it expired or was "
            "revoked). Connect Google Drive again."
        )
    if description:
        return f"Google error: {code or 'unknown'} — {description}"
    return f"Google error: {code or 'unknown'} (HTTP {response.status_code})"


def exchange_code(code, redirect_uri):
    """Swap an authorization code for tokens. Returns the token payload."""
    response = requests.post(
        TOKEN_URL,
        data={
            "code": code,
            "client_id": get_oauth_client_id(),
            "client_secret": get_oauth_client_secret(),
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if response.status_code != 200:
        raise GoogleDriveError(_google_token_error(response))
    return response.json()


def fetch_userinfo(access_token):
    response = requests.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if response.status_code != 200:
        return {}
    return response.json() or {}


def revoke_refresh_token(raw_token):
    try:
        requests.post(REVOKE_URL, data={"token": raw_token}, timeout=15)
    except requests.RequestException:
        logger.warning("Google token revocation request failed", exc_info=True)


def _cache_key(account):
    return f"google_access_token:{account.pk}"


def get_access_token_for_account(account, force_refresh=False):
    """Return a valid access token, refreshing (and caching) as needed."""
    if not force_refresh:
        cached = cache.get(_cache_key(account))
        if cached:
            return cached
    refresh_token = account.get_refresh_token()
    if not refresh_token:
        raise GoogleDriveError(
            "Google Drive isn't connected for this account. Connect it first."
        )
    if not google_configured():
        raise GoogleDriveError("Google Drive isn't configured on the server yet.")
    response = requests.post(
        TOKEN_URL,
        data={
            "client_id": get_oauth_client_id(),
            "client_secret": get_oauth_client_secret(),
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if response.status_code != 200:
        error_code = ""
        try:
            error_code = str((response.json() or {}).get("error") or "")
        except ValueError:
            error_code = ""
        if error_code == "invalid_grant" or "invalid_grant" in (response.text or ""):
            raise GoogleDriveError(
                "Your Google Drive connection expired or was revoked. "
                "Reconnect it from your profile (or sign in with Google again)."
            )
        raise GoogleDriveError(
            "Google Drive is temporarily unavailable. Please try again in a moment."
        )
    access_token = (response.json() or {}).get("access_token", "")
    if access_token:
        cache.set(_cache_key(account), access_token, ACCESS_TOKEN_CACHE_SECONDS)
    return access_token


def invalidate_access_token(account):
    cache.delete(_cache_key(account))


def new_oauth_state():
    return secrets.token_urlsafe(32)


# ── Folder-name handling ──────────────────────────────────────────────────

_INVALID_FOLDER_CHARS = re.compile(r"[/\\\x00-\x1f\x7f]")


def sanitize_folder_name(name, fallback="Folder"):
    cleaned = _INVALID_FOLDER_CHARS.sub(" ", str(name or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:200].strip()
    return cleaned or fallback


class _SizedStream:
    """Iterable with a known length.

    requests inspects ``__len__`` to send an exact Content-Length; without it
    it would switch to chunked transfer encoding, which Google's resumable
    upload endpoint rejects.
    """

    def __init__(self, iterable, size):
        self._iterable = iterable
        self._size = int(size)

    def __iter__(self):
        return iter(self._iterable)

    def __len__(self):
        return self._size


def _spool_stream(stream):
    """Write an iterable/file-like stream to a temp file; return its path."""
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".upload")
    try:
        if hasattr(stream, "read"):
            while True:
                chunk = stream.read(256 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
        else:
            for chunk in stream:
                if chunk:
                    handle.write(chunk)
    finally:
        handle.close()
    return handle.name


# ── Drive client (bound to one connected account) ─────────────────────────


class GoogleDriveClient:
    def __init__(self, account):
        self.account = account

    # -- low-level ---------------------------------------------------------

    def _request(self, method, url, _retried=False, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault(
            "Authorization", f"Bearer {self.account.get_access_token()}"
        )
        try:
            response = requests.request(method, url, headers=headers, **kwargs)
        except requests.RequestException as exc:
            raise GoogleDriveError(
                "Couldn't reach Google Drive. Please try again in a moment."
            ) from exc
        if response.status_code == 401 and not _retried:
            # Cached access token was revoked/expired early — refresh once.
            fresh = self.account.get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {fresh}"
            return self._request(method, url, _retried=True, headers=headers, **kwargs)
        return response

    def _call(self, method, url, **kwargs):
        response = self._request(method, url, **kwargs)
        if response.status_code >= 400:
            raise GoogleDriveError(_google_error_message(response))
        return response

    def _json(self, method, url, **kwargs):
        response = self._call(method, url, **kwargs)
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json() or {}
        except ValueError:
            return {}

    # -- metadata / folders -------------------------------------------------

    def get_metadata(
        self,
        file_id,
        fields="id,name,mimeType,size,parents,trashed,modifiedTime,shortcutDetails",
    ):
        return self._json(
            "GET",
            f"{DRIVE_API}/files/{file_id}",
            params={"fields": fields, "supportsAllDrives": "true"},
        )

    def find_folder(self, name, parent_id=None):
        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        parent_clause = (
            f"'{parent_id}' in parents" if parent_id else "'root' in parents"
        )
        query = (
            f"name = '{safe}' and mimeType = '{FOLDER_MIME}' "
            f"and {parent_clause} and trashed = false"
        )
        data = self._json(
            "GET",
            f"{DRIVE_API}/files",
            params={
                "q": query,
                "fields": "files(id,name)",
                "pageSize": 5,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        files = data.get("files") or []
        return files[0]["id"] if files else ""

    def create_folder(self, name, parent_id=None):
        metadata = {"name": name, "mimeType": FOLDER_MIME}
        if parent_id:
            metadata["parents"] = [parent_id]
        data = self._json(
            "POST",
            f"{DRIVE_API}/files?supportsAllDrives=true",
            json=metadata,
        )
        return data.get("id", "")

    def ensure_folder(self, name, parent_id=None):
        folder_id = self.find_folder(name, parent_id)
        if folder_id:
            return folder_id
        return self.create_folder(name, parent_id)

    def rename_file(self, file_id, new_name):
        self._json(
            "PATCH",
            f"{DRIVE_API}/files/{file_id}?supportsAllDrives=true",
            json={"name": new_name},
        )

    def delete_file(self, file_id):
        """Trash a file/folder (Drive's DELETE moves it to trash)."""
        self._call(
            "DELETE", f"{DRIVE_API}/files/{file_id}?supportsAllDrives=true"
        )

    # -- uploads ------------------------------------------------------------

    def create_resumable_upload(self, metadata, size, content_type=None):
        """Start a resumable upload; returns the session URI the browser (or
        this server) PUTs the bytes to. The URI itself is the credential, so
        it is handed only to the owning user's browser for their own file."""
        mime = content_type or metadata.get("mimeType") or "application/octet-stream"
        response = self._call(
            "POST",
            f"{DRIVE_UPLOAD_API}/files?uploadType=resumable&supportsAllDrives=true",
            json=metadata,
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime,
                "X-Upload-Content-Length": str(int(size)),
            },
        )
        session_uri = response.headers.get("Location", "")
        if not session_uri:
            raise GoogleDriveError("Google Drive didn't start the upload. Try again.")
        return session_uri

    def upload_chunk(self, session_uri, data, offset, total_size, content_type=None):
        """Relay one byte range to an existing Google resumable upload.

        Returns ``{"done": bool, "metadata": dict, "next_offset": int}``.
        Errors are raised as user-facing ``GoogleDriveError`` exceptions.
        """
        length = len(data)
        end = int(offset) + length - 1
        headers = {
            "Content-Type": content_type or "application/octet-stream",
            "Content-Length": str(length),
            "Content-Range": f"bytes {int(offset)}-{end}/{int(total_size)}",
        }
        try:
            response = requests.put(session_uri, data=data, headers=headers, timeout=120)
        except requests.RequestException as exc:
            # The connection may have dropped after Google accepted the chunk.
            # Query the session so the caller learns the true committed offset
            # instead of blindly re-sending (or losing) bytes.
            try:
                return self.upload_status(session_uri, total_size)
            except GoogleDriveError:
                raise GoogleDriveError(
                    "Couldn't reach Google Drive while uploading. Please try again."
                ) from exc
        result = self._upload_session_result(response, total_size)
        if not result["done"] and result["next_offset"] >= int(total_size):
            return self.upload_status(session_uri, total_size)
        return result

    def upload_status(self, session_uri, total_size):
        """Ask Google how many bytes an upload session has committed."""
        try:
            response = requests.put(
                session_uri,
                headers={
                    "Content-Range": f"bytes */{int(total_size)}",
                    "Content-Length": "0",
                },
                timeout=60,
            )
        except requests.RequestException as exc:
            raise GoogleDriveError(
                "Couldn't reach Google Drive. Please try again in a moment."
            ) from exc
        return self._upload_session_result(response, total_size)

    def _upload_session_result(self, response, total_size):
        if response.status_code in (200, 201):
            try:
                metadata = response.json() or {}
            except ValueError:
                metadata = {}
            return {
                "done": True,
                "metadata": metadata,
                "next_offset": int(total_size),
            }
        if response.status_code == 308:
            match = re.match(
                r"bytes=0-(\d+)$", (response.headers.get("Range") or "").strip()
            )
            next_offset = int(match.group(1)) + 1 if match else 0
            return {
                "done": False,
                "metadata": {},
                "next_offset": min(next_offset, int(total_size)),
            }
        if response.status_code >= 400:
            raise GoogleDriveError(_google_error_message(response))
        raise GoogleDriveError(
            f"Google Drive upload failed (HTTP {response.status_code}). Please try again."
        )

    def upload_bytes_to_folder(self, data, filename, folder_id, content_type=None):
        """Upload in-memory bytes to a folder; returns the file resource."""
        session_uri = self.create_resumable_upload(
            {"name": filename, "parents": [folder_id]},
            size=len(data),
            content_type=content_type
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream",
        )
        try:
            response = requests.put(
                session_uri,
                data=data,
                headers={
                    "Content-Type": content_type
                    or mimetypes.guess_type(filename)[0]
                    or "application/octet-stream",
                    "Content-Length": str(len(data)),
                },
                timeout=600,
            )
        except requests.RequestException as exc:
            raise GoogleDriveError(
                "Couldn't finish uploading to Google Drive. Please try again."
            ) from exc
        if response.status_code >= 400:
            raise GoogleDriveError(_google_error_message(response))
        try:
            return response.json() or {}
        except ValueError:
            return {}

    def upload_stream_to_folder(
        self,
        stream,
        size,
        filename,
        folder_id,
        content_type=None,
        convert_to=None,
    ):
        """Server-side streaming upload (migration / relay) — bytes are never
        stored by StudyHub, they flow straight into the resumable session.

        When ``convert_to`` is a Google Workspace MIME type (for example
        Google Slides), Drive converts the uploaded file as part of the
        upload and the response is the converted file resource.
        """
        mime = (
            content_type
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        )
        metadata = {"name": filename, "parents": [folder_id]}
        if convert_to:
            metadata["mimeType"] = convert_to
        size = int(size or 0)
        temp_path = None
        handle = stream
        try:
            if size <= 0:
                # Unknown length (e.g. a Drive download without
                # Content-Length): spool to a temp file so the resumable
                # session gets an exact size, then upload it.
                temp_path = _spool_stream(stream)
                size = os.path.getsize(temp_path)
                handle = open(temp_path, "rb")
            session_uri = self.create_resumable_upload(
                metadata,
                size=size,
                content_type=mime,
            )
            # requests only sends Content-Length (instead of chunked) when the
            # body has a known length; a bare generator has none, and sending
            # both headers makes Google reject the upload.
            body = handle if hasattr(handle, "read") else _SizedStream(handle, size)
            try:
                response = requests.put(
                    session_uri,
                    data=body,
                    headers={"Content-Type": mime},
                    timeout=1800,
                )
            except requests.RequestException as exc:
                raise GoogleDriveError(
                    "Couldn't finish uploading to Google Drive. Please try again."
                ) from exc
        finally:
            if temp_path:
                try:
                    handle.close()
                except Exception:
                    pass
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
        if response.status_code >= 400:
            raise GoogleDriveError(_google_error_message(response))
        try:
            return response.json() or {}
        except ValueError:
            return {}

    def export_file(self, file_id, mime_type="application/pdf"):
        """Export a Google Docs/Sheets/Slides/Drawing file as bytes."""
        response = self._call(
            "GET",
            f"{DRIVE_API}/files/{file_id}/export",
            params={"mimeType": mime_type},
            timeout=120,
        )
        return response.content

    # -- copy / move / share -------------------------------------------------

    def copy_file(self, file_id, dest_folder_id, name=None):
        metadata = {"parents": [dest_folder_id]}
        if name:
            metadata["name"] = name
        return self._json(
            "POST",
            f"{DRIVE_API}/files/{file_id}/copy?supportsAllDrives=true",
            json=metadata,
        )

    def move_file(self, file_id, dest_folder_id):
        metadata = self.get_metadata(file_id, fields="id,parents")
        old_parents = metadata.get("parents") or []
        params = {
            "addParents": dest_folder_id,
            "removeParents": ",".join(old_parents),
            "supportsAllDrives": "true",
        }
        return self._json(
            "PATCH", f"{DRIVE_API}/files/{file_id}", params=params, json={}
        )

    def create_permission(self, file_id, perm_type="anyone", role="reader", email=None):
        """Grant a Drive permission on a file; returns the permission resource.

        ``perm_type`` is ``anyone`` (anyone with the link) or ``user`` (one
        Google account, identified by ``email``). ``role`` is ``reader`` or
        ``writer``. This is the Drive-native share: the file stays in the
        owner's Drive and access is controlled by Google, not by a copy.
        """
        if perm_type not in ("anyone", "user", "domain", "group"):
            raise GoogleDriveError("Unsupported Drive share type.")
        if role not in ("reader", "writer", "commenter"):
            raise GoogleDriveError("Unsupported Drive share role.")
        body = {"type": perm_type, "role": role}
        if perm_type == "user":
            if not email:
                raise GoogleDriveError("Enter an email address to share with.")
            body["emailAddress"] = email
            body["sendNotificationEmail"] = False
        return self._json(
            "POST",
            f"{DRIVE_API}/files/{file_id}/permissions?supportsAllDrives=true",
            json=body,
        )

    def create_reader_permission(self, file_id, email):
        data = self.create_permission(
            file_id, perm_type="user", role="reader", email=email
        )
        return data.get("id", "")

    def delete_permission(self, file_id, permission_id):
        if not permission_id:
            return
        self._call(
            "DELETE",
            f"{DRIVE_API}/files/{file_id}/permissions/{permission_id}"
            "?supportsAllDrives=true",
        )

    # -- download ------------------------------------------------------------

    def download_response(self, file_id, range_header=None):
        """Streamed GET of the file bytes (caller must close the response).
        A Range header is forwarded so PDF viewers can fetch byte ranges."""
        headers = {}
        if range_header:
            headers["Range"] = range_header
        # Retry once on a stale cached token, like _request does.
        response = self._request(
            "GET",
            f"{DRIVE_API}/files/{file_id}",
            params={"alt": "media", "supportsAllDrives": "true"},
            headers=headers,
            stream=True,
            timeout=120,
        )
        if response.status_code == 401:
            fresh = self.account.get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {fresh}"
            response = self._request(
                "GET",
                f"{DRIVE_API}/files/{file_id}",
                params={"alt": "media", "supportsAllDrives": "true"},
                headers=headers,
                stream=True,
                timeout=120,
            )
        if response.status_code == 404:
            response.close()
            raise GoogleDriveError(
                "That file is no longer in Google Drive (it may have been "
                "deleted or moved)."
            )
        if response.status_code >= 400:
            message = _google_error_message(response)
            response.close()
            raise GoogleDriveError(message)
        return response


def drive_client_for(account):
    return GoogleDriveClient(account)


def _google_error_message(response):
    try:
        payload = response.json() or {}
    except ValueError:
        payload = {}
    error = payload.get("error") or {}
    detail = error.get("message") or ""
    status = response.status_code
    if status == 404:
        return "That file is no longer in Google Drive (it may have been deleted or moved)."
    if status == 403:
        lowered = detail.lower()
        if "has not been used in project" in lowered or "accessnotconfigured" in lowered:
            return (
                "Google Drive API isn't enabled for this Google Cloud project. "
                "Enable it in Google Cloud Console → APIs & Services → Library."
            )
        if "insufficient" in lowered or "scope" in lowered:
            return (
                "Google Drive access wasn't granted. Disconnect and reconnect "
                "Google Drive, and approve the Drive permission on the consent screen."
            )
        if "storagequota" in lowered or "quota" in lowered:
            return (
                "Your Google Drive storage is full (or the upload quota was "
                "reached). Free up space in Drive or try again later."
            )
        if detail:
            return f"Google Drive refused access: {detail}"
        return (
            "Google Drive refused access to that file. It may have been "
            "unshared, or the connection needs to be renewed."
        )
    if detail:
        return f"Google Drive error: {detail}"
    return f"Google Drive request failed (HTTP {status})."


# ── StudyHub folder tree ──────────────────────────────────────────────────


def _folder_exists(client, folder_id):
    """True if the stored folder ID still points at a live Drive folder.

    A folder the user deleted (or moved out of the app's reach) is treated as
    missing so the tree is recreated instead of failing every upload with 404.
    """
    if not folder_id:
        return False
    try:
        meta = client.get_metadata(folder_id, fields="id,mimeType,trashed")
    except GoogleDriveError as exc:
        if "no longer in Google Drive" in str(exc):
            return False
        raise
    return meta.get("mimeType") == FOLDER_MIME and not meta.get("trashed")


def ensure_studyhub_tree(account):
    """Create/verify StudyHub/, My Documents/ and Shared/; cache the IDs."""
    client = drive_client_for(account)
    # Self-heal: a stored ID whose folder was deleted in Drive is cleared so
    # the folder is recreated (otherwise every upload would fail with 404).
    if account.root_folder_id and not _folder_exists(client, account.root_folder_id):
        account.root_folder_id = ""
        account.main_folder_id = ""
        account.shared_folder_id = ""
    root_id = account.root_folder_id or client.ensure_folder(STUDYHUB_ROOT_NAME)
    if account.main_folder_id and not _folder_exists(client, account.main_folder_id):
        account.main_folder_id = ""
    main_id = account.main_folder_id or client.ensure_folder(
        MAIN_FOLDER_NAME, root_id
    )
    if account.shared_folder_id and not _folder_exists(client, account.shared_folder_id):
        account.shared_folder_id = ""
    shared_id = account.shared_folder_id or client.ensure_folder(
        SHARED_FOLDER_NAME, root_id
    )
    account.root_folder_id = root_id
    account.main_folder_id = main_id
    account.shared_folder_id = shared_id
    account.save(
        update_fields=["root_folder_id", "main_folder_id", "shared_folder_id", "updated_at"]
    )
    return root_id, main_id, shared_id


def _main_folder_id(account):
    return ensure_studyhub_tree(account)[1]


def ensure_subject_folder(subject):
    account = getattr(subject.owner, "cloud_account", None)
    if account is None:
        raise GoogleDriveError("Connect Google Drive before uploading documents.")
    client = drive_client_for(account)
    if subject.google_folder_id and _folder_exists(client, subject.google_folder_id):
        return subject.google_folder_id
    subject.google_folder_id = ""
    name = sanitize_folder_name(f"{subject.name} ({subject.class_level})")
    folder_id = client.ensure_folder(name, _main_folder_id(account))
    subject.google_folder_id = folder_id
    subject.save(update_fields=["google_folder_id"])
    return folder_id


def ensure_topic_folder(topic):
    account = getattr(topic.subject.owner, "cloud_account", None)
    if account is None:
        raise GoogleDriveError("Connect Google Drive before uploading documents.")
    client = drive_client_for(account)
    if topic.google_folder_id and _folder_exists(client, topic.google_folder_id):
        return topic.google_folder_id
    topic.google_folder_id = ""
    subject_folder = ensure_subject_folder(topic.subject)
    folder_id = client.ensure_folder(
        sanitize_folder_name(topic.name), subject_folder
    )
    topic.google_folder_id = folder_id
    topic.save(update_fields=["google_folder_id"])
    return folder_id


def ensure_shared_collection_folder(share):
    """StudyHub/Shared/<sender>/<collection>/ in the RECEIVER's Drive."""
    receiver = share.shared_with
    account = getattr(receiver, "cloud_account", None)
    if account is None:
        raise GoogleDriveError(
            "The recipient hasn't connected Google Drive yet."
        )
    ensure_studyhub_tree(account)
    client = drive_client_for(account)
    try:
        sender_name = share.shared_by.profile.display_name
    except Exception:
        sender_name = share.shared_by.username
    sender_folder = client.ensure_folder(
        sanitize_folder_name(sender_name, share.shared_by.username),
        account.shared_folder_id,
    )
    collection = sanitize_folder_name(
        share.group_title or "Shared documents", "Shared documents"
    )
    return client.ensure_folder(collection, sender_folder)
