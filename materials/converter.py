import logging
import os
import tempfile
import uuid
from pathlib import Path

from django.core.files.base import ContentFile

logger = logging.getLogger(__name__)

WD_FORMAT_PDF = 17
PP_FORMAT_PDF = 32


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


def _store_converted(material, pdf_path):
    """Store a converted PDF: back into the owner's Drive folder for cloud
    materials, or through the configured storage backend for legacy ones."""
    with open(pdf_path, "rb") as handle:
        data = handle.read()
    if material.is_cloud:
        from .google_drive import drive_client_for, ensure_topic_folder
        from .material_files import cloud_account_for

        stem = Path(material.source_name).stem or "converted"

        account = cloud_account_for(material)
        client = drive_client_for(account)
        folder_id = ensure_topic_folder(material.topic)
        meta = client.upload_bytes_to_folder(
            data, f"{stem}.pdf", folder_id, content_type="application/pdf"
        )
        material.converted_external_file_id = meta.get("id", "")
        material.converted_external_name = meta.get("name", f"{stem}.pdf")
        material.save(
            update_fields=["converted_external_file_id", "converted_external_name"]
        )
        return material.converted_external_file_id
    name = f"converted/{uuid.uuid4().hex}.pdf"
    material.converted_pdf.save(name, ContentFile(data), save=False)
    material.save(update_fields=["converted_pdf"])
    return material.converted_pdf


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
    """Convert a .ppt/.pptx/.odp material to PDF using MS PowerPoint.

    Returns the saved converted_pdf FileField path, or None on failure.
    """
    if material.converted_pdf or material.converted_external_file_id:
        return material.converted_pdf or material.converted_external_file_id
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
