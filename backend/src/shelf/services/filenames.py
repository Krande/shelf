"""Filename validation and safe RFC 6266 / RFC 5987 Content-Disposition headers."""

from urllib.parse import quote

MAX_FILENAME_LENGTH = 255


def _is_control_char(ch: str) -> bool:
    code = ord(ch)
    return code < 0x20 or code == 0x7F


def validate_filename(value: str) -> str:
    """Validate an attachment's display filename.

    Checks for ASCII control characters (including CR, LF, NUL, and TAB) before
    stripping so leading or trailing control bytes are never silently dropped,
    then rejects empty values, names longer than ``MAX_FILENAME_LENGTH``, path
    separators, and dot segments (``.`` / ``..``).
    """
    if any(_is_control_char(ch) for ch in value):
        raise ValueError("Filename must not contain control characters")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Filename must not be empty")
    if len(cleaned) > MAX_FILENAME_LENGTH:
        raise ValueError(
            f"Filename must be at most {MAX_FILENAME_LENGTH} characters"
        )
    if "/" in cleaned or "\\" in cleaned:
        raise ValueError("Filename must not contain path separators")
    if cleaned in (".", ".."):
        raise ValueError("Filename must not be '.' or '..'")
    return cleaned


def content_disposition(filename: str) -> str:
    """Build a safe RFC 6266 / RFC 5987 attachment Content-Disposition header.

    Sanitises arbitrary input (including pre-existing database filenames) so
    the resulting header never contains ASCII control characters, path
    separators, or unescaped quotes inside the quoted ASCII fallback value.
    """
    safe_name = (
        "".join(ch for ch in filename if not _is_control_char(ch))
        .replace("/", "_")
        .replace("\\", "_")
        .strip()
    )
    if not safe_name or safe_name in (".", ".."):
        safe_name = "download"

    ascii_fallback = (
        safe_name.encode("ascii", errors="replace")
        .decode("ascii")
        .replace('"', "_")
        .replace("\\", "_")
        .replace("/", "_")
        .replace(";", "_")
    )
    ascii_fallback = "".join(
        ch for ch in ascii_fallback if not _is_control_char(ch)
    ).strip()
    if not ascii_fallback or ascii_fallback in (".", ".."):
        ascii_fallback = "download"

    encoded = quote(safe_name, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'
