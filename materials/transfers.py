"""Google Drive transfers for shared cloud documents.

Sharing a cloud document copies it from the sender's Drive into the
receiver's ``StudyHub/Shared/<sender>/<collection>/`` folder:

- no-password shares are queued the moment the share is created;
- password-protected shares stay ``pending_password`` — no Drive call of any
  kind is made — until the receiver enters the password and unlocks the
  share, at which point the whole batch is queued;
- shares to users who haven't connected Drive yet stay
  ``pending_connection`` and queue automatically when they connect.

Transfers are processed a few-at-a-time from a polling endpoint (see
``process_queued_transfers``) so they work on serverless hosting without a
background worker. The preferred path is a native Drive copy (grant the
receiver temporary reader permission, copy as the receiver, then remove the
permission); if Drive rejects that under the ``drive.file`` scope, we fall
back to streaming the bytes from the sender's Drive straight into a
resumable upload in the receiver's folder. Either way StudyHub never stores
the document.
"""

import logging
import mimetypes
import os

from django.utils import timezone

from .google_drive import (
    GoogleDriveError,
    drive_client_for,
    ensure_shared_collection_folder,
    ensure_topic_folder,
)
from .models import CloudAccount, Material, SharedAccess

logger = logging.getLogger(__name__)


def cloud_account_for_user(user):
    try:
        return user.cloud_account
    except CloudAccount.DoesNotExist:
        return None


def queue_share_for_transfer(share):
    """(Re)compute a share's transfer state after creation/unlock/connect.

    No-ops for legacy local documents and for shares already transferred or
    saved into the receiver's main folder.
    """
    material = share.material
    if material is None or not material.is_cloud:
        return share
    if share.transfer_status in ("transferred", "saved_to_main"):
        return share
    receiver_account = cloud_account_for_user(share.shared_with)
    if share.password and share.unlocked_at is None:
        # Password gate: nothing is copied (and no permission granted) until
        # the receiver unlocks the share.
        share.transfer_status = "pending_password"
    elif receiver_account is None:
        share.transfer_status = "pending_connection"
    else:
        if share.transfer_status == "pending_password" and share.unlocked_at is None:
            share.transfer_status = "pending_password"
        else:
            share.transfer_status = "queued"
    share.transfer_account = receiver_account
    share.save(update_fields=["transfer_status", "transfer_account"])
    return share


def queue_pending_connection_transfers(user):
    """After a user connects Drive, queue everything waiting for them."""
    shares = SharedAccess.objects.filter(
        shared_with=user, transfer_status="pending_connection"
    ).select_related("material")
    count = 0
    for share in shares:
        if share.material and share.material.is_cloud:
            queue_share_for_transfer(share)
            count += 1
    return count


def remaining_transfers(user):
    return SharedAccess.objects.filter(
        shared_with=user,
        transfer_status__in=("queued", "transferring", "failed"),
    ).count()


def copy_cloud_file(source_account, source_file_id, dest_account, dest_folder_id, name):
    """Copy one Drive file between accounts; returns the new file resource.

    Within one account the user's own token can copy the picked file directly
    (the common "Import from Google Drive" case). Across accounts the source
    owner grants the destination user temporary reader access, the
    destination copies the file into their own folder, and the temporary
    permission is removed. Falls back to a streamed relay (sender download
    -> resumable upload) when Drive refuses.
    """
    receiver_email = dest_account.provider_email
    permission_id = ""
    source_client = drive_client_for(source_account)
    dest_client = drive_client_for(dest_account)
    copied = None
    if source_account.pk == dest_account.pk:
        # Same Drive/user: no permission dance is needed (and sharing a file
        # with its own owner can be rejected by Drive).
        try:
            copied = dest_client.copy_file(source_file_id, dest_folder_id, name=name)
        except Exception as exc:
            logger.info("Direct Drive copy failed (%s); relaying instead", exc)
            copied = None
    else:
        try:
            if receiver_email:
                try:
                    permission_id = source_client.create_reader_permission(
                        source_file_id, receiver_email
                    )
                except Exception as exc:
                    # The file may already be accessible to the receiver;
                    # still attempt the copy before falling back.
                    logger.info("Could not grant temporary Drive access (%s)", exc)
            try:
                copied = dest_client.copy_file(source_file_id, dest_folder_id, name=name)
            except Exception as exc:
                logger.info("Native Drive copy failed (%s); relaying instead", exc)
                copied = None
        finally:
            if permission_id:
                try:
                    source_client.delete_permission(source_file_id, permission_id)
                except Exception:
                    logger.warning(
                        "Could not remove temporary Drive permission %s",
                        permission_id,
                        exc_info=True,
                    )
    if copied and copied.get("id"):
        return copied
    # Relay fallback: stream sender → receiver without storing anything.
    response = source_client.download_response(source_file_id)
    try:
        size = int(response.headers.get("Content-Length") or 0)
        # iter_content yields chunks; requests can stream that as the body.
        stream = response.iter_content(256 * 1024)
        return dest_client.upload_stream_to_folder(
            stream,
            size,
            name or "file",
            dest_folder_id,
            content_type=response.headers.get("Content-Type"),
        )
    finally:
        response.close()


def _transfer_one(share):
    material = share.material
    sender_account = cloud_account_for_user(share.shared_by) or material.cloud_account
    receiver_account = cloud_account_for_user(share.shared_with)
    if sender_account is None or receiver_account is None:
        raise GoogleDriveError("Google Drive isn't connected for both users yet.")

    share.transfer_status = "transferring"
    share.transfer_attempts += 1
    share.transfer_error = ""
    share.save(
        update_fields=["transfer_status", "transfer_attempts", "transfer_error"]
    )

    dest_folder_id = ensure_shared_collection_folder(share)
    filename = material.source_name or f"{material.title}"
    copied = copy_cloud_file(
        sender_account,
        material.external_file_id,
        receiver_account,
        dest_folder_id,
        filename,
    )
    share.transferred_file_id = copied.get("id", "")
    share.transferred_folder_id = dest_folder_id
    share.transfer_account = receiver_account

    if material.converted_external_file_id:
        converted_name = (
            material.converted_external_name
            or os.path.splitext(filename)[0] + ".pdf"
        )
        converted = copy_cloud_file(
            sender_account,
            material.converted_external_file_id,
            receiver_account,
            dest_folder_id,
            converted_name,
        )
        share.transferred_converted_file_id = converted.get("id", "")

    share.transfer_status = "transferred"
    share.transferred_at = timezone.now()
    share.save(
        update_fields=[
            "transfer_status",
            "transferred_file_id",
            "transferred_converted_file_id",
            "transferred_folder_id",
            "transfer_account",
            "transferred_at",
            "transfer_error",
        ]
    )
    return share


def process_queued_transfers(user, limit=3):
    """Process up to ``limit`` queued transfers TO ``user``.

    Returns a small status dict for the polling endpoint. Failures are
    recorded on the share (status=failed) instead of raising, so one bad
    file never blocks the rest of the batch.
    """
    shares = list(
        SharedAccess.objects.filter(
            shared_with=user, transfer_status__in=("queued", "failed")
        )
        .select_related("material", "shared_by", "shared_with")
        .order_by("created_at", "pk")[:limit]
    )
    processed = 0
    for share in shares:
        if not share.material or not share.material.is_cloud:
            if share.transfer_status != "not_applicable":
                share.transfer_status = "not_applicable"
                share.save(update_fields=["transfer_status"])
            continue
        if share.password and share.unlocked_at is None:
            share.transfer_status = "pending_password"
            share.save(update_fields=["transfer_status"])
            continue
        try:
            _transfer_one(share)
            processed += 1
        except Exception as exc:  # noqa: BLE001 — recorded, not raised
            logger.exception("Drive transfer failed for share %s", share.pk)
            share.transfer_status = "failed"
            share.transfer_error = str(exc)[:1000]
            share.save(update_fields=["transfer_status", "transfer_error"])
    return {
        "processed": processed,
        "remaining": remaining_transfers(user),
        "pending_password": SharedAccess.objects.filter(
            shared_with=user, transfer_status="pending_password"
        ).count(),
        "pending_connection": SharedAccess.objects.filter(
            shared_with=user, transfer_status="pending_connection"
        ).count(),
    }


def cleanup_shared_copies(shares):
    """Delete receiver-side Drive copies when a share is revoked/removed.

    Copies the receiver already saved into My Documents are the receiver's
    own files and are deliberately left alone.
    """
    for share in shares:
        if share.transfer_status == "saved_to_main":
            continue
        if not share.transferred_file_id:
            continue
        account = share.transfer_account or cloud_account_for_user(share.shared_with)
        if account is None:
            continue
        client = drive_client_for(account)
        for file_id in (
            share.transferred_file_id,
            share.transferred_converted_file_id,
        ):
            if file_id:
                try:
                    client.delete_file(file_id)
                except Exception:
                    logger.warning(
                        "Could not delete transferred Drive file %s", file_id,
                        exc_info=True,
                    )


def migrate_local_materials(user):
    """Upload a user's legacy local documents into their Google Drive.

    Returns (migrated, failed). The local copy is deleted only after the
    Drive upload verifies, so a failure mid-migration never loses a file.
    """
    account = cloud_account_for_user(user)
    if account is None:
        raise GoogleDriveError("Connect Google Drive before migrating documents.")
    client = drive_client_for(account)
    migrated = failed = 0
    materials = Material.objects.filter(owner=user).exclude(
        storage_provider="google_drive"
    )
    for material in materials:
        try:
            folder_id = ensure_topic_folder(material.topic)
            if material.file:
                with material.file.open("rb") as handle:
                    data_size = material.file.size
                    meta = client.upload_stream_to_folder(
                        handle,
                        data_size,
                        os.path.basename(material.file.name),
                        folder_id,
                        content_type=mimetypes.guess_type(material.file.name)[0],
                    )
                material.external_file_id = meta.get("id", "")
                material.external_name = meta.get("name") or os.path.basename(
                    material.file.name
                )
                material.external_mime_type = meta.get("mimeType", "")
                material.external_size = int(meta.get("size") or data_size or 0)
            if material.converted_pdf:
                with material.converted_pdf.open("rb") as handle:
                    converted_meta = client.upload_stream_to_folder(
                        handle,
                        material.converted_pdf.size,
                        os.path.basename(material.converted_pdf.name),
                        folder_id,
                        content_type="application/pdf",
                    )
                material.converted_external_file_id = converted_meta.get("id", "")
                material.converted_external_name = converted_meta.get("name", "")
            if not material.external_file_id:
                raise GoogleDriveError("Drive upload didn't return a file.")
            material.storage_provider = "google_drive"
            material.cloud_account = account
            material.save(
                update_fields=[
                    "storage_provider",
                    "external_file_id",
                    "external_name",
                    "external_mime_type",
                    "external_size",
                    "cloud_account",
                    "converted_external_file_id",
                    "converted_external_name",
                ]
            )
            # Now that the Drive copy is verified, drop the server copies.
            if material.file:
                material.file.delete(save=False)
            if material.converted_pdf:
                material.converted_pdf.delete(save=False)
            material.file = None
            material.converted_pdf = None
            material.save(update_fields=["file", "converted_pdf"])
            migrated += 1
        except Exception:
            failed += 1
            logger.exception("Migration to Drive failed for material %s", material.pk)
    return migrated, failed
