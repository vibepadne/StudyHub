import os

from django.conf import settings
from rest_framework import serializers

from .models import EXTENSION_MAP, Material, Subject, Topic


class MaterialSerializer(serializers.ModelSerializer):
    topic_name = serializers.CharField(source="topic.name", read_only=True)
    subject_id = serializers.IntegerField(source="topic.subject_id", read_only=True)
    subject_name = serializers.CharField(source="topic.subject.name", read_only=True)
    icon = serializers.CharField(read_only=True)

    class Meta:
        model = Material
        fields = [
            "id", "topic", "topic_name", "subject_id", "subject_name",
            "order", "title", "file", "file_type", "icon", "uploaded_at",
            "storage_provider", "external_name", "external_size",
            "drive_web_view_link",
        ]
        read_only_fields = [
            "id", "order", "uploaded_at", "file_type",
            "storage_provider", "external_name", "external_size",
            "drive_web_view_link",
        ]
        # The API ``file`` is an upload *input* only: perform_create relays
        # the bytes straight into the user's Drive and creates a cloud
        # Material, so the field is never persisted (or exposed) locally.
        extra_kwargs = {"title": {"required": False}, "file": {"write_only": True}}

    def validate_file(self, value):
        # Reject here with a readable message instead of letting the file
        # die opaquely at the platform edge (Vercel's 4.5 MB body limit)
        # or travel into the database as an unsupported/executable type.
        if not value.size:
            raise serializers.ValidationError("The uploaded file is empty.")
        limit = getattr(settings, "MAX_UPLOAD_BYTES", 50 * 1024 * 1024)
        if value.size > limit:
            max_mb = limit / 1_000_000
            max_label = f"{max_mb:g}" if max_mb == int(max_mb) else f"{max_mb:.1f}"
            raise serializers.ValidationError(
                f"This file is too large to upload (max {max_label} MB). "
                "Compress it or split it into smaller files."
            )
        ext = os.path.splitext(value.name)[1].lower()
        if ext not in EXTENSION_MAP:
            allowed = ", ".join(sorted({e.lstrip(".") for e in EXTENSION_MAP}))
            raise serializers.ValidationError(
                f"Unsupported file type '{ext or '(none)'}'. Allowed: {allowed}."
            )
        return value


class TopicSerializer(serializers.ModelSerializer):
    material_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Topic
        fields = ["id", "subject", "name", "order", "material_count"]


class SubjectSerializer(serializers.ModelSerializer):
    topic_count = serializers.IntegerField(read_only=True, default=0)
    material_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Subject
        fields = [
            "id",
            "name",
            "class_level",
            "color",
            "order",
            "topic_count",
            "material_count",
        ]
        read_only_fields = ["order"]
