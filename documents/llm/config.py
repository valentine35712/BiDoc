"""Private operator configuration. Web readers never open credential contents."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

PROVIDER = "anthropic"
BASE_URL = "https://api.anthropic.com"
MODEL = "claude-sonnet-5-5"
API_VERSION = "2026-10-21"
PROFILE = "anthropic-messages-json/v1"
INPUT_BYTES, RESPONSE_BYTES, REQUEST_BYTES = 64 * 1024, 32 * 1024, 128 * 1024
CONNECT_SECONDS, CALL_SECONDS, OUTPUT_TOKENS = 5, 30, 4096


class ProviderError(Exception):
    def __init__(self, code, metadata=None):
        self.code = code
        self.metadata = metadata or {}
        super().__init__(code)


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result
    def constant(value):
        raise ValueError("Non-finite JSON number")
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="strict")
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError, TypeError, RecursionError):
        raise ProviderError("LLM_INVALID_OUTPUT") from None


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def private_path(root, relative):
    relative = Path(relative)
    if relative.is_absolute() or any(part in (".", "..") for part in relative.parts):
        raise ProviderError("LLM_CONFIG")
    path = root/relative
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ProviderError("LLM_CONFIG")
    return path


def read_private(root, relative, limit):
    try:
        fd = os.open(private_path(root, relative), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or not 0 < info.st_size <= limit):
                raise ProviderError("LLM_CONFIG")
            return handle.read(limit+1)
    except OSError:
        raise ProviderError("LLM_CONFIG") from None


def write_private(root, relative, raw):
    path = private_path(root, relative)
    from config.runtime import private_directory
    private_directory(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@dataclass(frozen=True)
class Configuration:
    values: dict

    @property
    def fingerprint(self):
        return digest(canonical({"stored": self.values, "protocol": PROFILE, "api_version": API_VERSION,
                                 "limits": [INPUT_BYTES, RESPONSE_BYTES, REQUEST_BYTES, CONNECT_SECONDS, CALL_SECONDS, OUTPUT_TOKENS]}))

    @property
    def account_id(self):
        return self.values["account_id"]

    def public(self):
        return {"provider": PROVIDER, "destination": BASE_URL+"/v1/messages", "model": MODEL,
                "api_version": API_VERSION, "protocol": PROFILE, "fingerprint": self.fingerprint,
                "input_bytes": INPUT_BYTES, "response_bytes": RESPONSE_BYTES, "output_tokens": OUTPUT_TOKENS,
                "connect_seconds": CONNECT_SECONDS, "call_seconds": CALL_SECONDS}


def load_configuration(root, account_id=None):
    try:
        values = strict_json(read_private(root, "llm/config.json", 8192))
        keys = {"version", "enabled", "configuration_id", "account_id", "provider", "base_url", "model", "key_reference", "key_sha256", "key_bytes"}
        if (type(values) is not dict or set(values) != keys or type(values["version"]) is not int or values["version"] != 1
                or values["enabled"] is not True or type(values["account_id"]) is not int or values["account_id"] < 1
                or values["provider"] != PROVIDER or values["base_url"] != BASE_URL or values["model"] != MODEL
                or not re.fullmatch(r"llm/keys/[0-9a-f-]{36}\.key", values["key_reference"])
                or not re.fullmatch(r"[0-9a-f]{64}", values["key_sha256"])
                or type(values["key_bytes"]) is not int or not 16 <= values["key_bytes"] <= 4096):
            raise ValueError
        uuid.UUID(values["configuration_id"])
        if account_id is not None and values["account_id"] != account_id:
            raise ProviderError("LLM_UNAVAILABLE")
        # Check metadata/permissions only. The key is read solely by the API client.
        info = private_path(root, values["key_reference"]).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                or info.st_size != values["key_bytes"]):
            raise ValueError
        return Configuration(values)
    except ProviderError as exc:
        if exc.code == "LLM_UNAVAILABLE":
            raise
        raise ProviderError("LLM_CONFIG") from None
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        raise ProviderError("LLM_CONFIG") from None


def configure(root, account_id, key):
    raw = key.strip().encode("ascii")
    if not 16 <= len(raw) <= 4096 or any(byte < 33 or byte > 126 for byte in raw):
        raise ProviderError("LLM_CONFIG")
    identity = str(uuid.uuid4())
    reference = f"llm/keys/{identity}.key"
    write_private(root, reference, raw)
    values = {"version": 1, "enabled": True, "configuration_id": identity, "account_id": account_id,
              "provider": PROVIDER, "base_url": BASE_URL, "model": MODEL,
              "key_reference": reference, "key_sha256": digest(raw), "key_bytes": len(raw)}
    write_private(root, "llm/config.json", canonical(values))
    return Configuration(values)
