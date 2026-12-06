"""Byte access for a Material, wherever its bytes live.

Local (legacy, pre-migration) materials read through their FileField; cloud
materials are streamed from the owner's Google Drive on demand and never
stored by StudyHub. AI extraction and DOC/PPT conversion both go through
``copy_material_to_path`` so they work identically for either backend.
"""

import os
import shutil

from .google_drive import GoogleDriveError, drive_client_for


def converted_source_name(material):
    if material.converted_external_name:
        return material.converted_external_name
    if material.converted_pdf:
        return os.path.basename(material.converted_pdf.name)
    return ""


def copy_material_to_path(material, dest_path, converted=False):
    """Copy a material's bytes (original, or its converted PDF) to a path."""
    if converted:
        if material.converted_external_file_id and material.is_cloud:
            _copy_cloud_to_path(
                cloud_account_for(material),
                material.converted_external_file_id,
                dest_path,
            )
            return dest_path
        field = material.converted_pdf
    else:
        if material.is_cloud:
            _copy_cloud_to_path(
                cloud_account_for(material), material.external_file_id, dest_path
            )
            return dest_path
        field = material.file

    if not field:
        raise FileNotFoundError("material has no file to copy")
    with field.open("rb") as src, open(dest_path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return dest_path


def _copy_cloud_to_path(account, file_id, dest_path):
    if account is None:
        raise GoogleDriveError(
            "Google Drive isn't connected for this document's owner."
        )
    response = drive_client_for(account).download_response(file_id)
    try:
        with open(dest_path, "wb") as dst:
            for chunk in response.iter_content(64 * 1024):
                if chunk:
                    dst.write(chunk)
    finally:
        response.close()
    return dest_path


def cloud_account_for(material):
    """The connected account whose token can read this material's bytes."""
    if material.cloud_account_id:
        return material.cloud_account
    try:
        return material.owner.cloud_account
    except Exception:
        return None
