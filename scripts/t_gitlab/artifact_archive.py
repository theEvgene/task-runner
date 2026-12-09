"""Bounded ZIP validation and immutable PNG metadata."""
from __future__ import annotations

import hashlib
import io
import re
import stat
import struct
import zipfile
import zlib
from pathlib import PurePosixPath

from .models import EXIT_BLOCKED, TGitlabError

MAX_ARCHIVE = 64 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_ENTRY = 32 * 1024 * 1024
MAX_ENTRIES = 10000
MAX_REPORT = 8 * 1024 * 1024
MAX_PAIRS = 500
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def refuse(code, message):
    return TGitlabError(code, message, exit_code=EXIT_BLOCKED)


def safe_path(name):
    """Use a single portable spelling, including Windows case collisions."""
    if not isinstance(name, str) or not name or len(name) > 1024:
        raise refuse("artifact_path_unsafe", "Invalid archive entry path")
    clean = name.rstrip("/")
    parts = clean.split("/")
    if ("\\" in name or name.startswith("/") or re.search(r'[\x00-\x1f<>:"|?*]', name)
            or any(p in ("", ".", "..") or p.endswith((" ", "."))
                   or p.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL",
                       *("COM" + str(i) for i in range(1, 10)), *("LPT" + str(i) for i in range(1, 10))}
                   for p in parts)):
        raise refuse("artifact_path_unsafe", "Unsafe archive entry path")
    return clean


def checked_zip(raw):
    """Validate metadata and CRC of every member before exposing any PNG."""
    if not isinstance(raw, bytes) or len(raw) > MAX_ARCHIVE:
        raise refuse("artifact_limit_exceeded", "Archive exceeds compressed byte limit")
    archive = None
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_TOTAL:
            raise refuse("artifact_limit_exceeded", "Archive exceeds expanded size or entry count")
        names = {}
        for info in infos:
            name = safe_path(info.orig_filename)
            key = name.casefold()
            if key in names:
                raise refuse("artifact_duplicate_entry", "Duplicate archive entry")
            names[key] = info.is_dir()
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR) or info.flag_bits & 1:
                raise refuse("artifact_path_unsafe", "Special or encrypted archive member")
            if info.file_size > MAX_ENTRY:
                raise refuse("artifact_limit_exceeded", "Archive member exceeds byte limit")
        for key in names:
            parts = key.split("/")
            if any(names.get("/".join(parts[:i])) is False for i in range(1, len(parts))):
                raise refuse("artifact_path_unsafe", "Archive file is also used as a directory")
        if archive.testzip() is not None:
            raise refuse("artifact_crc_invalid", "Archive CRC verification failed")
        return archive
    except TGitlabError:
        if archive:
            archive.close()
        raise
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, ValueError, EOFError, zlib.error) as exc:
        if archive:
            archive.close()
        raise refuse("artifact_archive_invalid", "Invalid or unsupported ZIP archive") from exc


def png_metadata(data):
    """Check PNG signature and complete chunk CRCs; preserve original bytes."""
    if not data.startswith(PNG_MAGIC):
        raise refuse("artifact_png_invalid", "Expected a PNG image")
    offset = 8
    width = height = None
    idat = False
    while offset + 12 <= len(data):
        size = struct.unpack_from(">I", data, offset)[0]
        end = offset + size + 12
        if end > len(data):
            break
        kind = data[offset + 4:offset + 8]
        payload = data[offset + 8:end - 4]
        crc = struct.unpack_from(">I", data, end - 4)[0]
        if zlib.crc32(kind + payload) & 0xFFFFFFFF != crc:
            break
        if offset == 8:
            if kind != b"IHDR" or size != 13:
                break
            width, height = struct.unpack_from(">II", payload)
            if not (0 < width <= 32768 and 0 < height <= 32768):
                break
        elif kind == b"IDAT":
            idat = True
        elif kind == b"IEND" and size == 0 and end == len(data) and idat:
            return {"size_bytes": len(data), "sha256": digest(data), "width": width, "height": height}
        offset = end
    raise refuse("artifact_png_invalid", "PNG chunks or dimensions are invalid")


def archive_match(path, names):
    """Match literal path or a unique full suffix, never a basename guess."""
    if not isinstance(path, str):
        return None
    normalized = path.replace("\\", "/").rstrip()
    if any(p == ".." for p in normalized.split("/")):
        return None
    normalized = normalized.lstrip("/")
    if normalized in names:
        return normalized
    hits = [n for n in names if "/" in n and normalized.endswith("/" + n)]
    return hits[0] if len(hits) == 1 else None


def archive_name_match(name, names):
    """Match one explicit relative attachment name, never a basename guess.

    Playwright names its expected attachment after the relative output path but
    points `path` at the repository snapshot, which an artifacts ZIP usually
    omits. The legacy `-expected.png` copy under the output directory carries
    the same explicit relative name.
    """
    if not isinstance(name, str):
        return None
    normalized = name.replace("\\", "/").strip("/")
    parts = normalized.split("/")
    if not normalized or any(p in ("", ".", "..") for p in parts):
        return None
    candidate = normalized if normalized.lower().endswith(".png") else normalized + ".png"
    if candidate in names:
        return candidate
    hits = [n for n in names if "/" in n and n.endswith("/" + candidate)]
    return hits[0] if len(hits) == 1 else None
