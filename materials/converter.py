import logging
import mimetypes
import os
import tempfile
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

WD_FORMAT_PDF = 17
PP_FORMAT_PDF = 32

SLIDE_MIME_BY_SUFFIX = {
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": (
        "application/vnd.openxmlformats-officedocument."
        "presentationml.presentation"
    ),
    ".odp": "application/vnd.oasis.opendocument.presentation",
}
SLIDE_SUFFIX_BY_MIME = {
    mime: suffix for suffix, mime in SLIDE_MIME_BY_SUFFIX.items()
}


def _materialize(material, directory):
    """Copy a material's bytes to a local temp path for COM automation.

    Works for local files and Google Drive materials alike (Drive bytes are
    streamed to the temp file, never stored by StudyHub).
    """
    from .material_files import copy_material_to_path

    suffix = Path(material.source_name).suffix or ""
    path = os.path.join(directory, f"source{suffix}")
    copy_material_to_path(material, path, converted=False)
    return path


def _store_converted_data(material, data):
    """Upload converted PDF bytes back into the owner's Drive folder."""
    if not material.is_cloud:
        return None
    from .google_drive import drive_client_for, ensure_topic_folder
    from .material_files import cloud_account_for

    account = cloud_account_for(material)
    if account is None:
        return None
    stem = Path(material.source_name).stem or "converted"
    name = f"{stem}.pdf"
    client = drive_client_for(account)
    folder_id = ensure_topic_folder(material.topic)
    meta = client.upload_bytes_to_folder(
        data, name, folder_id, content_type="application/pdf"
    )
    material.converted_external_file_id = meta.get("id", "")
    material.converted_external_name = meta.get("name") or name
    material.save(
        update_fields=["converted_external_file_id", "converted_external_name"]
    )
    return material.converted_external_file_id


def _store_converted(material, pdf_path):
    """Store a converted PDF back into the owner's Drive folder.

    Documents live in the owner's Google Drive, so a converted PDF is
    uploaded there too — never written to this server's storage. Legacy
    local materials are skipped (connect Drive and migrate them first).
    """
    if not material.is_cloud:
        return None
    with open(pdf_path, "rb") as handle:
        data = handle.read()
    return _store_converted_data(material, data)


def _convert_cloud_slide_to_pdf(material):
    """Convert a Drive-stored presentation to PDF using Google Drive.

    Google Drive imports PowerPoint/OpenDocument presentations as Google
    Slides and exports them to PDF, so cloud slides preview correctly on
    Linux/Vercel without MS PowerPoint. The temporary Slides file is removed
    right away; only the PDF remains in the owner's topic folder.
    """
    if not material.is_cloud or not material.external_file_id:
        return None
    from .google_drive import (
        GOOGLE_SLIDES_MIME,
        GoogleDriveError,
        drive_client_for,
        ensure_topic_folder,
    )
    from .material_files import cloud_account_for

    account = cloud_account_for(material)
    if account is None:
        return None
    client = drive_client_for(account)
    source_name = material.source_name or "slides"
    external_mime = (material.external_mime_type or "").strip()
    lower_mime = external_mime.lower()
    suffix = (
        Path(source_name).suffix.lower()
        or SLIDE_SUFFIX_BY_MIME.get(lower_mime)
        or ".pptx"
    )
    upload_name = (
        source_name if Path(source_name).suffix else f"{source_name}{suffix}"
    )
    fallback_mime = (
        "application/vnd.openxmlformats-officedocument."
        "presentationml.presentation"
    )
    source_mime = (
        (
            external_mime
            if external_mime and external_mime != "application/octet-stream"
            else ""
        )
        or SLIDE_MIME_BY_SUFFIX.get(suffix)
        or mimetypes.guess_type(upload_name)[0]
        or fallback_mime
    )
    if lower_mime == GOOGLE_SLIDES_MIME:
        # Already a native Google Slides file (e.g. a legacy import): export
        # it directly instead of downloading/re-uploading it.
        try:
            pdf_data = client.export_file(
                material.external_file_id, "application/pdf"
            )
            if not pdf_data:
                raise GoogleDriveError("Google Drive exported an empty PDF.")
            return _store_converted_data(material, pdf_data)
        except Exception:
            logger.warning(
                "Drive native Slides export failed for material %s",
                material.pk,
                exc_info=True,
            )
            return None
    response = None
    slides_id = ""
    try:
        folder_id = ensure_topic_folder(material.topic)
        response = client.download_response(material.external_file_id)
        size = int(material.external_size or 0)
        if size <= 0:
            try:
                size = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                size = 0
        converted = client.upload_stream_to_folder(
            response.iter_content(256 * 1024),
            size,
            upload_name,
            folder_id,
            content_type=source_mime,
            convert_to=GOOGLE_SLIDES_MIME,
        )
        slides_id = str(converted.get("id") or "")
        if not slides_id:
            raise GoogleDriveError(
                "Google Drive didn't return the converted presentation."
            )
        pdf_data = client.export_file(slides_id, "application/pdf")
        if not pdf_data:
            raise GoogleDriveError("Google Drive exported an empty PDF.")
        return _store_converted_data(material, pdf_data)
    except Exception:
        logger.warning(
            "Drive slide preview conversion failed for material %s",
            material.pk,
            exc_info=True,
        )
        return None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        if slides_id:
            try:
                client.delete_file(slides_id)
            except Exception:
                logger.warning(
                    "Could not remove temporary converted Slides file %s",
                    slides_id,
                    exc_info=True,
                )


def convert_doc_to_pdf(material):
    """Convert a .doc/.docx material to PDF using MS Word.

    Returns the saved converted_pdf FileField path, or None on failure.
    Conversion is best-effort: MS Word is Windows-only, so it is simply
    skipped on Linux/Vercel and in CI.
    """
    if material.converted_pdf or material.converted_external_file_id:
        return material.converted_pdf or material.converted_external_file_id
    if os.name != "nt":
        # MS Office COM automation only exists on Windows; fail fast on
        # Linux/Vercel instead of paying an import attempt per material.
        return None

    try:
        import win32com.client

        pythoncom = __import__("pythoncom")
    except Exception:
        logger.info("DOC->PDF conversion unavailable on this platform")
        return None

    word = None
    doc = None
    with tempfile.TemporaryDirectory() as workdir:
        try:
            src_abs = _materialize(material, workdir)
            out_abs = os.path.join(workdir, f"{uuid.uuid4().hex}.pdf")
            pythoncom.CoInitialize()
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            doc = word.Documents.Open(src_abs, ReadOnly=True)
            doc.SaveAs2(out_abs, FileFormat=WD_FORMAT_PDF)
            doc.Close(False)
            doc = None
            return _store_converted(material, out_abs)
        except Exception:
            logger.exception("DOC->PDF conversion failed for material %s", material.pk)
            return None
        finally:
            try:
                if doc is not None:
                    doc.Close(False)
            except Exception:
                pass
            try:
                if word is not None:
                    word.Quit()
            except Exception:
                pass


def convert_ppt_to_pdf(material):
    """Convert a .ppt/.pptx/.odp material to PDF.

    Cloud materials convert through the owner's Google Drive (works on
    Linux/Vercel without MS PowerPoint); legacy local materials fall back to
    MS PowerPoint COM on Windows. Returns the saved converted PDF
    reference/path, or None on failure.
    """
    if material.converted_pdf or material.converted_external_file_id:
        return material.converted_pdf or material.converted_external_file_id
    if material.is_cloud:
        # Cloud documents are converted through Drive on every platform;
        # don't fall back to desktop Office COM automation for them.
        return _convert_cloud_slide_to_pdf(material)
    if os.name != "nt":
        return None

    try:
        import win32com.client

        pythoncom = __import__("pythoncom")
    except Exception:
        logger.info("PPT->PDF conversion unavailable on this platform")
        return None

    ppt = None
    pres = None
    with tempfile.TemporaryDirectory() as workdir:
        try:
            src_abs = _materialize(material, workdir)
            out_abs = os.path.join(workdir, f"{uuid.uuid4().hex}.pdf")
            pythoncom.CoInitialize()
            ppt = win32com.client.DispatchEx("PowerPoint.Application")
            pres = ppt.Presentations.Open(
                src_abs, ReadOnly=True, Untitled=False, WithWindow=False
            )
            pres.SaveAs(out_abs, PP_FORMAT_PDF)
            pres.Close()
            pres = None
            return _store_converted(material, out_abs)
        except Exception:
            logger.exception("PPT->PDF conversion failed for material %s", material.pk)
            return None
        finally:
            try:
                if pres is not None:
                    pres.Close()
            except Exception:
                pass
            try:
                if ppt is not None:
                    ppt.Quit()
            except Exception:
                pass
