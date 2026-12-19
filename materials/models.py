import os

from django.conf import settings
import uuid
from django.db import models
from django.urls import reverse


def material_upload_path(instance, filename):
    return (
        f"materials/user_{instance.owner_id}/"
        f"subject_{instance.topic.subject_id}/{filename}"
    )


FILE_TYPE_CHOICES = [
    ("pdf", "PDF"),
    ("image", "Image"),
    ("doc", "Document"),
    ("slide", "Presentation"),
    ("other", "Other"),
]

EXTENSION_MAP = {
    ".pdf": "pdf",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".bmp": "image",
    ".svg": "image",
    ".doc": "doc",
    ".docx": "doc",
    ".txt": "doc",
    ".rtf": "doc",
    ".odt": "doc",
    ".ppt": "slide",
    ".pptx": "slide",
    ".odp": "slide",
}


class Subject(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="subjects"
    )
    name = models.CharField(max_length=120)
    class_level = models.CharField(max_length=50)
    color = models.CharField(max_length=7, default="#6366f1")
    # Custom dashboard order (0-based); ties fall back to class/name so
    # existing subjects keep their original layout after the migration.
    order = models.PositiveIntegerField(default=0)
    # Folder in the owner's Google Drive (StudyHub/My Documents/<subject>/),
    # created lazily; blank until the owner connects Drive and uses it.
    google_folder_id = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("owner", "name", "class_level")
        ordering = ["order", "class_level", "name"]

    def __str__(self):
        return f"{self.name} ({self.class_level})"


class Topic(models.Model):
    subject = models.ForeignKey(
        Subject, on_delete=models.CASCADE, related_name="topics"
    )
    name = models.CharField(max_length=200)
    order = models.PositiveIntegerField(default=0)
    # Folder in the owner's Google Drive (…/<subject>/<topic>/), created lazily.
    google_folder_id = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("subject", "name")
        ordering = ["order", "created_at"]

    def __str__(self):
        return self.name


class GoogleDriveAppConfig(models.Model):
    """The deployment's Google OAuth client (app-level, singleton pk=1).

    Every user connects their OWN Google account with this one OAuth client;
    refresh tokens are then stored per-user on CloudAccount. Configurable
    from the staff setup page (/integrations/google/setup/) so production
    deployments don't need env-var changes + restarts; env vars
    (GOOGLE_DRIVE_CLIENT_ID/SECRET, GOOGLE_PICKER_API_KEY/APP_ID) still work
    as fallbacks.
    """

    client_id = models.CharField(max_length=255, blank=True, default="")
    client_secret_encrypted = models.TextField(blank=True, default="")
    picker_api_key = models.CharField(max_length=255, blank=True, default="")
    picker_app_id = models.CharField(max_length=64, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return "Google Drive app configuration"

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def set_client_secret(self, raw_secret):
        from .google_drive import encrypt_text

        self.client_secret_encrypted = encrypt_text(raw_secret) if raw_secret else ""

    def get_client_secret(self):
        from .google_drive import decrypt_text

        return decrypt_text(self.client_secret_encrypted)


class CloudAccount(models.Model):
    """A user's connected Google Drive account.

    The refresh token is stored encrypted (see materials/google_drive.py);
    access tokens are short-lived and kept only in the cache. The folder IDs
    point at the StudyHub tree the app creates in the user's Drive:
    ``StudyHub/`` → ``My Documents/`` (own library) and ``Shared/`` (copies
    received from other users).
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cloud_account"
    )
    provider_email = models.EmailField(max_length=254, blank=True, default="")
    provider_account_id = models.CharField(max_length=128, blank=True, default="")
    refresh_token_encrypted = models.TextField(blank=True, default="")
    scopes = models.CharField(max_length=500, blank=True, default="")
    root_folder_id = models.CharField(max_length=128, blank=True, default="")
    main_folder_id = models.CharField(max_length=128, blank=True, default="")
    shared_folder_id = models.CharField(max_length=128, blank=True, default="")
    connected_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["connected_at"]

    def __str__(self):
        return f"Google Drive ({self.provider_email or self.user.username})"

    def set_refresh_token(self, raw_token):
        from .google_drive import encrypt_text

        self.refresh_token_encrypted = encrypt_text(raw_token) if raw_token else ""

    def get_refresh_token(self):
        from .google_drive import decrypt_text

        return decrypt_text(self.refresh_token_encrypted)

    def get_access_token(self, force_refresh=False):
        from .google_drive import get_access_token_for_account

        return get_access_token_for_account(self, force_refresh=force_refresh)


class DriveUploadSession(models.Model):
    """An in-progress chunked upload into a user's Google Drive.

    Only the resumable session URI and byte offset are stored here; file
    bytes pass through a request in memory and are never saved by StudyHub.
    The session URI is a credential, so it is encrypted at rest like refresh
    tokens.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="drive_upload_sessions",
    )
    topic = models.ForeignKey(
        Topic, on_delete=models.CASCADE, related_name="drive_upload_sessions"
    )
    cloud_account = models.ForeignKey(
        CloudAccount, on_delete=models.CASCADE, related_name="upload_sessions"
    )
    filename = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=150, blank=True, default="")
    size = models.PositiveBigIntegerField()
    folder_id = models.CharField(max_length=128)
    upload_uri_encrypted = models.TextField()
    next_offset = models.PositiveBigIntegerField(default=0)
    file_id = models.CharField(max_length=128, blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.filename} ({self.next_offset}/{self.size})"

    def set_upload_uri(self, raw_uri):
        from .google_drive import encrypt_text

        self.upload_uri_encrypted = encrypt_text(raw_uri) if raw_uri else ""

    def get_upload_uri(self):
        from .google_drive import decrypt_text

        return decrypt_text(self.upload_uri_encrypted)


STORAGE_PROVIDER_CHOICES = [
    ("local", "Local (legacy, pre-migration)"),
    ("google_drive", "Google Drive"),
]


class Material(models.Model):
    topic = models.ForeignKey(
        Topic, on_delete=models.CASCADE, related_name="materials"
    )
    # Custom in-topic order (0-based). Existing rows default to 0 and still
    # fall back to uploaded_at, so the migration preserves their old order.
    order = models.PositiveIntegerField(default=0)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="materials"
    )
    title = models.CharField(max_length=200)
    # Legacy local file. New uploads go to Google Drive (see views); this
    # stays populated only for documents not yet migrated to Drive.
    file = models.FileField(upload_to=material_upload_path, blank=True, null=True)
    file_type = models.CharField(max_length=10, choices=FILE_TYPE_CHOICES)
    converted_pdf = models.FileField(
        upload_to="converted/", blank=True, null=True
    )
    # ── Cloud storage (Google Drive) ────────────────────────────────────
    storage_provider = models.CharField(
        max_length=20, choices=STORAGE_PROVIDER_CHOICES, default="local", db_index=True
    )
    external_file_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    external_name = models.CharField(max_length=255, blank=True, default="")
    external_mime_type = models.CharField(max_length=150, blank=True, default="")
    external_size = models.PositiveBigIntegerField(null=True, blank=True)
    cloud_account = models.ForeignKey(
        CloudAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="materials",
    )
    converted_external_file_id = models.CharField(
        max_length=128, blank=True, default=""
    )
    converted_external_name = models.CharField(max_length=255, blank=True, default="")
    # Drive-native "anyone with the link" share (permissions.create). Only the
    # anyone-permission is tracked here so it can be revoked; per-email shares
    # are created on the owner's Drive but managed in Drive itself.
    drive_permission_id = models.CharField(max_length=128, blank=True, default="")
    drive_web_view_link = models.CharField(max_length=500, blank=True, default="")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "uploaded_at", "id"]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.file_type:
            ext = os.path.splitext(self.source_name)[1].lower()
            self.file_type = EXTENSION_MAP.get(ext, "other")
        # New documents land at the end of their topic's custom order.
        if self._state.adding and not self.order:
            highest = Material.objects.filter(topic_id=self.topic_id).aggregate(
                highest=models.Max("order")
            )["highest"]
            self.order = 0 if highest is None else highest + 1
        super().save(*args, **kwargs)

    @property
    def is_cloud(self):
        return self.storage_provider == "google_drive" and bool(self.external_file_id)

    @property
    def source_name(self):
        """Original filename whether the bytes live locally or in Drive."""
        if self.external_name:
            return self.external_name
        if self.file:
            return os.path.basename(self.file.name)
        return ""

    @property
    def has_converted_pdf(self):
        return bool(self.converted_pdf) or bool(self.converted_external_file_id)

    @property
    def viewer_url(self):
        """URL the combined/shared viewers should preview for this material."""
        if self.is_cloud:
            kind = "converted" if (
                self.converted_external_file_id and self.file_type != "pdf"
            ) else "file"
            return f"{reverse('material-stream', args=[self.pk])}?kind={kind}"
        if self.file_type == "pdf":
            return self.file.url if self.file else ""
        if self.converted_pdf:
            return self.converted_pdf.url
        return self.file.url if self.file else ""

    @property
    def download_url(self):
        if self.is_cloud:
            return f"{reverse('material-stream', args=[self.pk])}?kind=file&download=1"
        return self.file.url if self.file else ""

    @property
    def icon(self):
        return {
            "pdf": "📕",
            "image": "🖼️",
            "doc": "📄",
            "slide": "📊",
            "other": "📎",
        }.get(self.file_type, "📎")


class MaterialTextIndex(models.Model):
    material = models.OneToOneField(
        Material, on_delete=models.CASCADE, related_name="text_index"
    )
    body = models.TextField(default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["material__uploaded_at"]

    def __str__(self):
        return f"Text index for {self.material}"


TRANSFER_STATUS_CHOICES = [
    ("not_applicable", "Not applicable (legacy/local document)"),
    ("pending_password", "Waiting for the receiver to enter the password"),
    ("pending_connection", "Waiting for the receiver to connect Google Drive"),
    ("queued", "Queued for transfer to the receiver's Drive"),
    ("transferring", "Transferring to the receiver's Drive"),
    ("transferred", "Copied into the receiver's Shared folder"),
    ("failed", "Transfer failed"),
    ("saved_to_main", "Saved into the receiver's My Documents"),
]


class SharedAccess(models.Model):
    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="shares",
        null=True,
        blank=True,
    )
    topic = models.ForeignKey(
        Topic,
        on_delete=models.CASCADE,
        related_name="shares",
        null=True,
        blank=True,
    )
    material = models.ForeignKey(
        "Material", on_delete=models.CASCADE, related_name="shares", null=True, blank=True
    )
    shared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="shares_given"
    )
    shared_with = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="shares_received",
    )
    password = models.CharField(max_length=128, blank=True)
    password_group = models.UUIDField(
        default=uuid.uuid4, null=True, blank=True, editable=False
    )
    group_title = models.CharField(max_length=200, blank=True, default="")
    unlocked_at = models.DateTimeField(null=True, blank=True)
    # ── Google Drive transfer to the receiver (cloud documents only) ────
    # A password-protected share copies NOTHING into the receiver's Drive
    # until the password is entered (status stays pending_password); a
    # no-password share is queued immediately. The copy lands in the
    # receiver's StudyHub/Shared/<sender>/<collection>/ folder.
    transfer_status = models.CharField(
        max_length=20,
        choices=TRANSFER_STATUS_CHOICES,
        default="not_applicable",
        db_index=True,
    )
    transferred_file_id = models.CharField(max_length=128, blank=True, default="")
    transferred_converted_file_id = models.CharField(
        max_length=128, blank=True, default=""
    )
    transferred_folder_id = models.CharField(max_length=128, blank=True, default="")
    provider_permission_id = models.CharField(max_length=128, blank=True, default="")
    transfer_account = models.ForeignKey(
        CloudAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="received_transfers",
    )
    transfer_error = models.TextField(blank=True, default="")
    transfer_attempts = models.PositiveIntegerField(default=0)
    transferred_at = models.DateTimeField(null=True, blank=True)
    saved_to_main_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(subject__isnull=False, topic__isnull=True, material__isnull=True)
                    | models.Q(subject__isnull=True, topic__isnull=False, material__isnull=True)
                    | models.Q(subject__isnull=True, topic__isnull=True, material__isnull=False)
                ),
                name="sharedaccess_exactly_one_target",
            ),
            models.UniqueConstraint(
                fields=["shared_with", "subject"],
                condition=models.Q(subject__isnull=False),
                name="unique_subject_share_per_user",
            ),
            models.UniqueConstraint(
                fields=["shared_with", "topic"],
                condition=models.Q(topic__isnull=False),
                name="unique_topic_share_per_user",
            ),
            models.UniqueConstraint(
                fields=["shared_with", "material"],
                condition=models.Q(material__isnull=False),
                name="unique_material_share_per_user",
            ),
        ]
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.shared_by} -> {self.shared_with}: {self.target_title}"

    @property
    def target(self):
        return self.subject or self.topic or self.material

    @property
    def target_kind(self):
        if self.subject_id: return "Subject"
        if self.topic_id: return "Topic"
        return "Document"

    @property
    def target_title(self):
        if self.subject:
            return f"{self.subject.name} ({self.subject.class_level})"
        if self.topic:
            return self.topic.name
        return self.material.title

    def set_password(self, raw_password):
        from django.contrib.auth.hashers import make_password

        self.password = make_password(raw_password) if raw_password else ""

    def check_password(self, raw_password):
        from django.contrib.auth.hashers import check_password

        return bool(raw_password) and check_password(raw_password, self.password)


class StoredBlob(models.Model):
    """Binary payload backing DatabaseStorage on read-only filesystems.

    Used only on Vercel. Locally, Django's default FileSystemStorage keeps
    writing files to MEDIA_ROOT exactly as before.
    """

    name = models.CharField(max_length=512, unique=True)
    content = models.BinaryField()
    size = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name
