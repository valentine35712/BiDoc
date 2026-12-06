"""Only database-selected, private, hash-checked assets cross the HTTP boundary."""
import hashlib
import os
from pathlib import Path
import stat

from django.conf import settings

from config.runtime import private_directory


def controlled_path(relative):
    relative = Path(relative)
    if relative.is_absolute() or not relative.parts or any(p in (".", "..") for p in relative.parts):
        raise OSError("Invalid private path")
    path = settings.BIDOC_DATA_DIR / relative
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise OSError("Symlinked private path")
    return path


def make_directory(relative):
    path = controlled_path(relative)
    private_directory(path)
    return path


def open_verified(asset):
    path = controlled_path(asset.relative_path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handle = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size != asset.byte_count):
            raise OSError("Private asset integrity failure")
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if digest != asset.sha256:
            raise OSError("Private asset hash mismatch")
        handle.seek(0)
        return handle
    except BaseException:
        handle.close()
        raise
