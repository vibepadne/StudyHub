"""Google Drive integration (the only cloud provider for now).

Documents live in each user's own Drive account under a ``StudyHub/`` tree::

    StudyHub/
    ├── My Documents/<Subject>/<Topic>/<files>   (the user's own library)
    └── Shared/<Sender>/<Collection>/<files>     (copies received from others)

StudyHub's database stores only references (Drive file IDs) plus the small
extracted-text index — never the document bytes. Uploads from the browser go
directly to Google via resumable-upload sessions created here, so large
files never pass through (or are capped by) the app server.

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

STUDYHUB_ROOT_NAME = "StudyHub"
MAIN_FOLDER_NAME = "My Documents"
SHARED_FOLDER_NAME = "Shared"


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

        return GoogleDriveAppConfig.objects.filter(pk=1).first()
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


def get_picker_api_key():
    config = _app_config()
    if config is not None and config.picker_api_key:
        return config.picker_api_key
    return getattr(settings, "GOOGLE_PICKER_API_KEY", "")


def google_configured():
    """True when an app-level OAuth client is available (DB config or env).

    This is the *app's* client — every user still connects their own Google
    account with it and gets their own CloudAccount/folders.
    """
    return bool(get_oauth_client_id() and get_oauth_client_secret())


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
        raise GoogleDriveError(
            "Google didn't accept the connection. Please try connecting again."
        )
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
        raise GoogleDriveError(
            "Your Google Drive connection has expired. "
            "Reconnect it from your profile."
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

    def get_metadata(self, file_id, fields="id,name,mimeType,size,parents,trashed,modifiedTime"):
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

    def upload_stream_to_folder(self, stream, size, filename, folder_id, content_type=None):
        """Server-side streaming upload (migration / relay) — bytes are never
        stored by StudyHub, they flow straight into the resumable session."""
        mime = (
            content_type
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        )
        session_uri = self.create_resumable_upload(
            {"name": filename, "parents": [folder_id]}, size=size, content_type=mime
        )
        try:
            response = requests.put(
                session_uri,
                data=stream,
                headers={"Content-Type": mime, "Content-Length": str(int(size))},
                timeout=1800,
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

    def create_reader_permission(self, file_id, email):
        data = self._json(
            "POST",
            f"{DRIVE_API}/files/{file_id}/permissions?supportsAllDrives=true",
            json={
                "type": "user",
                "role": "reader",
                "emailAddress": email,
                "sendNotificationEmail": False,
            },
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
        return (
            "Google Drive refused access to that file. It may have been "
            "unshared, or the connection needs to be renewed."
        )
    if detail:
        return f"Google Drive error: {detail}"
    return f"Google Drive request failed (HTTP {status})."


# ── StudyHub folder tree ──────────────────────────────────────────────────


def ensure_studyhub_tree(account):
    """Create/verify StudyHub/, My Documents/ and Shared/; cache the IDs."""
    client = drive_client_for(account)
    root_id = account.root_folder_id or client.ensure_folder(STUDYHUB_ROOT_NAME)
    main_id = account.main_folder_id or client.ensure_folder(
        MAIN_FOLDER_NAME, root_id
    )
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
    if account.main_folder_id:
        return account.main_folder_id
    return ensure_studyhub_tree(account)[1]


def ensure_subject_folder(subject):
    account = getattr(subject.owner, "cloud_account", None)
    if account is None:
        raise GoogleDriveError("Connect Google Drive before uploading documents.")
    if subject.google_folder_id:
        return subject.google_folder_id
    client = drive_client_for(account)
    name = sanitize_folder_name(f"{subject.name} ({subject.class_level})")
    folder_id = client.ensure_folder(name, _main_folder_id(account))
    subject.google_folder_id = folder_id
    subject.save(update_fields=["google_folder_id"])
    return folder_id


def ensure_topic_folder(topic):
    if topic.google_folder_id:
        return topic.google_folder_id
    subject_folder = ensure_subject_folder(topic.subject)
    account = getattr(topic.subject.owner, "cloud_account", None)
    if account is None:
        raise GoogleDriveError("Connect Google Drive before uploading documents.")
    client = drive_client_for(account)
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
    if not account.shared_folder_id:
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
