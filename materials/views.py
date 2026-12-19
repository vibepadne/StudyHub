import json
import logging
import mimetypes
import os
import re
import uuid

from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import RequestDataTooBig
from django.db import transaction
from django.db.models import Count, Max, Prefetch, Q
from django.conf import settings as dj_settings
from django.http import FileResponse, Http404, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from . import ai
from .converter import convert_doc_to_pdf, convert_ppt_to_pdf
from .google_drive import (
    GOOGLE_EXPORT_FORMATS,
    GOOGLE_NATIVE_KIND_NAMES,
    RESUMABLE_UPLOAD_CHUNK_BYTES,
    RESUMABLE_UPLOAD_CHUNK_UNIT,
    GoogleDriveError,
    build_authorize_url,
    drive_client_for,
    ensure_topic_folder,
    exchange_code,
    fetch_userinfo,
    google_config_source,
    google_configured,
    invalidate_access_token,
    new_oauth_state,
    revoke_refresh_token,
)
from .models import (
    EXTENSION_MAP,
    FILE_TYPE_CHOICES,
    CloudAccount,
    DriveUploadSession,
    GoogleDriveAppConfig,
    Material,
    MaterialTextIndex,
    SharedAccess,
    Subject,
    Topic,
)
from .serializers import MaterialSerializer, SubjectSerializer, TopicSerializer
from .signals import index_material
from .transfers import (
    cleanup_shared_copies,
    copy_cloud_file,
    migrate_local_materials,
    process_queued_transfers,
    queue_pending_connection_transfers,
    queue_share_for_transfer,
)
from .url_import import UrlImportError, fetch_remote_file

logger = logging.getLogger(__name__)

AI_NOT_CONFIGURED_DEFAULT = (
    "AI assistant isn't configured yet. Add GEMINI_API_KEY to the .env file "
    "and restart the server."
)


def _cloud_account_for(user):
    try:
        return user.cloud_account
    except Exception:
        return None


def _json_body(request):
    try:
        return json.loads(request.body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return {}


def _validate_cloud_filename(filename, size=None):
    """Return the lowercased extension, or raise ValueError (user-facing)."""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in EXTENSION_MAP:
        allowed = ", ".join(sorted({e.lstrip(".") for e in EXTENSION_MAP}))
        raise ValueError(f"Unsupported file type '{ext or '(none)'}'. Allowed: {allowed}.")
    if size is not None and int(size) <= 0:
        raise ValueError("The file is empty.")
    return ext


def _create_cloud_material(topic, owner, account, meta, title=""):
    """Create a cloud-backed Material from a Drive file resource (+ convert)."""
    name = meta.get("name") or ""
    ext = os.path.splitext(name)[1].lower()
    file_type = EXTENSION_MAP.get(ext, "other")
    material = Material(
        topic=topic,
        owner=owner,
        title=(title or "").strip()[:200] or os.path.splitext(name)[0] or "Untitled",
        file_type=file_type,
        storage_provider="google_drive",
        external_file_id=meta.get("id", ""),
        external_name=name,
        external_mime_type=meta.get("mimeType", ""),
        external_size=int(meta["size"]) if str(meta.get("size") or "").isdigit() else None,
        cloud_account=account,
    )
    material.save()
    if file_type == "doc":
        convert_doc_to_pdf(material)
    elif file_type == "slide":
        convert_ppt_to_pdf(material)
    return material


def _user_can_read_material(user, material):
    """Owner, or holder of an unlocked share covering this material."""
    if not user.is_authenticated:
        return False
    if material.owner_id == user.id:
        return True
    return (
        SharedAccess.objects.filter(shared_with=user)
        .filter(Q(password="") | Q(unlocked_at__isnull=False))
        .filter(
            Q(subject_id=material.topic.subject_id)
            | Q(topic_id=material.topic_id)
            | Q(material_id=material.pk)
        )
        .exists()
    )


def _delete_cloud_files(material):
    """Best-effort trash of a cloud material's Drive files (never raises)."""
    if not material.is_cloud:
        return
    account = material.cloud_account or _cloud_account_for(material.owner)
    if account is None:
        return
    client = drive_client_for(account)
    for file_id in (material.external_file_id, material.converted_external_file_id):
        if file_id:
            try:
                client.delete_file(file_id)
            except Exception:
                logger.warning("Could not delete Drive file %s", file_id, exc_info=True)


class SubjectViewSet(viewsets.ModelViewSet):
    serializer_class = SubjectSerializer

    def get_queryset(self):
        return (
            Subject.objects.filter(owner=self.request.user)
            .annotate(
                topic_count=Count("topics", distinct=True),
                material_count=Count("topics__materials", distinct=True),
            )
            .order_by("order", "class_level", "name")
        )

    def perform_create(self, serializer):
        next_order = (
            Subject.objects.filter(owner=self.request.user).aggregate(
                highest=Max("order")
            )["highest"]
            or 0
        )
        # A brand-new subject lands at the end of the owner's custom order.
        serializer.save(owner=self.request.user, order=next_order + 1)

    @action(detail=False, methods=["post"])
    def reorder(self, request):
        """Persist a full dashboard ordering of the user's subjects."""
        raw = request.data.get("order")
        if not isinstance(raw, list):
            return Response(
                {"order": ["Provide an ordered list of subject ids."]}, status=400
            )
        try:
            ids = [int(value) for value in raw]
        except (TypeError, ValueError):
            return Response(
                {"order": ["Subject ids must be whole numbers."]}, status=400
            )
        subjects = list(Subject.objects.filter(owner=request.user))
        by_id = {subject.id: subject for subject in subjects}
        if len(ids) != len(set(ids)) or set(ids) != set(by_id):
            return Response(
                {"order": ["Order must include each of your subjects exactly once."]},
                status=400,
            )
        with transaction.atomic():
            for position, subject_id in enumerate(ids):
                subject = by_id[subject_id]
                if subject.order != position:
                    subject.order = position
                    subject.save(update_fields=["order"])
        return Response({"order": ids})

    def perform_update(self, serializer):
        subject = serializer.save()
        if subject.google_folder_id:
            account = _cloud_account_for(self.request.user)
            if account is not None:
                from .google_drive import sanitize_folder_name

                try:
                    drive_client_for(account).rename_file(
                        subject.google_folder_id,
                        sanitize_folder_name(
                            f"{subject.name} ({subject.class_level})"
                        ),
                    )
                except Exception:
                    logger.warning(
                        "Could not rename Drive folder for subject %s", subject.pk,
                        exc_info=True,
                    )
        return subject

    def perform_destroy(self, instance):
        for material in Material.objects.filter(topic__subject=instance):
            _delete_cloud_files(material)
        instance.delete()

    @action(detail=True, methods=["get"])
    def access(self, request, pk=None):
        subject = get_object_or_404(Subject, pk=pk, owner=request.user)
        shares = (
            SharedAccess.objects.filter(
                Q(subject=subject) | Q(topic__subject=subject) | Q(material__topic__subject=subject)
            )
            .select_related("shared_with", "shared_with__profile")
            .order_by("-created_at")
        )
        data = []
        for share in shares:
            try:
                profile = share.shared_with.profile
            except Exception:
                profile = None
            # Current shares are material-level (documents are shared, not
            # subject/topic names), so derive kind/topic from whichever FK
            # is set — dereferencing share.topic for a material share used
            # to crash this endpoint (topic is None).
            if share.subject_id:
                kind, topic_name, material_title = "subject", "", ""
            elif share.topic_id:
                kind, topic_name, material_title = "topic", share.topic.name, ""
            else:
                kind = "material"
                topic_name = share.material.topic.name if share.material else ""
                material_title = share.material.title if share.material else ""
            data.append(
                {
                    "share_id": share.pk,
                    "user_id": share.shared_with_id,
                    "username": share.shared_with.username,
                    "full_name": profile.full_name if profile else "",
                    "avatar": profile.avatar.url if profile and profile.avatar else "",
                    "kind": kind,
                    "topic_name": topic_name,
                    "material_title": material_title,
                    "has_password": bool(share.password),
                    "shared_at": share.created_at.strftime("%b %d, %Y"),
                }
            )
        return Response(data)


class TopicViewSet(viewsets.ModelViewSet):
    serializer_class = TopicSerializer

    def get_queryset(self):
        return Topic.objects.filter(subject__owner=self.request.user).annotate(
            material_count=Count("materials")
        )

    def perform_create(self, serializer):
        subject = serializer.validated_data["subject"]
        if subject.owner != self.request.user:
            raise PermissionError("Not your subject.")
        order = Topic.objects.filter(subject=subject).count()
        serializer.save(order=order)

    def perform_update(self, serializer):
        new_subject = serializer.validated_data.get("subject")
        if new_subject is not None and new_subject.owner != self.request.user:
            raise PermissionDenied("Not your subject.")
        topic = serializer.save()
        if topic.google_folder_id:
            account = _cloud_account_for(self.request.user)
            if account is not None:
                from .google_drive import sanitize_folder_name

                try:
                    drive_client_for(account).rename_file(
                        topic.google_folder_id,
                        sanitize_folder_name(topic.name),
                    )
                except Exception:
                    logger.warning(
                        "Could not rename Drive folder for topic %s", topic.pk,
                        exc_info=True,
                    )
        return topic

    def perform_destroy(self, instance):
        for material in instance.materials.all():
            _delete_cloud_files(material)
        instance.delete()


class MaterialViewSet(viewsets.ModelViewSet):
    serializer_class = MaterialSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        qs = Material.objects.filter(owner=self.request.user).select_related(
            "topic", "topic__subject"
        )
        topic_id = self.request.query_params.get("topic")
        if topic_id:
            qs = qs.filter(topic_id=topic_id)
        return qs

    def perform_create(self, serializer):
        # Cloud-only storage: an API file upload is *relayed* straight into
        # the user's Google Drive topic folder and never stored locally.
        # (The dashboard uploads small files this way and slices larger files
        # into server-relayed chunks below Vercel's request-body cap.)
        from rest_framework.exceptions import ValidationError

        topic = serializer.validated_data["topic"]
        if topic.subject.owner != self.request.user:
            raise PermissionDenied("Not your topic.")
        file = serializer.validated_data.get("file")
        if file is None:
            raise ValidationError(
                {"file": ["Connect Google Drive and upload from there — "
                          "documents are stored in your Drive, not on the server."]}
            )
        account = _cloud_account_for(self.request.user)
        if account is None:
            raise ValidationError(
                {"file": ["Connect Google Drive first (Profile → Google Drive), "
                          "then upload — your documents live in your Drive."]}
            )
        title = serializer.validated_data.get("title") or os.path.splitext(file.name)[0]
        folder_id = ensure_topic_folder(topic)
        data = file.read()
        meta = drive_client_for(account).upload_bytes_to_folder(
            data,
            os.path.basename(file.name),
            folder_id,
            content_type=getattr(file, "content_type", None)
            or mimetypes.guess_type(file.name)[0],
        )
        instance = _create_cloud_material(topic, self.request.user, account, meta, title=title)
        serializer.instance = instance

    def perform_update(self, serializer):
        instance = serializer.instance
        new_topic = serializer.validated_data.get("topic", instance.topic)
        if new_topic.subject.owner_id != self.request.user.id:
            raise PermissionDenied("Not your topic.")
        moving = new_topic.pk != instance.topic_id
        if moving and new_topic.subject_id != instance.topic.subject_id:
            raise ValidationError(
                {
                    "topic": [
                        "Documents can only be moved to another topic in the same subject."
                    ]
                }
            )
        if moving and instance.is_cloud:
            # Keep the Drive folder in sync with the new topic. If Drive
            # refuses the move, leave the database unchanged so the UI's
            # rollback matches what was actually stored.
            account = instance.cloud_account or _cloud_account_for(instance.owner)
            if account is None:
                raise ValidationError(
                    {
                        "topic": [
                            "Connect Google Drive before moving this document."
                        ]
                    }
                )
            try:
                destination_folder = ensure_topic_folder(new_topic)
                client = drive_client_for(account)
                file_ids = [
                    file_id
                    for file_id in (
                        instance.external_file_id,
                        instance.converted_external_file_id,
                    )
                    if file_id
                ]
                moved = []
                try:
                    for file_id in file_ids:
                        client.move_file(file_id, destination_folder)
                        moved.append(file_id)
                except Exception:
                    old_folder = instance.topic.google_folder_id
                    if old_folder:
                        for file_id in moved:
                            try:
                                client.move_file(file_id, old_folder)
                            except Exception:
                                logger.warning(
                                    "Could not roll back Drive move for material %s",
                                    instance.pk,
                                    exc_info=True,
                                )
                    raise
            except GoogleDriveError as exc:
                raise ValidationError({"topic": [str(exc)]})
            except ValidationError:
                raise
            except Exception:
                logger.warning(
                    "Could not move Drive files for material %s", instance.pk,
                    exc_info=True,
                )
                raise ValidationError(
                    {
                        "topic": [
                            "Could not move this document in Google Drive. Try again."
                        ]
                    }
                )
        if moving:
            highest = Material.objects.filter(topic=new_topic).aggregate(
                highest=Max("order")
            )["highest"]
            # A document moved to another topic appends to the end there.
            serializer.save(order=0 if highest is None else highest + 1)
        else:
            serializer.save()

    def perform_destroy(self, instance):
        _delete_cloud_files(instance)
        instance.delete()

    @action(detail=False, methods=["post"])
    def reorder(self, request):
        """Persist the document order inside one topic of the user's subject."""
        raw_topic = request.data.get("topic")
        if not str(raw_topic or "").isdigit():
            return Response(
                {"topic": ["Choose a topic to reorder."]}, status=400
            )
        raw = request.data.get("order")
        if not isinstance(raw, list):
            return Response(
                {"order": ["Provide an ordered list of document ids."]},
                status=400,
            )
        try:
            ids = [int(value) for value in raw]
        except (TypeError, ValueError):
            return Response(
                {"order": ["Document ids must be whole numbers."]}, status=400
            )
        topic = Topic.objects.filter(
            pk=int(raw_topic), subject__owner=request.user
        ).first()
        if topic is None:
            return Response({"topic": ["Topic not found."]}, status=404)
        materials = list(
            Material.objects.filter(topic=topic, owner=request.user)
        )
        by_id = {material.id: material for material in materials}
        if len(ids) != len(set(ids)) or set(ids) != set(by_id):
            return Response(
                {
                    "order": [
                        "Order must include each document in this topic exactly once."
                    ]
                },
                status=400,
            )
        with transaction.atomic():
            for position, material_id in enumerate(ids):
                material = by_id[material_id]
                if material.order != position:
                    material.order = position
                    material.save(update_fields=["order"])
        return Response({"topic": topic.id, "order": ids})

    @action(detail=False, methods=["get"])
    def types(self, request):
        return Response([{"value": v, "label": l} for v, l in FILE_TYPE_CHOICES])

    @action(detail=False, methods=["post"], url_path="from-url")
    def from_url(self, request):
        """Import a document from an http(s) link into one of my topics.

        The server downloads the file (see url_import for the SSRF/size/
        type protections), then forwards the bytes straight into the user's
        Google Drive topic folder — nothing is stored on this server.
        """
        from django.conf import settings

        url = str(request.data.get("url") or "").strip()
        if not url:
            return Response({"url": ["Paste a link first."]}, status=400)
        raw_topic = request.data.get("topic")
        if not str(raw_topic or "").isdigit():
            return Response({"topic": ["Choose a topic to import into."]}, status=400)
        topic = get_object_or_404(
            Topic.objects.select_related("subject"),
            pk=int(raw_topic),
            subject__owner=request.user,
        )
        account = _cloud_account_for(request.user)
        if account is None:
            return Response(
                {"url": ["Connect Google Drive first (Profile → Google Drive) — "
                         "imported documents are stored in your Drive."]},
                status=400,
            )
        title = str(request.data.get("title") or "").strip()[:200]
        limit = getattr(settings, "MAX_UPLOAD_BYTES", 50 * 1024 * 1024)
        try:
            filename, data, content_type = fetch_remote_file(url, max_bytes=limit)
        except UrlImportError as exc:
            logger.info("URL import rejected for %s: %s", request.user.pk, exc)
            return Response({"url": [str(exc)]}, status=400)

        try:
            folder_id = ensure_topic_folder(topic)
            meta = drive_client_for(account).upload_bytes_to_folder(
                data, filename, folder_id, content_type=content_type or None
            )
        except GoogleDriveError as exc:
            return Response({"url": [str(exc)]}, status=502)
        material = _create_cloud_material(topic, request.user, account, meta, title=title)
        return Response(MaterialSerializer(material).data, status=201)


# ── Google Drive ──────────────────────────────────────────────────────────


def _safe_next_url(value, default):
    value = str(value or "")
    if value.startswith("/") and not value.startswith("//"):
        return value
    return default


def _referer_path(request):
    """Same-origin path+query from the Referer header, else empty string."""
    from urllib.parse import urlsplit

    referer = request.headers.get("Referer", "")
    if not referer:
        return ""
    parts = urlsplit(referer)
    if parts.netloc and parts.netloc != request.get_host():
        return ""
    path = parts.path or ""
    if parts.query:
        path = f"{path}?{parts.query}"
    if not path.startswith("/") or path.startswith("//"):
        return ""
    return path


def _link_google_account(user, tokens, userinfo):
    """Store Google tokens on the user's CloudAccount (creating it if needed).

    Raises GoogleDriveError when Google granted no refresh token and none is
    already stored — without one Drive access dies within the hour.
    """
    sub = str(userinfo.get("sub") or "")
    if sub:
        other = (
            CloudAccount.objects.filter(provider_account_id=sub)
            .exclude(user=user)
            .select_related("user")
            .first()
        )
        if other is not None:
            raise GoogleDriveError(
                "That Google account is already connected to another StudyHub "
                f"account (@{other.user.username}). Use a different Google "
                "account, or sign in with that one."
            )
    account, _created = CloudAccount.objects.get_or_create(
        user=user,
        defaults={
            "provider_email": userinfo.get("email", ""),
            "provider_account_id": userinfo.get("sub", ""),
            "scopes": tokens.get("scope", ""),
        },
    )
    if userinfo.get("email"):
        account.provider_email = userinfo["email"]
    if userinfo.get("sub"):
        account.provider_account_id = userinfo["sub"]
    if tokens.get("scope"):
        account.scopes = tokens["scope"]
    if tokens.get("refresh_token"):
        account.set_refresh_token(tokens["refresh_token"])
    elif not account.get_refresh_token():
        account.save()
        raise GoogleDriveError(
            "Google didn't grant ongoing access. Disconnect and connect/sign "
            "in again so StudyHub can keep your Drive folders in sync."
        )
    account.save()
    invalidate_access_token(account)
    return account


def _ensure_drive_folders(account):
    """Create/verify the StudyHub folder tree; returns True on success."""
    try:
        from .google_drive import ensure_studyhub_tree

        ensure_studyhub_tree(account)
        return True
    except Exception:
        logger.warning("Could not create Drive folders", exc_info=True)
        return False


def _unique_username_from_email(email):
    base = re.sub(r"[^a-z0-9._-]", "", (email or "").split("@")[0].lower()).strip("._-")
    base = (base or "user")[:140]
    candidate = base
    counter = 1
    while User.objects.filter(username__iexact=candidate).exists():
        suffix = f"_{counter}"
        candidate = f"{base[:140 - len(suffix)]}{suffix}"
        counter += 1
    return candidate


def _resolve_google_login_user(userinfo):
    """Map verified Google userinfo to a StudyHub user, creating one if needed.

    Returns (user, created). Raises GoogleDriveError with a user-safe message
    when the identity can't be trusted/matched.
    """
    sub = str(userinfo.get("sub") or "").strip()
    email = str(userinfo.get("email") or "").strip()
    if not sub:
        raise GoogleDriveError("Google didn't return a usable identity. Try again.")
    linked = (
        CloudAccount.objects.filter(provider_account_id=sub)
        .select_related("user")
        .first()
    )
    if linked is not None:
        if not linked.user.is_active:
            raise GoogleDriveError("That account is disabled. Contact the site admin.")
        return linked.user, False
    if not email or userinfo.get("email_verified") not in (True, "true", "True"):
        raise GoogleDriveError(
            "Google didn't verify this email address, so we can't sign you in "
            "with it. Use the account you normally sign in with Google, or "
            "log in with a password."
        )
    matches = list(User.objects.filter(email__iexact=email))
    if len(matches) > 1:
        raise GoogleDriveError(
            "More than one StudyHub account uses this email. Log in with a "
            "password, then connect Google from your profile."
        )
    if matches:
        user = matches[0]
        if not user.is_active:
            raise GoogleDriveError("That account is disabled. Contact the site admin.")
        return user, False
    user = User.objects.create_user(
        username=_unique_username_from_email(email),
        email=email,
        password=None,
    )
    return user, True


@login_required
def google_setup(request):
    """Staff-only page to set the deployment's Google OAuth client.

    One app-level OAuth client serves everybody — each user then connects
    their OWN Google account with it. Stored in the DB (secret encrypted)
    so production doesn't need env changes + redeploys; env vars remain a
    fallback when no DB config is saved.
    """
    from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

    if not request.user.is_staff:
        raise DjangoPermissionDenied("Only site admins can configure Google Drive.")
    config = GoogleDriveAppConfig.get_solo()
    redirect_uri = request.build_absolute_uri(reverse("google-callback"))
    if request.method == "POST":
        config.client_id = str(request.POST.get("client_id") or "").strip()
        secret = str(request.POST.get("client_secret") or "").strip()
        if secret:
            config.set_client_secret(secret)
        config.picker_api_key = str(request.POST.get("picker_api_key") or "").strip()
        config.picker_app_id = str(request.POST.get("picker_app_id") or "").strip()
        config.save()
        # Cached access tokens were minted under the old client — drop them.
        for account in CloudAccount.objects.all():
            invalidate_access_token(account)
        messages.success(
            request,
            "Google Drive configuration saved. Users can now connect their "
            "own Google accounts from Profile → Google Drive. (If the client "
            "changed, already-connected users may need to disconnect and "
            "reconnect once.)",
        )
        return redirect("google-setup")
    from .google_drive import picker_config_issues

    return render(
        request,
        "materials/google_setup.html",
        {
            "config": config,
            "has_secret": bool(config.client_secret_encrypted),
            "redirect_uri": redirect_uri,
            "configured": google_configured(),
            "config_source": google_config_source(),
            "picker_issues": picker_config_issues(),
        },
    )


GOOGLE_DRIVE_NOT_CONFIGURED = (
    "Google Drive isn't configured on this server yet — an admin can add the "
    "credentials at /integrations/google/setup/ (or set GOOGLE_DRIVE_CLIENT_ID "
    "/ GOOGLE_DRIVE_CLIENT_SECRET in .env; see docs/google-drive-setup.md), "
    "then try again."
)


def _start_google_oauth(request, flow, next_url):
    """Remember the flow + CSRF state, then send the user to Google.

    Both flows share ONE redirect URI (/integrations/google/callback/) so the
    Google Cloud OAuth client needs only a single authorized URI.
    """
    state = new_oauth_state()
    request.session["google_oauth"] = {
        "state": state,
        "flow": flow,
        "next": next_url,
    }
    redirect_uri = request.build_absolute_uri(reverse("google-callback"))
    return redirect(build_authorize_url(state, redirect_uri))


def _pop_google_oauth(request):
    data = request.session.pop("google_oauth", None)
    if isinstance(data, dict):
        return data
    # Sessions started before the two flows were unified.
    state = request.session.pop("google_oauth_state", None)
    if state:
        return {
            "state": state,
            "flow": "connect",
            "next": request.session.pop("google_oauth_next", ""),
        }
    state = request.session.pop("google_login_state", None)
    if state:
        return {
            "state": state,
            "flow": "login",
            "next": request.session.pop("google_login_next", ""),
        }
    return {}


@login_required
def google_connect(request):
    if not google_configured():
        messages.error(request, GOOGLE_DRIVE_NOT_CONFIGURED)
        return redirect("profile")
    next_url = _safe_next_url(request.GET.get("next"), reverse("profile"))
    return _start_google_oauth(request, "connect", next_url)


def google_login(request):
    """Log in (or sign up) with Google — which also connects their Drive.

    One OAuth consent grants both sign-in identity (openid/email/profile)
    and Drive access (drive.file, offline refresh token), so a Google user
    never needs the separate Profile → Connect step.
    """
    if request.user.is_authenticated:
        return redirect("dashboard")
    if not google_configured():
        messages.error(request, GOOGLE_DRIVE_NOT_CONFIGURED)
        return redirect("login")
    next_url = _safe_next_url(request.GET.get("next"), reverse("dashboard"))
    return _start_google_oauth(request, "login", next_url)


def google_callback(request):
    """Single OAuth callback for both the connect and login flows."""
    oauth = _pop_google_oauth(request)
    url_name = request.resolver_match.url_name if request.resolver_match else ""
    flow = oauth.get("flow") or ("login" if url_name == "google-login-callback" else "connect")
    fallback = "login" if flow == "login" else "profile"
    expected_state = oauth.get("state")
    # CSRF defence (Google OAuth spec): the state returned by Google must
    # match the random value bound to this browser session when the flow
    # started. A missing session state is a failure too — never proceed
    # without it, or any site could initiate a callback as this user.
    if not expected_state or request.GET.get("state") != expected_state:
        messages.error(request, "Google sign-in failed. Please try again.")
        return redirect(fallback)
    code = request.GET.get("code") or ""
    if not code:
        messages.error(
            request,
            "Google sign-in was cancelled."
            if flow == "login"
            else "Google connection was cancelled.",
        )
        return redirect(fallback)
    redirect_uri = request.build_absolute_uri(reverse("google-callback"))
    try:
        tokens = exchange_code(code, redirect_uri)
    except GoogleDriveError as exc:
        messages.error(request, str(exc))
        return redirect(fallback)
    if not tokens.get("access_token"):
        messages.error(request, "Google didn't return an access token. Try again.")
        return redirect(fallback)
    userinfo = fetch_userinfo(tokens["access_token"]) or {}
    if flow == "login":
        return _finish_google_login(request, tokens, userinfo, oauth.get("next"))
    return _finish_google_connect(request, tokens, userinfo, oauth.get("next"))


def _finish_google_connect(request, tokens, userinfo, next_url):
    if not request.user.is_authenticated:
        messages.error(request, "Log in first, then connect Google Drive.")
        return redirect("login")
    try:
        account = _link_google_account(request.user, tokens, userinfo)
    except GoogleDriveError as exc:
        messages.error(request, str(exc))
        return redirect("profile")
    # Create/verify StudyHub/My Documents + StudyHub/Shared in their Drive.
    if not _ensure_drive_folders(account):
        messages.warning(
            request,
            "Connected, but your StudyHub folders couldn't be created yet — "
            "they will be created automatically on your next upload.",
        )
    else:
        messages.success(
            request,
            f"Google Drive connected as {account.provider_email or 'your account'}. "
            "Your documents will live in the StudyHub folder there.",
        )
    # Anything shared with this user while they were unconnected can go now.
    queue_pending_connection_transfers(request.user)
    return redirect(_safe_next_url(next_url, reverse("profile")))


def _finish_google_login(request, tokens, userinfo, next_url):
    try:
        user, _created = _resolve_google_login_user(userinfo)
    except GoogleDriveError as exc:
        messages.error(request, str(exc))
        return redirect("login")
    if request.user.is_authenticated and request.user.pk != user.pk:
        messages.error(
            request,
            f"You're already signed in as {request.user.username}. Log out "
            "first to switch accounts.",
        )
        return redirect("dashboard")

    auth_login(request, user)
    # The same consent connected this person's Google Drive: store the
    # refresh token and create their StudyHub folders.
    try:
        account = _link_google_account(user, tokens, userinfo)
    except GoogleDriveError as exc:
        messages.warning(
            request,
            f"You're signed in, but Google Drive couldn't be connected "
            f"({exc}) You can connect it later from Profile → Google Drive.",
        )
    else:
        if _ensure_drive_folders(account):
            messages.success(
                request,
                "Signed in with Google — your Drive is connected. Your "
                "documents will live in the StudyHub folder in your Drive.",
            )
        else:
            messages.success(
                request,
                "Signed in with Google — your Drive folders will be created "
                "automatically on your first upload.",
            )
        queue_pending_connection_transfers(user)
    return redirect(_safe_next_url(next_url, reverse("dashboard")))


@login_required
@require_POST
def google_disconnect(request):
    account = _cloud_account_for(request.user)
    if account is not None:
        revoke_refresh_token(account.get_refresh_token())
        invalidate_access_token(account)
        account.delete()
    if request.headers.get("X-Requested-With") == "fetch":
        return JsonResponse({"ok": True})
    messages.success(
        request,
        "Google Drive disconnected. Files already in your Drive are untouched; "
        "StudyHub can no longer access them.",
    )
    return redirect("profile")


@login_required
@require_POST
def google_migrate(request):
    try:
        migrated, failed = migrate_local_materials(request.user)
    except GoogleDriveError as exc:
        messages.error(request, str(exc))
        return redirect("profile")
    if migrated:
        messages.success(
            request, f"Moved {migrated} document(s) into your Google Drive."
        )
    if failed:
        messages.error(
            request, f"{failed} document(s) couldn't be moved — they are still "
            "kept safely and you can try again."
        )
    if not migrated and not failed:
        messages.info(request, "All your documents are already in Google Drive.")
    return redirect("profile")


@login_required
@require_POST
def google_upload_session(request):
    """Legacy endpoint: start a direct-to-Google resumable upload session."""
    data = _json_body(request)
    raw_topic = data.get("topic_id") or data.get("topic")
    if not str(raw_topic or "").isdigit():
        return JsonResponse({"error": "Choose a topic first."}, status=400)
    topic = get_object_or_404(
        Topic.objects.select_related("subject"),
        pk=int(raw_topic),
        subject__owner=request.user,
    )
    account = _cloud_account_for(request.user)
    if account is None:
        return JsonResponse(
            {"error": "Connect Google Drive first (Profile → Google Drive)."},
            status=400,
        )
    filename = os.path.basename(
        str(data.get("filename") or "").replace("\\", "/").strip()
    )
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    try:
        _validate_cloud_filename(filename, size=size)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        folder_id = ensure_topic_folder(topic)
        session_uri = drive_client_for(account).create_resumable_upload(
            {"name": filename, "parents": [folder_id]},
            size=size,
            content_type=str(data.get("mime_type") or "")
            or mimetypes.guess_type(filename)[0],
        )
    except GoogleDriveError as exc:
        logger.warning("Could not start Drive upload for topic %s: %s", topic.pk, exc)
        return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"upload_url": session_uri, "folder_id": folder_id})


@login_required
@require_POST
def google_upload_chunked_start(request):
    """Start a chunked upload that the server relays to Google Drive."""
    data = _json_body(request)
    raw_topic = data.get("topic_id") or data.get("topic")
    if not str(raw_topic or "").isdigit():
        return JsonResponse({"error": "Choose a topic first."}, status=400)
    topic = get_object_or_404(
        Topic.objects.select_related("subject"),
        pk=int(raw_topic),
        subject__owner=request.user,
    )
    account = _cloud_account_for(request.user)
    if account is None:
        return JsonResponse(
            {"error": "Connect Google Drive first (Profile → Google Drive)."},
            status=400,
        )
    filename = os.path.basename(
        str(data.get("filename") or "").replace("\\", "/").strip()
    )
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    try:
        _validate_cloud_filename(filename, size=size)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        folder_id = ensure_topic_folder(topic)
    except GoogleDriveError as exc:
        logger.warning("Could not prepare Drive folder for topic %s: %s", topic.pk, exc)
        return JsonResponse({"error": str(exc)}, status=502)
    mime_type = (
        str(data.get("mime_type") or "").strip()
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )
    try:
        session_uri = drive_client_for(account).create_resumable_upload(
            {"name": filename, "parents": [folder_id]},
            size=size,
            content_type=mime_type,
        )
    except GoogleDriveError as exc:
        logger.warning("Could not start Drive upload for topic %s: %s", topic.pk, exc)
        return JsonResponse({"error": str(exc)}, status=502)
    session = DriveUploadSession(
        user=request.user,
        topic=topic,
        cloud_account=account,
        filename=filename,
        mime_type=mime_type,
        size=size,
        folder_id=folder_id,
    )
    session.set_upload_uri(session_uri)
    session.save()
    return JsonResponse(
        {
            "session_id": session.pk,
            "next_offset": 0,
            "chunk_size": RESUMABLE_UPLOAD_CHUNK_BYTES,
            "size": size,
        }
    )


@login_required
@require_POST
def google_upload_chunk(request, session_id):
    """Relay one browser-supplied byte range to Google's resumable session."""
    session = get_object_or_404(
        DriveUploadSession.objects.select_related("cloud_account"),
        pk=session_id,
        user=request.user,
    )
    if session.file_id:
        return JsonResponse(
            {
                "done": True,
                "file_id": session.file_id,
                "next_offset": session.size,
            }
        )
    if session.completed_at:
        return JsonResponse(
            {"error": "This upload has already finished."}, status=409
        )
    try:
        offset = int(request.GET.get("offset") or 0)
    except (TypeError, ValueError):
        offset = -1
    if offset < 0:
        return JsonResponse({"error": "Invalid upload offset."}, status=400)
    if offset != session.next_offset:
        # A previous response may have been lost, or another tab advanced the
        # session. Tell the client where Google actually is instead of
        # forwarding a misaligned chunk.
        return JsonResponse(
            {
                "done": False,
                "file_id": "",
                "next_offset": session.next_offset,
                "size": session.size,
            }
        )
    raw_length = request.META.get("CONTENT_LENGTH")
    try:
        content_length = int(raw_length) if raw_length not in (None, "") else None
    except (TypeError, ValueError):
        content_length = None
    if content_length is not None and content_length <= 0:
        return JsonResponse({"error": "The upload chunk is empty."}, status=400)
    if content_length is not None and content_length > RESUMABLE_UPLOAD_CHUNK_BYTES:
        return JsonResponse(
            {
                "error": "The upload chunk is too large. Start the upload again "
                "from the dashboard."
            },
            status=413,
        )
    try:
        chunk = request.body
    except RequestDataTooBig:
        return JsonResponse(
            {
                "error": "The upload chunk is too large. Start the upload again "
                "from the dashboard."
            },
            status=413,
        )
    if not chunk:
        return JsonResponse({"error": "The upload chunk is empty."}, status=400)
    if len(chunk) > RESUMABLE_UPLOAD_CHUNK_BYTES:
        return JsonResponse(
            {
                "error": "The upload chunk is too large. Start the upload again "
                "from the dashboard."
            },
            status=413,
        )
    if content_length is not None and len(chunk) != content_length:
        return JsonResponse({"error": "The upload chunk was incomplete."}, status=400)
    final_offset = offset + len(chunk)
    if final_offset > session.size:
        return JsonResponse(
            {"error": "The upload is longer than the declared file size."},
            status=400,
        )
    if (
        final_offset < session.size
        and len(chunk) % RESUMABLE_UPLOAD_CHUNK_UNIT != 0
    ):
        return JsonResponse(
            {"error": "Upload chunk must be a multiple of 256 KiB."}, status=400
        )
    upload_uri = session.get_upload_uri()
    if not upload_uri:
        return JsonResponse(
            {"error": "This upload session expired. Start the upload again."},
            status=400,
        )
    try:
        result = drive_client_for(session.cloud_account).upload_chunk(
            upload_uri,
            chunk,
            offset,
            session.size,
            session.mime_type,
        )
    except GoogleDriveError as exc:
        logger.warning(
            "Could not relay Drive upload chunk for topic %s: %s",
            session.topic_id,
            exc,
        )
        return JsonResponse({"error": str(exc)}, status=502)
    try:
        next_offset = int(result.get("next_offset") or 0)
    except (TypeError, ValueError):
        next_offset = session.next_offset
    # Google's committed offset only moves forward; ignore a malformed/missing
    # Range header rather than rewinding the session to byte zero.
    next_offset = max(session.next_offset, min(next_offset, session.size))
    update_fields = ["next_offset"]
    if result.get("done"):
        metadata = result.get("metadata") or {}
        file_id = str(metadata.get("id") or "")
        if not file_id:
            return JsonResponse(
                {"error": "Google Drive didn't confirm the uploaded file."},
                status=502,
            )
        session.file_id = file_id
        session.next_offset = session.size
        session.completed_at = timezone.now()
        update_fields.extend(["file_id", "next_offset", "completed_at"])
        session.save(update_fields=update_fields)
        return JsonResponse(
            {
                "done": True,
                "file_id": file_id,
                "next_offset": session.size,
            }
        )
    session.next_offset = next_offset
    session.save(update_fields=update_fields)
    return JsonResponse(
        {
            "done": False,
            "file_id": "",
            "next_offset": session.next_offset,
            "size": session.size,
        }
    )


@login_required
@require_POST
def google_upload_complete(request):
    """Verify a finished direct upload and register it as a Material."""
    data = _json_body(request)
    raw_topic = data.get("topic_id") or data.get("topic")
    file_id = str(data.get("file_id") or "").strip()
    if not str(raw_topic or "").isdigit() or not file_id:
        return JsonResponse(
            {"error": "Missing topic or uploaded file."}, status=400
        )
    topic = get_object_or_404(
        Topic.objects.select_related("subject"),
        pk=int(raw_topic),
        subject__owner=request.user,
    )
    account = _cloud_account_for(request.user)
    if account is None:
        return JsonResponse(
            {"error": "Connect Google Drive first (Profile → Google Drive)."},
            status=400,
        )
    client = drive_client_for(account)
    try:
        folder_id = ensure_topic_folder(topic)
        meta = client.get_metadata(file_id)
        mime = meta.get("mimeType", "")
        if mime.startswith("application/vnd.google-apps."):
            return JsonResponse(
                {"error": "Google Docs native files aren't supported yet — "
                          "download it as .docx/.pdf first, then upload."},
                status=400,
            )
        _validate_cloud_filename(meta.get("name", ""), size=meta.get("size") or 1)
        if meta.get("trashed"):
            return JsonResponse(
                {"error": "That file is in your Drive trash. Restore it or upload it again."},
                status=400,
            )
        # The resumable session created this file inside the topic folder.
        # Anything else — a file from elsewhere in Drive, or one already
        # registered as another document — is rejected instead of being
        # moved/adopted: the client may only register the file this app
        # just uploaded for it, never an arbitrary Drive file ID.
        if folder_id not in (meta.get("parents") or []):
            return JsonResponse(
                {"error": "That file isn't in this topic's Drive folder. "
                          "Upload it from here instead."},
                status=400,
            )
        if Material.objects.filter(external_file_id=file_id).exists():
            return JsonResponse(
                {"error": "That file is already in your library."}, status=400
            )
    except GoogleDriveError as exc:
        logger.warning("Could not complete Drive upload for topic %s: %s", topic.pk, exc)
        return JsonResponse({"error": str(exc)}, status=502)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    material = _create_cloud_material(
        topic, request.user, account, meta, title=str(data.get("title") or "")
    )
    return JsonResponse(MaterialSerializer(material).data, status=201)


@login_required
@require_POST
def google_picker_token(request):
    """Mint a short-lived Drive access token for the Google Picker.

    The Drive account is already connected through the server-side OAuth
    flow, so the browser does not need to run Google Identity Services again
    (which can hang on accounts.google.com/gsi/transform). The token has only
    the ``drive.file`` scope and is returned only to the signed-in owner with
    caching disabled.
    """
    account = _cloud_account_for(request.user)
    if account is None:
        return JsonResponse(
            {"error": "Connect Google Drive first (Profile -> Google Drive)."},
            status=400,
        )
    try:
        access_token = account.get_access_token()
    except GoogleDriveError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    if not access_token:
        return JsonResponse(
            {
                "error": "Couldn't get a Google Drive token. Reconnect Google "
                "Drive from your profile and try again."
            },
            status=502,
        )
    response = JsonResponse({"access_token": access_token})
    response["Cache-Control"] = "no-store"
    return response


@login_required
@require_POST
def google_import(request):
    """Import files the user picked in the Google Picker into a topic."""
    data = _json_body(request)
    raw_topic = data.get("topic_id") or data.get("topic")
    if not str(raw_topic or "").isdigit():
        return JsonResponse({"error": "Choose a topic first."}, status=400)
    topic = get_object_or_404(
        Topic.objects.select_related("subject"),
        pk=int(raw_topic),
        subject__owner=request.user,
    )
    account = _cloud_account_for(request.user)
    if account is None:
        return JsonResponse(
            {"error": "Connect Google Drive first (Profile → Google Drive)."},
            status=400,
        )
    file_ids = data.get("file_ids") or ([data["file_id"]] if data.get("file_id") else [])
    file_ids = [str(f).strip() for f in file_ids if str(f).strip()]
    if not file_ids:
        return JsonResponse({"error": "No files selected."}, status=400)
    try:
        folder_id = ensure_topic_folder(topic)
    except GoogleDriveError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    client = drive_client_for(account)
    created, errors = [], []
    for file_id in file_ids[:20]:
        title = str(data.get("title") or "") if len(file_ids) == 1 else ""
        try:
            meta = client.get_metadata(file_id)
            if (
                meta.get("mimeType") == "application/vnd.google-apps.shortcut"
                and (meta.get("shortcutDetails") or {}).get("targetId")
            ):
                # Resolve Drive shortcuts to the file they point at.
                file_id = meta["shortcutDetails"]["targetId"]
                meta = client.get_metadata(file_id)
            mime = meta.get("mimeType", "")
            name = meta.get("name") or file_id
            if meta.get("trashed"):
                errors.append(
                    f'"{name}" is in your Google Drive trash. Restore it or '
                    "pick another file."
                )
                continue
            if mime in GOOGLE_EXPORT_FORMATS:
                # Google Docs/Sheets/Slides/Drawings have no binary bytes to
                # copy; export them to PDF and store that in the topic folder.
                export_mime, extension = GOOGLE_EXPORT_FORMATS[mime]
                base_name = (str(name).strip() or "document")[:240].strip() or "document"
                export_name = (
                    base_name
                    if base_name.lower().endswith(extension)
                    else f"{base_name}{extension}"
                )
                _validate_cloud_filename(export_name)
                exported = client.export_file(file_id, export_mime)
                if not exported:
                    raise GoogleDriveError(
                        f"Google Drive exported an empty PDF for \"{name}\"."
                    )
                copied = client.upload_bytes_to_folder(
                    exported, export_name, folder_id, content_type=export_mime
                )
                material = _create_cloud_material(
                    topic, request.user, account, copied, title=title
                )
                created.append(MaterialSerializer(material).data)
                continue
            if mime.startswith("application/vnd.google-apps."):
                kind = GOOGLE_NATIVE_KIND_NAMES.get(
                    mime, "Google Workspace"
                )
                errors.append(
                    f"\"{name}\" is a {kind} file, which can't be imported "
                    "directly. Export it as PDF or DOCX in Drive, then import "
                    "that file."
                )
                continue
            _validate_cloud_filename(name, size=meta.get("size") or 1)
            copied = copy_cloud_file(
                account, file_id, account, folder_id, name
            )
            material = _create_cloud_material(
                topic, request.user, account, copied, title=title
            )
            created.append(MaterialSerializer(material).data)
        except GoogleDriveError as exc:
            errors.append(str(exc))
        except ValueError as exc:
            errors.append(str(exc))
    return JsonResponse(
        {"created": created, "errors": errors},
        status=201 if created else 400,
    )


@login_required
@require_POST
def material_drive_share(request, material_id):
    """Share one of my Drive-stored documents natively in Google Drive.

    ``anyone`` grants an anyone-with-the-link permission (tracked on the
    Material so it can be revoked and its webViewLink shown); otherwise a
    single Google account (``email``) gets ``role`` access. The file itself
    never leaves the owner's Drive — Google enforces the permission.
    """
    material = get_object_or_404(
        Material.objects.select_related("cloud_account", "owner"),
        pk=material_id,
        owner=request.user,
    )
    back = _safe_next_url(
        request.POST.get("next") or _referer_path(request),
        reverse("subject-viewer", args=[material.topic.subject_id]),
    )
    if not material.is_cloud:
        messages.error(request, "Only documents stored in Google Drive can be shared this way. Connect Drive and migrate this document first.")
        return redirect(back)
    account = material.cloud_account or _cloud_account_for(request.user)
    if account is None:
        messages.error(request, "Connect Google Drive first (Profile → Google Drive).")
        return redirect(back)
    role = request.POST.get("role") or "reader"
    if role not in ("reader", "writer"):
        role = "reader"
    anyone = request.POST.get("anyone") in ("1", "true", "on")
    email = (request.POST.get("email") or "").strip()
    client = drive_client_for(account)
    try:
        if anyone:
            if material.drive_permission_id:
                messages.info(request, "This document already has an anyone-with-the-link Drive share.")
                return redirect(back)
            perm = client.create_permission(
                material.external_file_id, perm_type="anyone", role=role
            )
            meta = client.get_metadata(
                material.external_file_id, fields="id,webViewLink"
            )
            material.drive_permission_id = perm.get("id", "")
            material.drive_web_view_link = meta.get("webViewLink", "")
            material.save(update_fields=["drive_permission_id", "drive_web_view_link"])
            messages.success(
                request,
                f"Anyone with the link can now open this document in Google Drive ({role}): {material.drive_web_view_link}",
            )
        else:
            if "@" not in email:
                messages.error(request, "Enter an email address, or tick “anyone with the link”.")
                return redirect(back)
            client.create_permission(
                material.external_file_id, perm_type="user", role=role, email=email
            )
            messages.success(request, f"Shared in Google Drive with {email} as {role}.")
    except GoogleDriveError as exc:
        messages.error(request, str(exc))
    return redirect(back)


@login_required
@require_POST
def material_drive_share_revoke(request, material_id):
    """Remove the tracked anyone-with-the-link Drive permission."""
    material = get_object_or_404(
        Material.objects.select_related("cloud_account", "owner"),
        pk=material_id,
        owner=request.user,
    )
    back = _safe_next_url(
        request.POST.get("next") or _referer_path(request),
        reverse("subject-viewer", args=[material.topic.subject_id]),
    )
    account = material.cloud_account or _cloud_account_for(request.user)
    if account is not None and material.drive_permission_id and material.external_file_id:
        try:
            drive_client_for(account).delete_permission(
                material.external_file_id, material.drive_permission_id
            )
        except GoogleDriveError as exc:
            messages.error(request, str(exc))
            return redirect(back)
    material.drive_permission_id = ""
    material.drive_web_view_link = ""
    material.save(update_fields=["drive_permission_id", "drive_web_view_link"])
    messages.success(request, "Anyone-with-the-link Drive sharing turned off for this document.")
    return redirect(back)


@login_required
def material_stream(request, material_id):
    """Stream a material's bytes (permission-checked, Range-aware).

    Cloud materials stream from Google Drive (the owner's token for their
    own files, the receiver's token for their transferred Shared copy);
    legacy local materials fall back to the stored file.
    """
    from urllib.parse import quote

    kind = request.GET.get("kind") or "file"
    if kind not in ("file", "converted"):
        kind = "file"
    download = request.GET.get("download") in ("1", "true", "yes")
    material = get_object_or_404(
        Material.objects.select_related(
            "topic__subject", "owner", "cloud_account"
        ),
        pk=material_id,
    )
    if not _user_can_read_material(request.user, material):
        raise Http404

    if material.is_cloud:
        account = file_id = None
        if material.owner_id == request.user.id:
            account = material.cloud_account or _cloud_account_for(request.user)
            file_id = (
                material.converted_external_file_id
                if kind == "converted"
                else material.external_file_id
            )
        else:
            share = (
                SharedAccess.objects.filter(shared_with=request.user)
                .filter(Q(password="") | Q(unlocked_at__isnull=False))
                .filter(
                    Q(material_id=material.pk)
                    | Q(topic_id=material.topic_id)
                    | Q(subject_id=material.topic.subject_id)
                )
                .order_by("-transferred_at", "-pk")
                .first()
            )
            if share is not None and kind == "file" and share.transferred_file_id:
                account = share.transfer_account or _cloud_account_for(request.user)
                file_id = share.transferred_file_id
            elif (
                share is not None
                and kind == "converted"
                and share.transferred_converted_file_id
            ):
                account = share.transfer_account or _cloud_account_for(request.user)
                file_id = share.transferred_converted_file_id
            else:
                account = material.cloud_account or _cloud_account_for(material.owner)
                file_id = (
                    material.converted_external_file_id
                    if kind == "converted"
                    else material.external_file_id
                )
        if account is None or not file_id:
            raise Http404
        try:
            upstream = drive_client_for(account).download_response(
                file_id, range_header=request.headers.get("Range")
            )
        except GoogleDriveError as exc:
            raise Http404(str(exc)) from exc

        def _generate(resp=upstream):
            try:
                yield from resp.iter_content(64 * 1024)
            finally:
                resp.close()

        filename = (
            material.converted_external_name
            if kind == "converted"
            else material.external_name
        ) or material.source_name or material.title
        ext = os.path.splitext(filename)[1].lower()
        force_download = download or ext in {
            ".svg", ".html", ".htm", ".xhtml", ".xml", ".js",
        }
        ctype = upstream.headers.get("Content-Type") or material.external_mime_type \
            or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        response = StreamingHttpResponse(
            _generate(), status=upstream.status_code, content_type=ctype
        )
        for header in ("Content-Range", "Content-Length", "Accept-Ranges"):
            if upstream.headers.get(header):
                response.headers[header] = upstream.headers[header]
        disposition = "attachment" if force_download else "inline"
        response.headers["Content-Disposition"] = (
            f'{disposition}; filename="{os.path.basename(filename)}"; '
            f"filename*=UTF-8''{quote(os.path.basename(filename))}"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        if upstream.status_code == 200:
            response.headers["Cache-Control"] = "private, max-age=300"
        if force_download and ext in {".svg", ".html", ".htm", ".xhtml", ".xml", ".js"}:
            response.headers["Content-Security-Policy"] = "sandbox"
        return response

    # Legacy local material.
    field = material.converted_pdf if kind == "converted" else material.file
    if not field:
        raise Http404
    filename = os.path.basename(field.name)
    ext = os.path.splitext(filename)[1].lower()
    force_download = download or ext in {".svg", ".html", ".htm", ".xhtml", ".xml", ".js"}
    response = FileResponse(
        field.open("rb"),
        content_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        as_attachment=force_download,
        filename=filename,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, max-age=300"
    if force_download and ext in {".svg", ".html", ".htm", ".xhtml", ".xml", ".js"}:
        response.headers["Content-Security-Policy"] = "sandbox"
    return response


@login_required
@require_POST
def transfer_process(request):
    """Process a few queued Drive transfers TO the current user (polling)."""
    return JsonResponse(process_queued_transfers(request.user, limit=3))


def _convert_pending(topics, user=None):
    for topic in topics:
        for material in topic.materials.all():
            # Conversion writes the PDF back into the owner's Drive folder,
            # so only the owner may trigger it (a recipient viewing a shared
            # document must not write into the sender's Drive).
            if user is not None and material.owner_id != user.id:
                continue
            if material.has_converted_pdf:
                continue
            if material.file_type == "doc":
                convert_doc_to_pdf(material)
            elif material.file_type == "slide":
                convert_ppt_to_pdf(material)


def _unlocked_share_queryset(user):
    """Shares granted to `user` that are readable (no password or unlocked)."""
    return SharedAccess.objects.filter(shared_with=user).filter(
        Q(password="") | Q(unlocked_at__isnull=False)
    )


def _topics_for_shared_subject(user, subject):
    """Topics of `subject` visible to a non-owner: only unlocked shares.

    Returns (full_access, topics). Subject-level grants see everything;
    topic/material-level grants see just their unlocked documents.
    """
    shares = _unlocked_share_queryset(user)
    if shares.filter(subject_id=subject.pk).exists():
        return True, list(
            subject.topics.prefetch_related(
                Prefetch(
                    "materials",
                    queryset=Material.objects.order_by("-uploaded_at", "-pk"),
                )
            )
        )
    topic_ids = set(
        shares.filter(topic__subject_id=subject.pk).values_list("topic_id", flat=True)
    )
    material_ids = set(
        shares.filter(material__topic__subject_id=subject.pk).values_list(
            "material_id", flat=True
        )
    )
    if topic_ids:
        material_ids |= set(
            Material.objects.filter(topic_id__in=topic_ids).values_list("pk", flat=True)
        )
    topics = list(
        subject.topics.filter(
            Q(pk__in=topic_ids) | Q(materials__pk__in=material_ids)
        )
        .distinct()
        .prefetch_related(
            Prefetch(
                "materials",
                queryset=Material.objects.filter(pk__in=material_ids).order_by(
                    "-uploaded_at", "-pk"
                ),
            )
        )
    )
    return False, topics


@login_required
def subject_viewer(request, subject_id):
    # Owner view – or shared view if unlocked (so /viewer/subject/<id>/ works for recipients too)
    try:
        subject = Subject.objects.get(pk=subject_id, owner=request.user)
    except Subject.DoesNotExist:
        # Check if shared and unlocked (covers subject / topic / material shares for this subject)
        has_unlocked_share = (
            SharedAccess.objects.filter(shared_with=request.user)
            .filter(Q(password="") | Q(unlocked_at__isnull=False))
            .filter(
                Q(subject_id=subject_id)
                | Q(topic__subject_id=subject_id)
                | Q(material__topic__subject_id=subject_id)
            )
            .exists()
        )
        if has_unlocked_share:
            subject = get_object_or_404(Subject.objects.select_related("owner"), pk=subject_id)
            # A recipient sees only unlocked documents — never locked ones,
            # even when another share covering this subject is unlocked.
            _, topics = _topics_for_shared_subject(request.user, subject)
        else:
            # If locked, redirect to password entry for the first covering share
            locked = (
                SharedAccess.objects.filter(shared_with=request.user, unlocked_at__isnull=True)
                .exclude(password="")
                .filter(
                    Q(subject_id=subject_id)
                    | Q(topic__subject_id=subject_id)
                    | Q(material__topic__subject_id=subject_id)
                )
                .first()
            )
            if locked:
                return redirect("shared-open", pk=locked.pk)
            raise Http404
    else:
        topics = subject.topics.prefetch_related("materials")
    _convert_pending(topics, request.user)
    return render(
        request,
        "viewer.html",
        {
            "subject": subject,
            "topics": topics,
            "mode": "subject",
            "ai_subject_id": subject.id,
            "ai_title": subject.name,
        },
    )


@login_required
def topic_viewer(request, topic_id):
    topic = get_object_or_404(Topic, pk=topic_id, subject__owner=request.user)
    topics = [topic]
    material_id = request.GET.get("material")
    single_material = None
    if material_id and material_id.isdigit():
        single_material = get_object_or_404(topic.materials, pk=int(material_id))
    _convert_pending(topics, request.user)
    return render(
        request,
        "viewer.html",
        {
            "subject": topic.subject,
            "topics": topics,
            "mode": "material" if single_material else "topic",
            "single_material": single_material,
            "ai_subject_id": topic.subject_id,
            "ai_title": topic.name,
        },
    )


@login_required
def material_viewer(request, material_id):
    material = get_object_or_404(
        Material.objects.select_related("topic__subject"),
        pk=material_id,
        topic__subject__owner=request.user,
    )
    topic = material.topic
    _convert_pending([topic], request.user)
    return render(
        request,
        "viewer.html",
        {
            "subject": topic.subject,
            "topics": [topic],
            "mode": "material",
            "single_material": material,
            "ai_subject_id": topic.subject_id,
            "ai_title": material.title,
        },
    )


SHARE_MIN_PASSWORD_LEN = 4


def _get_share_for(request, pk):
    return get_object_or_404(
        SharedAccess.objects.select_related(
            "shared_by", "shared_with", "subject", "topic", "material", "material__topic"
        ),
        pk=pk,
        shared_with=request.user,
    )


def _locked_batch_sibling(user, share):
    """A still-locked share from the same unlockable batch, if any."""
    if not share.password_group:
        return None
    return (
        SharedAccess.objects.filter(
            shared_with=user, password_group=share.password_group
        )
        .exclude(password="")
        .filter(unlocked_at__isnull=True)
        .order_by("-created_at", "-pk")
        .first()
    )


@login_required
def share_create(request, kind, subject_id=None, topic_id=None):
    if kind == "subject":
        target = get_object_or_404(Subject, pk=subject_id, owner=request.user)
    else:
        target = get_object_or_404(
            Topic.objects.select_related("subject"), pk=topic_id, subject__owner=request.user
        )

    errors = []
    if request.method == "POST":
        raw_ids = {
            s for s in request.POST.get("recipient_ids", "").split(",") if s.strip().isdigit()
        }
        password = request.POST.get("password", "").strip()
        confirm = request.POST.get("password_confirm", "").strip()
        title = request.POST.get("title", "").strip()
        if password and len(password) < SHARE_MIN_PASSWORD_LEN:
            errors.append(f"Password must be at least {SHARE_MIN_PASSWORD_LEN} characters.")
        elif password != confirm:
            errors.append("Passwords do not match.")
        recipients = list(
            User.objects.filter(pk__in=[int(i) for i in raw_ids], is_active=True).exclude(
                pk=request.user.pk
            )
        )
        if not recipients:
            errors.append("Pick at least one person to share with.")
        elif len(recipients) != len(raw_ids):
            errors.append("Some selected users could not be found. Re-add them.")
        # Only share documents, not subject/topic names: expand to materials
        if kind == "subject":
            materials_to_share = list(Material.objects.filter(topic__subject=target).select_related("topic"))
        else:
            materials_to_share = list(target.materials.all().select_related("topic"))
        if not materials_to_share and not errors:
            errors.append("This subject/topic has no documents to share.")
        if not errors:
            created = skipped = 0
            newly_shared_materials = set()
            created_shares = []
            # Use provided title or default to subject/topic name
            group_title = title or f"{target.name} documents"
            # Every sharing action is its own collection (batch), even a
            # single unprotected document: without a batch id, separate
            # actions that happen to share a generated title merged into
            # one collection in the shared lists.
            password_group = uuid.uuid4()
            for material in materials_to_share:
                for user in recipients:
                    share, was_created = SharedAccess.objects.get_or_create(
                        shared_by=request.user, shared_with=user, material=material
                    )
                    if not was_created:
                        skipped += 1
                        # The document already lives in an earlier bubble.
                        # Never rip it out of that bubble: silently
                        # re-sharing must not make previously shared
                        # documents disappear from the shared lists.
                        continue
                    created += 1
                    newly_shared_materials.add(material.pk)
                    share.set_password(password)
                    share.password_group = password_group
                    share.group_title = group_title
                    share.save(update_fields=["password", "password_group", "group_title"])
                    created_shares.append(share)
            # For message, count documents shared per user
            # Cloud documents: queue the copy into each recipient's Drive
            # Shared folder now (no password) or after they unlock (password).
            for _share in created_shares:
                queue_share_for_transfer(_share)
            total_docs = len(newly_shared_materials)
            msg = (
                f"Shared {total_docs} document{'s' if total_docs != 1 else ''} with {len(recipients)} people."
                if created
                else "Nothing new shared."
            )
            if skipped:
                msg += f" {skipped} already had access."
            # Instant UX: if background fetch (keepalive), return JSON immediately without waiting for redirect page
            if request.headers.get("X-Requested-With") == "fetch":
                return JsonResponse({"ok": True, "message": msg})
            messages.success(request, msg)
            return redirect("shared-lists")
        if request.headers.get("X-Requested-With") == "fetch" and errors:
            return JsonResponse({"ok": False, "errors": errors}, status=400)
    return render(
        request,
        "sharing/share_form.html",
        {"kind": kind, "target": target, "errors": errors},
    )


@login_required
def bubble_share(request):
    raw_ids = {value for value in request.GET.get("topics", "").split(",") if value.isdigit()}
    raw_material_ids = {value for value in request.GET.get("materials", "").split(",") if value.isdigit()}
    if request.method == "POST":
        posted_ids = {value for item in request.POST.getlist("topic_ids") for value in item.split(",") if value.isdigit()}
        raw_ids = posted_ids or raw_ids
        raw_material_ids = {value for item in request.POST.getlist("material_ids") for value in item.split(",") if value.isdigit()} or raw_material_ids
    topics = list(Topic.objects.filter(pk__in=[int(value) for value in raw_ids], subject__owner=request.user).select_related("subject").order_by("subject__name", "order", "name"))
    materials = list(Material.objects.filter(pk__in=[int(value) for value in raw_material_ids], owner=request.user).select_related("topic", "topic__subject").order_by("topic__subject__name", "topic__name", "title"))
    errors = []
    if request.method == "POST":
        password = request.POST.get("password", "").strip()
        confirm = request.POST.get("password_confirm", "").strip()
        title = request.POST.get("title", "").strip()
        recipient_ids = {value for value in request.POST.get("recipient_ids", "").split(",") if value.isdigit()}
        recipients = list(User.objects.filter(pk__in=[int(value) for value in recipient_ids], is_active=True).exclude(pk=request.user.pk))
        # Expand topics to their documents: only share documents
        expanded_materials = list(materials)
        for topic in topics:
            expanded_materials.extend(list(Material.objects.filter(topic=topic).select_related("topic")))
        # Deduplicate by pk
        deduped = {m.pk: m for m in expanded_materials}
        all_materials = list(deduped.values())
        if not topics and not materials: errors.append("Pick at least one topic or document to share.")
        elif not all_materials: errors.append("Selected topics have no documents to share. Add documents first.")
        if password and len(password) < SHARE_MIN_PASSWORD_LEN: errors.append(f"Password must be at least {SHARE_MIN_PASSWORD_LEN} characters.")
        elif password != confirm: errors.append("Passwords do not match.")
        if not recipients: errors.append("Pick at least one person to share with.")
        if not errors:
            # Every bubble-share action is its own collection (batch), even
            # a single unprotected document — otherwise separate actions
            # with the same generated title merged into one collection.
            password_group = uuid.uuid4()
            group_title = title or (
                "Shared document"
                if len(all_materials) == 1
                else f"Shared documents ({len(all_materials)} files)"
            )
            created = skipped = 0
            newly_shared_materials = set()
            created_shares = []
            for material in all_materials:
                for user in recipients:
                    share, was_created = SharedAccess.objects.get_or_create(
                        shared_by=request.user, shared_with=user, material=material
                    )
                    if not was_created:
                        skipped += 1
                        # The document already lives in an earlier bubble.
                        # Never rip it out of that bubble: silently
                        # re-sharing must not make previously shared
                        # documents disappear from the shared lists.
                        continue
                    created += 1
                    newly_shared_materials.add(material.pk)
                    share.set_password(password)
                    share.password_group = password_group
                    share.group_title = group_title
                    share.save(update_fields=["password", "password_group", "group_title"])
                    created_shares.append(share)
            # Cloud documents: queue the copy into each recipient's Drive
            # Shared folder now (no password) or after they unlock (password).
            for _share in created_shares:
                queue_share_for_transfer(_share)
            total_docs = len(newly_shared_materials)
            msg = (
                f"Shared {total_docs} document{'s' if total_docs != 1 else ''} with {len(recipients)} people."
                if created
                else "Nothing new shared."
            )
            if skipped:
                msg += f" {skipped} already had access."
            if request.headers.get("X-Requested-With") == "fetch":
                return JsonResponse({"ok": True, "message": msg})
            messages.success(request, msg)
            return redirect("shared-lists")
        if request.headers.get("X-Requested-With") == "fetch" and errors:
            return JsonResponse({"ok": False, "errors": errors}, status=400)
    # Preview: only documents that will actually be shared (topics expanded)
    preview_expanded = list(materials)
    for topic in topics:
        preview_expanded.extend(list(Material.objects.filter(topic=topic).select_related("topic", "topic__subject")))
    preview_deduped = {m.pk: m for m in preview_expanded}
    preview_materials = sorted(preview_deduped.values(), key=lambda m: (m.topic.subject.name, m.topic.name, m.title))
    selected_topic_ids = ",".join(str(topic.pk) for topic in topics)
    selected_material_ids = ",".join(str(material.pk) for material in materials)
    return render(request, "sharing/bubble_share.html", {"topics": topics, "materials": materials, "preview_materials": preview_materials, "errors": errors, "selected_topic_ids": selected_topic_ids, "selected_material_ids": selected_material_ids})


SHARED_COLLECTIONS_PAGE_SIZE = 5
"""Collections ("bubbles") shown per shared section before See more."""


def _share_documents(share):
    """Return every Material covered by a single SharedAccess row."""
    if share.subject_id:
        return list(Material.objects.filter(topic__subject_id=share.subject_id).select_related("topic", "topic__subject"))
    if share.topic_id:
        return list(share.topic.materials.all().select_related("topic", "topic__subject"))
    if share.material_id:
        m = share.material
        m.topic  # ensure prefetched via select_related in queryset
        return [m]
    return []


def _is_share_unlocked(share):
    """True when the share grants read access right now."""
    return not share.password or share.unlocked_at is not None


def _collection_key(share):
    """Stable grouping key so rows from one sharing action merge.

    The password_group is a per-action batch id: every row created by a
    single Share submit carries the same value, so it always identifies the
    collection — including unprotected batches.  Rows without one (legacy
    data) fall back to title + sharer so their contents still group.
    """
    title = (share.group_title or "").strip().lower()
    base = f"title:{title}|by:{share.shared_by_id}" if title else f"share-{share.pk}"
    if share.password_group:
        return f"{base}|pg:{share.password_group}"
    return base


def _given_collection_key(share):
    """Grouping key for the 'Shared by me' section.

    All recipients of the same sharing action merge into one row so the
    page lists collections, not individual shares.  Separate actions stay
    separate even when they reuse the same title.
    """
    title = (share.group_title or "").strip().lower()
    base = f"title:{title}|by:{share.shared_by_id}" if title else f"share-{share.pk}"
    if share.password_group:
        return f"{base}|pg:{share.password_group}"
    return base


def _group_anchor(key):
    """Stable, URL/HTML-safe anchor id for a collection group on /shared/."""
    return "collection-" + re.sub(r"[^0-9a-zA-Z]+", "-", key).strip("-")


def _aggregate_group(group):
    """Populate topics/docs inside a collection group, newest-first."""
    doc_time = {}
    share_ids_per_doc = {}
    all_share_ids = []
    for item in group["items"]:
        share_pk = item["share"].pk
        all_share_ids.append(share_pk)
        for doc in item["docs"]:
            # Surface the Drive-transfer state (best status wins) so the
            # shared list can show "transferring / in your Shared folder".
            current = getattr(doc, "transfer_status", "")
            new_status = item["share"].transfer_status
            if new_status == "transferred" or not current:
                doc.transfer_status = new_status
            ts = item["share"].created_at
            prev = doc_time.get(doc.pk)
            if prev is None or ts > prev[1]:
                doc_time[doc.pk] = (doc, ts)
            # Track every share row covering this doc (needed so
            # "Shared by me" revoke removes all recipients, not just one).
            share_ids_per_doc.setdefault(doc.pk, set()).add(share_pk)
    docs = sorted(
        doc_time.values(),
        key=lambda x: (x[1], x[0].uploaded_at, x[0].pk),
        reverse=True,
    )

    topic_map = {}
    topic_latest = {}
    for doc, ts in docs:
        t = doc.topic
        if t.pk not in topic_map:
            topic_map[t.pk] = {"topic": t, "docs": []}
            topic_latest[t.pk] = ts
        topic_map[t.pk]["docs"].append(doc)
        if ts > topic_latest[t.pk]:
            topic_latest[t.pk] = ts

    group["topics"] = sorted(
        topic_map.values(),
        key=lambda x: (topic_latest[x["topic"].pk], x["topic"].pk),
        reverse=True,
    )
    group["doc_count"] = len(docs)
    # Attach every covering share pk to each doc so bulk revoke/delete
    # removes all rows for that document, not just one recipient's row.
    for doc, _ts in docs:
        ids = sorted(share_ids_per_doc.get(doc.pk, set()))
        doc.all_share_ids = ",".join(str(i) for i in ids)
        # Keep single-doc share_pk for backwards compat (received side).
        if not getattr(doc, "share_pk", None):
            doc.share_pk = ids[0] if ids else None
        elif len(ids) > 1 and str(doc.share_pk) not in doc.all_share_ids.split(","):
            doc.all_share_ids = ",".join(
                sorted(set(doc.all_share_ids.split(",") + [str(doc.share_pk)]), key=int)
            )
    group["all_share_ids"] = sorted(set(all_share_ids))
    # Sorting metadata — newest share time first; tiebreak on the share row
    # pk itself so recency order follows the actions, not the documents.
    group["_sort_ts"] = max(
        (item["share"].created_at for item in group["items"]),
        default=group["password_share"].created_at,
    )
    group["_sort_pk"] = max(
        (item["share"].pk for item in group["items"]),
        default=group["password_share"].pk,
    )


def _mark_collection_pages(groups, step=None):
    """Mark which collections fall beyond the first ``step`` collections.

    Both shared sections page through whole collections ("bubbles"): the
    newest five collections stay visible (in recency order) and everything
    else hides behind "See more", which reveals five more collections at a
    time.  Returns the totals used by the counter and the See more button.
    """
    if step is None:
        step = SHARED_COLLECTIONS_PAGE_SIZE
    total = len(groups)
    visible = 0
    for index, group in enumerate(groups):
        group["is_extra"] = index >= step
        if not group["is_extra"]:
            visible += 1
    return {"total": total, "visible": visible, "remaining": total - visible}


@login_required
def shared_lists(request):
    user = request.user

    # ── Fetch raw share rows ──────────────────────────────────────────
    received_qs = (
        SharedAccess.objects.filter(shared_with=user)
        .select_related("shared_by", "subject", "topic", "material")
        .order_by("-created_at", "-pk")
    )
    given_qs = (
        SharedAccess.objects.filter(shared_by=user)
        .select_related("shared_with", "subject", "topic", "material")
        .order_by("-created_at", "-pk")
    )

    # ── Build received groups ─────────────────────────────────────────
    received_groups = []
    received_map = {}
    for share in received_qs:
        docs = _share_documents(share)
        for doc in docs:
            doc.share_pk = share.pk
        unlocked = _is_share_unlocked(share)
        key = _collection_key(share)

        if key not in received_map:
            grp = {
                "key": key,
                "items": [],
                "title": share.group_title or "",
                "has_password": bool(share.password),
                "all_unlocked": unlocked,
                "password_share": share,  # may be replaced below
            }
            received_map[key] = grp
            received_groups.append(grp)
        else:
            grp = received_map[key]

        if share.group_title and not grp["title"]:
            grp["title"] = share.group_title
        grp["items"].append({"share": share, "docs": docs, "unlocked": unlocked})
        grp["all_unlocked"] = grp["all_unlocked"] and unlocked
        # Any password in the batch means the collection is protected.
        grp["has_password"] = grp["has_password"] or bool(share.password)

    # Finalize received groups: aggregate topics/docs, pick lock share
    for grp in received_groups:
        _aggregate_group(grp)
        grp["locked"] = grp["has_password"] and not grp["all_unlocked"]
        if grp["locked"]:
            # Point at a still-locked share so the "Enter password" link
            # opens the correct lock page (never an already-unlocked row).
            for item in grp["items"]:
                if not item["unlocked"]:
                    grp["password_share"] = item["share"]
                    break
            # A locked collection reveals nothing — not even topic names or
            # document titles — until its password is entered.
            grp["topics"] = []
            grp["items"] = []

    # Sort newest first
    received_groups.sort(key=lambda g: (g["_sort_ts"], g["_sort_pk"]), reverse=True)
    # Stable anchor ids so /shared/#collection-… can scroll to a group.
    for grp in received_groups:
        grp["anchor"] = _group_anchor(grp["key"])
    # Five collections per page — whole bubbles, newest first.
    received_paging = _mark_collection_pages(received_groups)

    # ── Build given groups ────────────────────────────────────────────
    given_groups = []
    given_map = {}
    for share in given_qs:
        docs = _share_documents(share)
        for doc in docs:
            doc.share_pk = share.pk
        key = _given_collection_key(share)

        if key not in given_map:
            grp = {
                "key": key,
                "items": [],
                "title": share.group_title or "",
                "password_share": share,
                "has_password": bool(share.password),
                "shared_with_users": [],
                "_seen": set(),
            }
            given_map[key] = grp
            given_groups.append(grp)
        else:
            grp = given_map[key]

        if share.group_title and not grp["title"]:
            grp["title"] = share.group_title
        grp["items"].append({"share": share, "docs": docs})
        grp["has_password"] = grp.get("has_password", False) or bool(share.password)
        if share.shared_with_id not in grp["_seen"]:
            grp["_seen"].add(share.shared_with_id)
            grp["shared_with_users"].append(share.shared_with)

    for grp in given_groups:
        _aggregate_group(grp)
        grp.pop("_seen", None)

    given_groups.sort(key=lambda g: (g["_sort_ts"], g["_sort_pk"]), reverse=True)
    for grp in given_groups:
        grp["anchor"] = _group_anchor(grp["key"])
    given_paging = _mark_collection_pages(given_groups)

    my_topics = (
        Topic.objects.filter(subject__owner=user)
        .select_related("subject")
        .order_by("subject__class_level", "subject__name", "order", "name")
    )
    my_class_levels = list(
        Subject.objects.filter(owner=user).values_list("class_level", flat=True).distinct()
    )

    return render(
        request,
        "sharing/shared_lists.html",
        {
            "received_groups": received_groups,
            "given_groups": given_groups,
            "given": given_groups,
            "received_paging": received_paging,
            "given_paging": given_paging,
            "my_topics": my_topics,
            "my_class_levels": my_class_levels,
            "received_total": len(received_groups),
            "given_total": len(given_groups),
            "has_pending_transfers": SharedAccess.objects.filter(
                shared_with=user,
                transfer_status__in=("queued", "transferring", "failed"),
            ).exists(),
        },
    )


@login_required
def shared_combined(request):
    """Open multiple shared docs in the combined viewer.

    Every requested material is checked: the user must own it OR hold an
    unlocked (no-password, or already-unlocked) share for it.  If ANY
    requested material is locked the user is bounced to the lock page.
    """
    raw_ids = [int(v) for v in request.GET.get("materials", "").split(",") if v.strip().isdigit()]
    if not raw_ids:
        messages.error(request, "No documents selected.")
        return redirect("shared-lists")

    materials = list(
        Material.objects.select_related("topic", "topic__subject")
        .filter(pk__in=raw_ids)
        .order_by("topic__subject__name", "topic__name", "title")
    )

    # Quick look-ups for share matching
    wanted_topic_ids = {m.topic_id for m in materials}
    wanted_subject_ids = {m.topic.subject_id for m in materials}

    # Build unlocked-share coverage for this user (supports legacy
    # topic/subject rows as well as current material-level rows).
    unlocked_shares = list(
        SharedAccess.objects.filter(shared_with=request.user)
        .filter(Q(password="") | Q(unlocked_at__isnull=False))
        .filter(
            Q(material_id__in=raw_ids)
            | Q(topic_id__in=wanted_topic_ids)
            | Q(subject_id__in=wanted_subject_ids)
        )
    )
    unlocked_material_ids = {s.material_id for s in unlocked_shares if s.material_id}
    unlocked_topic_ids = {s.topic_id for s in unlocked_shares if s.topic_id}
    unlocked_subject_ids = {s.subject_id for s in unlocked_shares if s.subject_id}

    accessible = []
    for mat in materials:
        if mat.owner_id == request.user.id:
            accessible.append(mat)
        elif mat.pk in unlocked_material_ids:
            accessible.append(mat)
        elif mat.topic_id in unlocked_topic_ids:
            accessible.append(mat)
        elif mat.topic.subject_id in unlocked_subject_ids:
            accessible.append(mat)

    if not accessible:
        # All locked — send to the password page for the first locked share
        locked_share = (
            SharedAccess.objects.filter(shared_with=request.user)
            .exclude(password="")
            .filter(unlocked_at__isnull=True)
            .filter(
                Q(material_id__in=raw_ids)
                | Q(topic_id__in=wanted_topic_ids)
                | Q(subject_id__in=wanted_subject_ids)
            )
            .select_related("shared_by")
            .first()
        )
        if locked_share:
            return redirect("shared-open", pk=locked_share.pk)
        messages.error(request, "Choose at least one unlocked shared document.")
        return redirect("shared-lists")

    selected_ids = {m.pk for m in accessible}
    topic_ids = list(dict.fromkeys(m.topic_id for m in accessible))
    selected_materials = (
        Material.objects.filter(pk__in=selected_ids)
        .order_by("-uploaded_at", "-pk")
    )
    topics = list(
        Topic.objects.filter(pk__in=topic_ids)
        .prefetch_related(Prefetch("materials", queryset=selected_materials))
    )
    # Display newest-first: topics (and the documents inside them) are
    # ordered by the recency of the documents being shown.
    topics.sort(
        key=lambda t: max(m.uploaded_at for m in t.materials.all()),
        reverse=True,
    )
    _convert_pending(topics, request.user)
    # The multi-document viewer is reused by the dashboard and the shared
    # page. Keep its back link in context instead of always pointing at the
    # shared list.
    back_label = "Back to shared list"
    back_url = reverse("shared-lists")
    if request.GET.get("from") == "topics":
        back_label = "Back to topics"
        subject_id = request.GET.get("subject", "")
        subject = None
        if subject_id.isdigit():
            subject = (
                Subject.objects.filter(pk=int(subject_id), owner=request.user)
                .only("pk")
                .first()
            )
        back_url = (
            reverse("dashboard-subject", args=[subject.pk])
            if subject
            else reverse("dashboard")
        )
    return render(
        request,
        "sharing/shared_viewer.html",
        {
            "share": None,
            "topics": topics,
            "combined": True,
            "back_url": back_url,
            "back_label": back_label,
            "ai_subject_id": accessible[0].topic.subject_id,
            "ai_title": "Selected shared documents",
        },
    )


COMBINE_DEFAULT_TOPIC_NAME = "Shared material"


def _save_legacy_material_to_drive(material, dest_topic, user):
    """Copy a legacy local document into the receiver's Google Drive.

    Shared documents are never stored on this server: even for a
    pre-migration local source, the bytes are relayed straight into the
    receiver's Drive topic folder and only the Drive reference is kept.
    """
    account = _cloud_account_for(user)
    if account is None:
        raise GoogleDriveError(
            "Connect Google Drive first (Profile → Google Drive) to save "
            "documents into your library."
        )
    folder_id = ensure_topic_folder(dest_topic)
    client = drive_client_for(account)
    if not material.file:
        raise GoogleDriveError("That document's file is no longer available.")
    with material.file.open("rb") as handle:
        meta = client.upload_stream_to_folder(
            handle,
            material.file.size,
            os.path.basename(material.file.name),
            folder_id,
            content_type=mimetypes.guess_type(material.file.name)[0],
        )
    converted_id = converted_name = ""
    if material.converted_pdf:
        with material.converted_pdf.open("rb") as handle:
            converted_meta = client.upload_stream_to_folder(
                handle,
                material.converted_pdf.size,
                os.path.basename(material.converted_pdf.name),
                folder_id,
                content_type="application/pdf",
            )
        converted_id = converted_meta.get("id", "")
        converted_name = converted_meta.get("name", "")
    clone = Material(
        topic=dest_topic,
        owner=user,
        title=material.title,
        file_type=material.file_type,
        storage_provider="google_drive",
        external_file_id=meta.get("id", ""),
        external_name=meta.get("name") or os.path.basename(material.file.name),
        external_mime_type=meta.get("mimeType", ""),
        external_size=(
            int(meta["size"]) if str(meta.get("size") or "").isdigit()
            else material.file.size
        ),
        cloud_account=account,
        converted_external_file_id=converted_id,
        converted_external_name=converted_name,
    )
    clone.save()
    return clone


def _save_cloud_material_to_main(material, dest_topic, user):
    """Save a shared cloud document into the receiver's My Documents.

    If the transfer already copied the file into the receiver's Shared
    folder, that copy is *moved* to My Documents/<subject>/<topic>/;
    otherwise the file is copied straight from the sender to the
    destination folder. Either way the receiver ends up owning the file
    that the new Material points at, and the share is marked saved-to-main
    (so a later revoke no longer deletes the receiver's own copy).
    """
    account = _cloud_account_for(user)
    if account is None:
        raise GoogleDriveError(
            "Connect Google Drive first (Profile → Google Drive) to save "
            "documents into your library."
        )
    dest_folder = ensure_topic_folder(dest_topic)
    share = (
        SharedAccess.objects.filter(shared_with=user)
        .filter(Q(password="") | Q(unlocked_at__isnull=False))
        .filter(
            Q(material_id=material.pk)
            | Q(topic_id=material.topic_id)
            | Q(subject_id=material.topic.subject_id)
        )
        .order_by("-transferred_at", "-pk")
        .first()
    )
    filename = material.source_name or material.title
    converted_id = converted_name = ""
    if share is not None and share.transferred_file_id and share.transfer_status == "transferred":
        drive_client_for(account).move_file(share.transferred_file_id, dest_folder)
        file_id = share.transferred_file_id
        if share.transferred_converted_file_id:
            drive_client_for(account).move_file(
                share.transferred_converted_file_id, dest_folder
            )
            converted_id = share.transferred_converted_file_id
            converted_name = material.converted_external_name
    else:
        sender_account = material.cloud_account or _cloud_account_for(material.owner)
        if sender_account is None:
            raise GoogleDriveError("The sender's Google Drive isn't connected.")
        copied = copy_cloud_file(
            sender_account, material.external_file_id, account, dest_folder, filename
        )
        file_id = copied.get("id", "")
        if material.converted_external_file_id:
            converted = copy_cloud_file(
                sender_account,
                material.converted_external_file_id,
                account,
                dest_folder,
                material.converted_external_name or (os.path.splitext(filename)[0] + ".pdf"),
            )
            converted_id = converted.get("id", "")
            converted_name = converted.get("name", "")
    clone = Material(
        topic=dest_topic,
        owner=user,
        title=material.title,
        file_type=material.file_type,
        storage_provider="google_drive",
        external_file_id=file_id,
        external_name=filename,
        external_mime_type=material.external_mime_type,
        external_size=material.external_size,
        cloud_account=account,
        converted_external_file_id=converted_id,
        converted_external_name=converted_name,
    )
    clone.save()
    if share is not None:
        share.transferred_file_id = file_id or share.transferred_file_id
        share.transferred_converted_file_id = (
            converted_id or share.transferred_converted_file_id
        )
        share.transfer_account = account
        share.transfer_status = "saved_to_main"
        share.saved_to_main_at = timezone.now()
        share.save(
            update_fields=[
                "transferred_file_id",
                "transferred_converted_file_id",
                "transfer_account",
                "transfer_status",
                "saved_to_main_at",
            ]
        )
    return clone


@login_required
@require_POST
def shared_combine(request):
    raw_ids = {
        i for i in request.POST.get("material_ids", "").split(",") if i.strip().isdigit()
    }
    if not raw_ids:
        messages.error(request, "Tick at least one document to combine.")
        return redirect("shared-lists")

    wanted = [int(i) for i in raw_ids]
    allowed_topic_ids = set()
    allowed_subject_ids = set()
    for share in SharedAccess.objects.filter(shared_with=request.user):
        if share.password and share.unlocked_at is None:
            continue
        if share.subject_id:
            allowed_subject_ids.add(share.subject_id)
        elif share.topic_id:
            allowed_topic_ids.add(share.topic_id)

    allowed_material_ids = {
        share.material_id
        for share in SharedAccess.objects.filter(shared_with=request.user)
        .filter(Q(password="") | Q(unlocked_at__isnull=False))
        if share.material_id
    }

    materials = list(
        Material.objects.select_related("topic", "topic__subject")
        .filter(pk__in=wanted)
        .filter(
            Q(topic_id__in=allowed_topic_ids)
            | Q(topic__subject_id__in=allowed_subject_ids)
            | Q(pk__in=allowed_material_ids)
        )
    )
    denied = len(wanted) - len(materials)

    # Skip documents whose bytes are no longer in storage up front: copying
    # one used to raise mid-loop, aborting the whole combine (500) after
    # some documents — and the new subject/topic — had already been created.
    usable = []
    for material in materials:
        try:
            if material.is_cloud:
                exists = bool(material.external_file_id)
            else:
                exists = bool(
                    material.file
                    and material.file.name
                    and material.file.storage.exists(material.file.name)
                )
        except Exception:
            exists = False
        if exists:
            usable.append(material)
        else:
            denied += 1
            logger.warning("Skipping combine for material %s: file missing in storage", material.pk)
    materials = usable

    errors = []
    dest_spec = None
    if request.POST.get("destination") == "existing":
        topic_id = request.POST.get("topic_id", "")
        dest_topic = None
        if topic_id.isdigit():
            dest_topic = (
                Topic.objects.select_related("subject")
                .filter(pk=int(topic_id), subject__owner=request.user)
                .first()
            )
        if dest_topic is None:
            errors.append("Choose one of your own topics to combine into.")
        else:
            dest_spec = {"topic": dest_topic}
    else:
        name = request.POST.get("subject_name", "").strip()
        class_level = request.POST.get("class_level", "").strip()
        color = request.POST.get("color", "").strip()
        topic_name = (
            request.POST.get("topic_name", "").strip() or COMBINE_DEFAULT_TOPIC_NAME
        )
        if not name or not class_level:
            errors.append("Give the new subject a name and class.")
        else:
            dest_spec = {"name": name, "class_level": class_level, "color": color, "topic_name": topic_name}

    if errors:
        for error in errors:
            messages.error(request, error)
        return redirect("shared-lists")

    if not materials:
        messages.error(
            request,
            "Nothing combined \u2014 open and unlock the protected shares first, "
            "then pick their documents.",
        )
        return redirect("shared-lists")

    created_subject = None
    subject_created = topic_created = False
    if "topic" in dest_spec:
        dest_topic = dest_spec["topic"]
    else:
        spec = dest_spec
        created_subject, subject_created = Subject.objects.get_or_create(
            owner=request.user,
            name=spec["name"],
            class_level=spec["class_level"],
            defaults={"color": spec["color"] if spec["color"].startswith("#") else "#6366f1"},
        )
        subject = created_subject
        dest_topic, topic_created = Topic.objects.get_or_create(
            subject=subject,
            name=spec["topic_name"],
            defaults={"order": subject.topics.count()},
        )

    copied = 0
    for material in materials:
        try:
            if material.is_cloud:
                _save_cloud_material_to_main(material, dest_topic, request.user)
            else:
                _save_legacy_material_to_drive(material, dest_topic, request.user)
            copied += 1
        except Exception:
            logger.exception("Failed to copy shared material %s while combining", material.pk)
            denied += 1

    if not copied:
        # No documents landed: remove a destination created for nothing.
        if subject_created and created_subject is not None:
            created_subject.delete()
        elif topic_created:
            dest_topic.delete()
        messages.error(
            request,
            "Nothing combined \u2014 the selected documents could not be copied. "
            "Try again, or pick different documents.",
        )
        return redirect("shared-lists")

    msg = (
        f"Copied {copied} document{'s' if copied != 1 else ''} into "
        f"\u201c{dest_topic.subject.name} \u2192 {dest_topic.name}\u201d. "
        "Find it under My Subjects."
    )
    if denied:
        msg += (
            f" {denied} selected document{'s' if denied != 1 else ''} skipped "
            "\u2014 protected or unavailable."
        )
    messages.success(request, msg)
    # Redirect directly to the viewer for the destination so user sees the copied docs immediately
    if "topic" in dest_spec:
        return redirect("topic-viewer", topic_id=dest_topic.pk)
    return redirect("subject-viewer", subject_id=dest_topic.subject_id)


@login_required
def shared_open(request, pk):
    share = _get_share_for(request, pk)
    if request.GET.get("unlock") == "1" and not (
        share.password and share.unlocked_at is None
    ):
        # "Enter password" must land on a password form, never a viewer:
        # forward to a still-locked share from the same unlockable batch.
        sibling = _locked_batch_sibling(request.user, share)
        if sibling is not None and sibling.pk != share.pk:
            return redirect(f"{reverse('shared-open', args=[sibling.pk])}?unlock=1")
    if share.password and share.unlocked_at is None:
        return render(request, "sharing/shared_lock.html", {"share": share})
    # Read-only view of the shared documents, newest uploaded first.
    ordered_materials = Material.objects.order_by("-uploaded_at", "-pk")
    if share.subject:
        topics = list(
            share.subject.topics.prefetch_related(
                Prefetch("materials", queryset=ordered_materials)
            )
        )
    else:
        topic_obj = share.topic or share.material.topic
        topics = list(
            Topic.objects.filter(pk=topic_obj.pk).prefetch_related(
                Prefetch("materials", queryset=ordered_materials)
            )
        )
    ai_subject_id = share.subject_id
    if not ai_subject_id:
        ai_subject_id = share.topic.subject_id if share.topic_id else share.material.topic.subject_id
    _convert_pending(topics, request.user)
    return render(
        request,
        "sharing/shared_viewer.html",
        {
            "share": share,
            "topics": topics,
            "back_url": reverse("shared-lists"),
            "back_label": "Back to shared list",
            "ai_subject_id": ai_subject_id,
            "ai_title": share.target_title,
        },
    )


@login_required
@require_POST
def shared_unlock(request, pk):
    share = _get_share_for(request, pk)
    if share.check_password(request.POST.get("password", "")):
        unlocked_at = timezone.now()
        if share.password_group:
            SharedAccess.objects.filter(
                shared_with=request.user,
                password_group=share.password_group,
            ).update(unlocked_at=unlocked_at)
        elif share.unlocked_at is None:
            share.unlocked_at = unlocked_at
            share.save(update_fields=["unlocked_at"])
        # Password gate passed: NOW the cloud copies may be transferred into
        # the receiver's Drive Shared folder (queued here, processed by the
        # shared-list polling endpoint).
        if share.password_group:
            unlocked_shares = SharedAccess.objects.filter(
                shared_with=request.user, password_group=share.password_group
            ).select_related("material")
        else:
            unlocked_shares = [share]
        for unlocked_share in unlocked_shares:
            queue_share_for_transfer(unlocked_share)
        # Back to the shared page, anchored to the collection just unlocked —
        # entering the password must not open a viewer.
        return redirect(
            f"{reverse('shared-lists')}#{_group_anchor(_collection_key(share))}"
        )
    messages.error(request, "Incorrect password. Try again.")
    return redirect("shared-open", pk=share.pk)


@login_required
@require_POST
def shared_revoke(request, pk):
    share = get_object_or_404(SharedAccess, pk=pk)
    is_owner = share.shared_by_id == request.user.id
    is_recipient = share.shared_with_id == request.user.id
    if not (is_owner or is_recipient):
        raise Http404
    title = share.target_title
    revoked_username = share.shared_with.username
    cleanup_shared_copies([share])
    share.delete()
    if request.headers.get("X-Requested-With") == "fetch":
        return JsonResponse({"ok": True, "username": revoked_username})
    if is_owner:
        messages.success(request, f"Revoked access to \u201c{title}\u201d.")
    else:
        messages.success(request, f"Removed \u201c{title}\u201d from your shared list.")
    return redirect("shared-lists")


def _posted_id_set(request, name):
    return {
        int(value)
        for item in request.POST.getlist(name)
        for value in item.split(",")
        if value.strip().isdigit()
    }


@login_required
@require_POST
def shared_delete_selected(request):
    share_ids = _posted_id_set(request, "share_ids")
    shares = list(
        SharedAccess.objects.filter(
            pk__in=share_ids,
            shared_with=request.user,
        )
    )
    removed = len(shares)
    cleanup_shared_copies(shares)
    SharedAccess.objects.filter(pk__in=[s.pk for s in shares]).delete()
    messages.success(
        request,
        f"Removed {removed} shared document access item{'s' if removed != 1 else ''}.",
    )
    return redirect("shared-lists")


@login_required
@require_POST
def shared_revoke_selected(request):
    share_ids = _posted_id_set(request, "share_ids")
    shares = list(
        SharedAccess.objects.filter(
            pk__in=share_ids,
            shared_by=request.user,
        )
    )
    revoked = len(shares)
    cleanup_shared_copies(shares)
    SharedAccess.objects.filter(pk__in=[s.pk for s in shares]).delete()
    messages.success(
        request,
        f"Revoked {revoked} shared document access item{'s' if revoked != 1 else ''}.",
    )
    return redirect("shared-lists")


def _ai_accessible_subject(request, subject_id):
    """Subject must be owned by the user or shared (unlocked if password-protected)."""
    subject = get_object_or_404(Subject.objects.select_related("owner"), pk=subject_id)
    if subject.owner_id == request.user.id:
        return subject
    is_shared = (
        SharedAccess.objects.filter(shared_with=request.user)
        .filter(Q(password="") | Q(unlocked_at__isnull=False))
        .filter(
            Q(subject=subject)
            | Q(topic__subject=subject)
            | Q(material__topic__subject=subject)
        )
        .exists()
    )
    if not is_shared:
        raise Http404
    return subject


def _extract_question_history(request):
    """Returns ((question, history, data), None) or (None, JsonResponse)."""
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, JsonResponse({"error": "Invalid request body."}, status=400)

    question = str(data.get("question") or "").strip()
    if not question:
        return None, JsonResponse({"error": "Type a question first."}, status=400)
    if len(question) > ai.MAX_QUESTION_CHARS:
        return None, JsonResponse({"error": "Question is too long."}, status=400)
    history = data.get("history")
    if not isinstance(history, list):
        history = []
    return (question, history, data), None


@login_required
@require_POST
def ai_ask(request):
    payload, error = _extract_question_history(request)
    if error:
        return error
    question, history, data = payload

    try:
        subject_id = int(data.get("subject_id"))
    except (TypeError, ValueError):
        return JsonResponse(
            {"error": "Open a subject first, then ask the assistant."}, status=400
        )
    try:
        subject = _ai_accessible_subject(request, subject_id)
    except Http404:
        return JsonResponse(
            {"error": "That subject isn't available to you."}, status=404
        )
    if subject.owner_id == request.user.id:
        topics = list(subject.topics.prefetch_related("materials"))
    else:
        # Recipients' AI context is limited to unlocked documents only.
        _, topics = _topics_for_shared_subject(request.user, subject)

    if ai.throttled(request.user.pk):
        return JsonResponse(
            {"error": "You're sending questions too fast. Wait a minute and try again."},
            status=429,
        )

    context = ai.build_context(topics)
    try:
        answer = ai.ask_gemini(question, history=history, context=context)
    except ai.AiNotConfigured as exc:
        return JsonResponse(
            {"error": str(exc) or AI_NOT_CONFIGURED_DEFAULT}, status=503
        )
    except ai.AiUpstreamError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"answer": answer})


@login_required
@require_POST
def ai_quick_ask(request):
    """Ask the assistant WITHOUT any study-material context."""
    payload, error = _extract_question_history(request)
    if error:
        return error
    question, history, _data = payload

    if ai.throttled(request.user.pk):
        return JsonResponse(
            {"error": "You're sending questions too fast. Wait a minute and try again."},
            status=429,
        )

    try:
        answer = ai.ask_gemini(question, history=history)
    except ai.AiNotConfigured as exc:
        return JsonResponse(
            {"error": str(exc) or AI_NOT_CONFIGURED_DEFAULT}, status=503
        )
    except ai.AiUpstreamError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"answer": answer})


SEARCH_MIN_CHARS = 2
SEARCH_SNIPPET_RADIUS = 70
SEARCH_LAZY_INDEX_LIMIT = 20


def _unlocked_share_scope(user):
    """Maps of subject_id / topic_id / material_id -> share pk for shares the user can read."""
    shares = SharedAccess.objects.filter(shared_with=user).filter(
        Q(password="") | Q(unlocked_at__isnull=False)
    )
    subject_shares = {s.subject_id: s.pk for s in shares.exclude(subject=None)}
    topic_shares = {t.topic_id: t.pk for t in shares.exclude(topic=None)}
    material_shares = {m.material_id: m.pk for m in shares.exclude(material=None)}
    return subject_shares, topic_shares, material_shares


def _snippet_around(body, q, radius=SEARCH_SNIPPET_RADIUS):
    idx = body.lower().find(q.lower())
    if idx < 0:
        text = body[: radius * 2].strip()
    else:
        start = max(0, idx - radius)
        end = min(len(body), idx + len(q) + radius)
        text = body[start:end].strip()
    prefix = "\u2026 " if idx > 0 else ""
    suffix = " \u2026" if (idx < 0 and len(body) > radius * 2) or (
        idx >= 0 and idx + len(q) + radius < len(body)
    ) else ""
    return f"{prefix}{text}{suffix}"


@login_required
@require_GET
def global_search(request):
    q = (request.GET.get("q") or "").strip()
    if len(q) < SEARCH_MIN_CHARS:
        return JsonResponse({"q": q, "groups": []})

    subject_shares, topic_shares, material_shares = _unlocked_share_scope(request.user)
    own_subject_ids = set(
        Subject.objects.filter(owner=request.user).values_list("pk", flat=True)
    )
    all_subject_ids = own_subject_ids | set(subject_shares)

    def topic_url(topic_id, subject_id, material_id=None):
        if subject_id in own_subject_ids:
            return f"{reverse('subject-viewer', args=[subject_id])}#topic-{topic_id}"
        if material_id is not None and material_id in material_shares:
            return f"{reverse('shared-open', args=[material_shares[material_id]])}#topic-{topic_id}"
        if subject_id in subject_shares:
            share_pk = subject_shares[subject_id]
        elif topic_id in topic_shares:
            share_pk = topic_shares[topic_id]
        else:
            return ""
        return f"{reverse('shared-open', args=[share_pk])}#topic-{topic_id}"

    def doc_url(material):
        # Material-level share takes precedence
        if material.pk in material_shares:
            return f"{reverse('shared-open', args=[material_shares[material.pk]])}#topic-{material.topic_id}"
        return topic_url(material.topic_id, material.topic.subject_id)

    material_scope = Q(topic__subject_id__in=all_subject_ids) | Q(topic_id__in=topic_shares) | Q(pk__in=material_shares)

    # Lazy backfill: index a few not-yet-indexed documents per request.
    indexed_ids = MaterialTextIndex.objects.values_list("material_id", flat=True)
    missing = Material.objects.filter(material_scope).exclude(pk__in=indexed_ids)[
        :SEARCH_LAZY_INDEX_LIMIT
    ]
    for material in missing:
        index_material(material)

    groups = []

    subjects = Subject.objects.select_related("owner").filter(
        pk__in=all_subject_ids,
        name__icontains=q,
    )[:6]
    class_matches = Subject.objects.filter(
        pk__in=all_subject_ids, class_level__icontains=q
    ).exclude(name__icontains=q)[:6]
    subject_items = [
        {
            "title": str(s),
            "subtitle": (
                f"shared by @{s.owner.username}"
                if s.owner_id != request.user.id
                else "your subject"
            ),
            "icon": "\U0001f4da",
            "url": (
                reverse("subject-viewer", args=[s.pk])
                if s.pk in own_subject_ids
                else reverse("shared-open", args=[subject_shares[s.pk]])
            ),
        }
        for s in list(subjects) + list(class_matches)
    ]
    if subject_items:
        groups.append({"label": "Subjects", "items": subject_items[:6]})

    topics = Topic.objects.select_related("subject", "subject__owner").filter(
        Q(subject_id__in=own_subject_ids)
        | Q(subject_id__in=subject_shares)
        | Q(pk__in=topic_shares),
        name__icontains=q,
    )[:8]
    topic_items = [
        {
            "title": t.name,
            "subtitle": str(t.subject),
            "icon": "\U0001f5c2\ufe0f",
            "url": topic_url(t.pk, t.subject_id),
        }
        for t in topics
    ]
    if topic_items:
        groups.append({"label": "Topics", "items": topic_items})

    documents = (
        Material.objects.select_related("topic", "topic__subject")
        .filter(material_scope & Q(title__icontains=q))[:8]
    )
    doc_items = [
        {
            "title": d.title,
            "subtitle": f"{d.topic.name} \u00b7 {d.get_file_type_display()}",
            "icon": d.icon,
            "url": doc_url(d),
        }
        for d in documents
    ]
    if doc_items:
        groups.append({"label": "Documents", "items": doc_items})

    passage_rows = (
        MaterialTextIndex.objects.select_related(
            "material", "material__topic", "material__topic__subject"
        )
        .filter(
            Q(material__topic__subject_id__in=all_subject_ids)
            | Q(material__topic_id__in=topic_shares)
            | Q(material_id__in=material_shares)
        )
        .exclude(body="")
        .filter(body__icontains=q)[:30]
    )
    passage_items = []
    for row in passage_rows:
        material = row.material
        passage_items.append(
            {
                "title": material.title,
                "subtitle": f"{material.topic.name} \u00b7 inside the document",
                "icon": material.icon,
                "url": doc_url(material),
                "snippet": _snippet_around(row.body, q),
            }
        )
        if len(passage_items) >= 6:
            break
    if passage_items:
        groups.append({"label": "Inside documents", "items": passage_items})

    return JsonResponse({"q": q, "groups": groups})


def protected_media(request, path):
    """
    Serve MEDIA files with permission checks for sensitive material files.
    - avatars/ are public (profile pictures)
    - materials/ and converted/ require owner or unlocked share
    - other paths denied
    """
    import mimetypes

    from django.core.files.storage import default_storage

    # Normalize path
    # Prevent directory traversal
    if ".." in path or path.startswith("/"):
        raise Http404

    def serve(stored_path):
        """Stream a stored file without loading it wholly into memory.

        The previous implementation read every byte into a BytesIO (on
        Vercel that meant the Postgres blob was copied two/three times),
        which made large PDFs time out or OOM the function. FileResponse
        now streams the storage handle in chunks. Active content types
        (SVG/HTML/…) are forced to download with a sandbox policy so an
        uploaded file can never execute script in this origin; PDFs and
        images are served inline so the viewer's <embed>/<img> can show
        them.
        """
        if not default_storage.exists(stored_path):
            raise Http404
        ctype, _ = mimetypes.guess_type(stored_path)
        ext = os.path.splitext(stored_path)[1].lower()
        force_download = ext in {".svg", ".html", ".htm", ".xhtml", ".xml", ".js"}
        response = FileResponse(
            default_storage.open(stored_path, "rb"),
            content_type=ctype or "application/octet-stream",
            as_attachment=force_download,
            filename=os.path.basename(stored_path),
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Storage names are unique per upload, so short private caching is
        # safe and keeps repeated viewer/combined-viewer loads fast.
        response.headers["Cache-Control"] = "private, max-age=300"
        if force_download:
            response.headers["Content-Security-Policy"] = "sandbox"
        return response

    # Public avatars - allow any authenticated user; anon gets 404 to avoid enumeration
    # Actually avatars are shown in share lists (need to be visible to any logged-in user)
    if path.startswith("avatars/"):
        # Avatars are displayed to logged-in users (share lists, nav);
        # anonymous requests get a 404 so they can't be enumerated.
        if not request.user.is_authenticated:
            raise Http404
        return serve(path)

    # For material files, enforce permission
    if path.startswith("materials/") or path.startswith("converted/"):
        # Find material by file field
        material = (
            Material.objects.filter(Q(file=path) | Q(converted_pdf=path))
            .select_related("topic__subject", "owner")
            .first()
        )
        if not material:
            # Fallback: try to find by basename? but strict
            raise Http404
        # Check permission
        user = request.user
        if not user.is_authenticated:
            raise Http404
        if material.owner_id == user.id:
            # Owner can always access
            pass
        else:
            has_access = (
                SharedAccess.objects.filter(shared_with=user)
                .filter(Q(password="") | Q(unlocked_at__isnull=False))
                .filter(
                    Q(subject_id=material.topic.subject_id)
                    | Q(topic_id=material.topic_id)
                    | Q(material_id=material.pk)
                )
                .exists()
            )
            if not has_access:
                raise Http404
        return serve(path)

    # For any other media path, deny (or serve only if authenticated and file exists - but be safe)
    raise Http404
