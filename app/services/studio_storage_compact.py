"""Optional APFS storage sharing for identical videos; retains all paths/bytes.

This is copy-on-write cloning, never hard-linking or video re-encoding. It is
separate from post-publication deletion and has no non-APFS copy fallback.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import stat
import sys
import uuid

from app.services.studio_delivery_tracker import digest
from app.services.studio_video_retention import VIDEO_SUFFIXES, safe_file


def _signature(path):
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _xattrs(libc, path):
    # Python's os.*xattr helpers are not available on every macOS build.
    listing = libc.listxattr
    listing.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    listing.restype = ctypes.c_ssize_t
    getter = libc.getxattr
    getter.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p,
                       ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    getter.restype = ctypes.c_ssize_t
    raw = os.fsencode(path)
    length = listing(raw, None, 0, 0)
    if length < 0:
        raise OSError(ctypes.get_errno(), "Cannot inspect extended attributes")
    names = ctypes.create_string_buffer(length)
    if listing(raw, names, length, 0) != length:
        raise OSError("Extended attribute list changed")
    result = {}
    for name in names.raw.split(b"\0"):
        if not name:
            continue
        size = getter(raw, name, None, 0, 0, 0)
        if size < 0:
            raise OSError(ctypes.get_errno(), "Cannot inspect extended attribute")
        value = ctypes.create_string_buffer(size)
        if getter(raw, name, value, size, 0, 0) != size:
            raise OSError("Extended attribute changed")
        result[name] = value.raw
    return result


def compact_duplicate(source, duplicate, expected_sha256, allowed_roots):
    """Atomically replace an idle duplicate's allocation with a verified clone.

    Caller must inventory generated video provenance and exclude open/in-use
    files. Paths, data, POSIX metadata, ACLs and extended attributes survive.
    Other writers invalidate the pre-replacement signature and stop the action.
    """
    if sys.platform != "darwin":
        raise OSError("APFS copy-on-write compaction requires macOS")
    roots = [Path(p).expanduser().resolve(strict=True) for p in allowed_roots]
    source, duplicate = safe_file(source, roots), safe_file(duplicate, roots)
    if source.suffix.lower() not in VIDEO_SUFFIXES or duplicate.suffix.lower() not in VIDEO_SUFFIXES:
        raise ValueError("Only inventoried generated videos can be compacted")
    old = duplicate.stat()
    before_source, before_duplicate = _signature(source), _signature(duplicate)
    if source == duplicate or source.stat().st_ino == old.st_ino:
        raise ValueError("Distinct physical files required")
    if source.stat().st_dev != old.st_dev or old.st_nlink != 1 or getattr(old, "st_flags", 0):
        raise ValueError("Different volumes, hard links and flagged files are excluded")
    if source.stat().st_size != old.st_size:
        raise ValueError("Files differ")
    if digest(source) != expected_sha256 or digest(duplicate) != expected_sha256:
        raise ValueError("Files differ from the hash-bound inventory")
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    attrs = _xattrs(libc, duplicate)
    if b"com.apple.decmpfs" in attrs:
        raise ValueError("Compressed-file metadata is excluded")
    temp = duplicate.with_name(".retention-clone-" + uuid.uuid4().hex)
    clone = libc.clonefile
    clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    clone.restype = ctypes.c_int
    metadata = libc.copyfile
    metadata.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint32]
    metadata.restype = ctypes.c_int
    try:
        # CLONE_NOFOLLOW_ANY: fail on symlinks rather than following them.
        if clone(os.fsencode(source), os.fsencode(temp), 0x0008):
            raise OSError(ctypes.get_errno(), "clonefile failed; no copy fallback")
        remover = libc.removexattr
        remover.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        remover.restype = ctypes.c_int
        for name in set(_xattrs(libc, temp)) - set(attrs):
            if remover(os.fsencode(temp), name, 0):
                raise OSError(ctypes.get_errno(), "Cannot preserve extended attributes")
        # COPYFILE_METADATA = ACL | STAT | XATTR, deliberately excluding DATA.
        if metadata(os.fsencode(duplicate), os.fsencode(temp), None, 7):
            raise OSError(ctypes.get_errno(), "Metadata preservation failed")
        new = temp.stat()
        if (stat.S_IMODE(new.st_mode), new.st_uid, new.st_gid, new.st_mtime_ns) != (
                stat.S_IMODE(old.st_mode), old.st_uid, old.st_gid, old.st_mtime_ns):
            raise ValueError("Clone metadata mismatch")
        if _xattrs(libc, temp) != attrs:
            raise ValueError("Clone extended attributes mismatch")
        if digest(temp) != expected_sha256:
            raise ValueError("Clone hash mismatch")
        if _signature(source) != before_source or _signature(duplicate) != before_duplicate:
            raise ValueError("A source changed during compaction")
        os.replace(temp, duplicate)
        return {"status": "compacted", "source": str(source), "path": str(duplicate),
                "sha256": expected_sha256, "logical_bytes_shared": old.st_size,
                "path_preserved": True, "content_unchanged": True,
                "copy_on_write": True, "hard_link": False}
    finally:
        if temp.exists():
            temp.unlink()
