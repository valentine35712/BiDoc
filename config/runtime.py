"""Private local runtime bootstrap; no uploaded assets are served from this tree."""
import os
from pathlib import Path
import secrets
import stat

from django.core.exceptions import ImproperlyConfigured


def private_directory(path: Path) -> None:
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ImproperlyConfigured("BiDoc's private data path must not contain symlinks.")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.stat()
    except OSError as exc:
        raise ImproperlyConfigured("Cannot create or access BiDoc's private directory.") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ImproperlyConfigured("BiDoc's private directory must belong to this OS user.")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ImproperlyConfigured(
            "BiDoc's private directory has shared permissions. Set its mode to 700."
        )


def prepare_runtime(base_dir: Path, configured_path: str | None = None) -> Path:
    path = Path(configured_path).expanduser() if configured_path else base_dir / "var" / "bidoc"
    if not path.is_absolute():
        raise ImproperlyConfigured("BIDOC_DATA_DIR must be an absolute path.")
    path = Path(os.path.abspath(path))
    # Refuse broad or publicly served paths before creating or changing anything.
    public_paths = (base_dir / "static", base_dir / "static_collected")
    if path in (Path.home(), base_dir) or path in base_dir.parents or any(
        path == public or path.is_relative_to(public) or public.is_relative_to(path)
        for public in public_paths
    ):
        raise ImproperlyConfigured("Choose a dedicated private BIDOC_DATA_DIR outside static files.")
    private_directory(path)
    for name in ("sources", "attempts", "staging", "exports", "llm"):
        private_directory(path / name)
    database = path / "db.sqlite3"
    try:
        info = database.lstat()
    except FileNotFoundError:
        pass
    else:
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ImproperlyConfigured("BiDoc's database must be a private, owner-owned file (600), without symlinks.")
    return path


def local_secret(data_dir: Path) -> str:
    path = data_dir / "secret.key"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secrets.token_urlsafe(64))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="ascii") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
                or info.st_size > 4096
            ):
                raise ImproperlyConfigured("BiDoc's secret.key must be a private, owner-owned file (600).")
            value = handle.read().strip()
    except (OSError, UnicodeError) as exc:
        raise ImproperlyConfigured("Cannot read BiDoc's private secret.key.") from exc
    if len(value) < 50:
        raise ImproperlyConfigured("BiDoc's secret.key is invalid; restore the original private key.")
    return value

