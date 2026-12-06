import logging

from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver

from .ai import extract_file_text
from .models import Material, MaterialTextIndex

logger = logging.getLogger(__name__)

# On serverless/Vercel the upload request itself is time-boxed, so heavy
# text extraction for large files must not run inline during the upload:
# a timeout there makes a successful upload look failed (and invites
# duplicate retries). Large files are indexed lazily instead (the global
# search backfills missing indexes), and AI answers always extract live.
SYNC_INDEX_MAX_BYTES_ON_VERCEL = 2_000_000


def index_material(material):
    """Extract and store the searchable text of a material (best effort).

    Never raises: indexing runs from a post_save signal inside the upload
    request, so a failure here must not turn a saved upload into a 500.
    """
    try:
        body = extract_file_text(material)
    except Exception:
        logger.exception("Failed to extract text for material %s", material.pk)
        body = ""
    try:
        MaterialTextIndex.objects.update_or_create(
            material=material, defaults={"body": body}
        )
    except Exception:
        logger.exception("Failed to index text for material %s", material.pk)


@receiver(post_save, sender=Material)
def index_material_on_save(sender, instance, **kwargs):
    # Re-indexing on every save re-read the whole file from storage (on
    # Vercel: a full blob load) for unrelated writes such as a title-only
    # update or the converted-PDF bookkeeping save. Only file changes count.
    update_fields = kwargs.get("update_fields")
    file_fields = {"file", "converted_pdf", "external_file_id", "converted_external_file_id"}
    if update_fields is not None and not (file_fields & set(update_fields)):
        return
    if getattr(settings, "ON_VERCEL", False):
        try:
            if instance.is_cloud:
                size = instance.external_size or 0
            else:
                size = instance.file.size if instance.file else 0
        except Exception:
            size = 0
        if size and size > SYNC_INDEX_MAX_BYTES_ON_VERCEL:
            logger.info(
                "Skipping inline indexing for large Vercel upload %s (%s bytes); "
                "it will be backfilled lazily by search.",
                instance.pk,
                size,
            )
            return
    index_material(instance)
