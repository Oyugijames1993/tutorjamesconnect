
import codecs
import os
import zipfile

import filetype


# Application upload limits
SIZE_LIMITS = {
    "image": 5 * 1024 * 1024,
    "audio": 16 * 1024 * 1024,
    "video": 16 * 1024 * 1024,
    "document": 100 * 1024 * 1024,
}


# Explicitly supported extensions and their expected categories.
ALLOWED_FORMATS = {
    # Images
    "jpg": ("image/jpeg", "image"),
    "jpeg": ("image/jpeg", "image"),
    "png": ("image/png", "image"),

    # Audio
    "aac": ("audio/aac", "audio"),
    "mp3": ("audio/mpeg", "audio"),
    "m4a": ("audio/mp4", "audio"),
    "ogg": ("audio/ogg", "audio"),
    "amr": ("audio/amr", "audio"),

    # Video
    "mp4": ("video/mp4", "video"),
    "3gp": ("video/3gpp", "video"),

    # Documents
    "pdf": ("application/pdf", "document"),
    "docx": (
        "application/vnd.openxmlformats-officedocument."
        "wordprocessingml.document",
        "document",
    ),
    "xlsx": (
        "application/vnd.openxmlformats-officedocument."
        "spreadsheetml.sheet",
        "document",
    ),
    "pptx": (
        "application/vnd.openxmlformats-officedocument."
        "presentationml.presentation",
        "document",
    ),
    "rtf": ("application/rtf", "document"),
    "txt": ("text/plain", "document"),
}


def _validate_text_file(uploaded_file):
    """
    Confirm that a .txt file contains valid UTF-8 text.
    Reject binary content and invalid encoding.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("strict")

    uploaded_file.seek(0)

    try:
        while True:
            chunk = uploaded_file.read(64 * 1024)

            if not chunk:
                break

            if b"\x00" in chunk:
                return False

            decoder.decode(chunk)

        decoder.decode(b"", final=True)

    except UnicodeDecodeError:
        return False

    finally:
        uploaded_file.seek(0)

    return True


def _get_office_zip_format(uploaded_file):
    """
    Identify DOCX, XLSX and PPTX using their internal ZIP contents.
    """
    uploaded_file.seek(0)

    try:
        with zipfile.ZipFile(uploaded_file) as archive:
            names = set(archive.namelist())

            if (
                "word/document.xml" in names
                and "[Content_Types].xml" in names
            ):
                return "docx"

            if (
                "xl/workbook.xml" in names
                and "[Content_Types].xml" in names
            ):
                return "xlsx"

            if (
                "ppt/presentation.xml" in names
                and "[Content_Types].xml" in names
            ):
                return "pptx"

    except (zipfile.BadZipFile, OSError, ValueError):
        return None

    finally:
        uploaded_file.seek(0)

    return None


def validate_uploaded_file(uploaded_file):
    """
    Validate file content, extension, category and size.

    Returns:
        {
            "extension": str,
            "mime_type": str,
            "message_type": str,
            "max_size": int,
        }

    Raises:
        ValueError for invalid or unsupported files.
    """

    filename = os.path.basename(uploaded_file.name or "")
    extension = os.path.splitext(filename)[1].lower().lstrip(".")

    if not extension:
        raise ValueError("The file must have a valid extension.")

    if extension not in ALLOWED_FORMATS:
        raise ValueError(
            f"Unsupported file format: .{extension}"
        )

    if uploaded_file.size <= 0:
        raise ValueError("Empty files are not allowed.")

    expected_mime, message_type = ALLOWED_FORMATS[extension]
    max_size = SIZE_LIMITS[message_type]

    if uploaded_file.size > max_size:
        raise ValueError(
            f"{message_type.capitalize()} exceeds the "
            f"{max_size // (1024 * 1024)} MB size limit."
        )

    # Plain text requires content and encoding validation.
    if extension == "txt":
        if not _validate_text_file(uploaded_file):
            raise ValueError(
                "The .txt file does not contain valid UTF-8 text."
            )

    else:
        # Check Office ZIP-based formats.
        if extension in ("docx", "xlsx", "pptx"):
            detected_extension = _get_office_zip_format(
                uploaded_file
            )
        else:
            uploaded_file.seek(0)
            header = uploaded_file.read(4096)
            uploaded_file.seek(0)

            detected = filetype.guess(header)
            detected_extension = (
                detected.extension if detected else None
            )

        # JPG and JPEG are two extensions for the same image format.
        if extension == "jpeg" and detected_extension == "jpg":
            detected_extension = "jpeg"

        if detected_extension != extension:
            raise ValueError(
                "The file content does not match its extension. "
                "Please upload a genuine, supported file."
            )

    uploaded_file.seek(0)

    return {
        "extension": extension,
        "mime_type": expected_mime,
        "message_type": message_type,
        "max_size": max_size,
    }
