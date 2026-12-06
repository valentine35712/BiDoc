"""One native Messages request, fixed TLS destination, no redirects/retries/proxies."""
import http.client
import ipaddress
import re
import signal
import socket
import ssl
import time

from documents.llm.config import (API_VERSION, CALL_SECONDS, CONNECT_SECONDS, MODEL, RESPONSE_BYTES,
                                  ProviderError, strict_json)

HOST = "api.anthropic.com"


class DeadlineExpired(TimeoutError):
    pass


def alarm(signum, frame):
    raise DeadlineExpired


class PinnedConnection(http.client.HTTPSConnection):
    def __init__(self):
        super().__init__(HOST, port=443, timeout=CONNECT_SECONDS, context=ssl.create_default_context())

    def connect(self):
        addresses = socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)
        if not addresses:
            raise ProviderError("LLM_NETWORK")
        for _, _, _, _, address in addresses:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or (getattr(ip, "ipv4_mapped", None) and not ip.ipv4_mapped.is_global):
                raise ProviderError("LLM_DESTINATION")
        # Resolve once, validate every answer, connect to the chosen numeric IP;
        # TLS still validates the fixed provider hostname. No DNS rebinding window.
        addresses.sort(key=lambda address: address[0] != socket.AF_INET)
        raw = socket.create_connection((addresses[0][4][0], 443), timeout=CONNECT_SECONDS)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=HOST)
        except BaseException:
            raw.close()
            raise


def exchange(body, key, deadline, connection_factory=PinnedConnection):
    """Run in the trusted worker child/main thread. Factory injection is test-only."""
    raw, metadata, error = b"", {}, None
    started = time.monotonic()
    total = min(CALL_SECONDS, deadline-time.time())
    if total <= 0:
        return raw, metadata, "LLM_TIMEOUT"
    prior_timer = signal.getitimer(signal.ITIMER_REAL)
    previous = signal.signal(signal.SIGALRM, alarm)
    connection = None
    try:
        signal.setitimer(signal.ITIMER_REAL, min(CONNECT_SECONDS, total))
        connection = connection_factory()
        connection.connect()
        remaining = total-(time.monotonic()-started)
        if remaining <= 0:
            raise DeadlineExpired
        signal.setitimer(signal.ITIMER_REAL, remaining)
        connection.sock.settimeout(remaining)
        metadata["request_may_have_been_sent"] = True
        connection.request("POST", "/v1/messages", body=body, headers={"x-api-key": key, "anthropic-version": API_VERSION,
            "Content-Type": "application/json", "Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": "BiDoc/anthropic-messages-json-v1"})
        metadata["request_sent"] = True
        response = connection.getresponse()
        metadata["http_status"] = response.status
        identity = response.getheader("request-id", "")
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity):
            metadata["request_id"] = identity
        length = response.getheader("Content-Length")
        if length and (not length.isdecimal() or int(length) > RESPONSE_BYTES):
            raise ProviderError("LLM_RESPONSE_LIMIT")
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise ProviderError("LLM_PROTOCOL")
        if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ProviderError("LLM_PROTOCOL")
        chunks, count = [], 0
        while count <= RESPONSE_BYTES:
            chunk = response.read1(min(4096, RESPONSE_BYTES+1-count))
            if not chunk:
                break
            chunks.append(chunk)
            count += len(chunk)
            raw = b"".join(chunks)
        if len(raw) > RESPONSE_BYTES:
            raw = raw[:RESPONSE_BYTES]
            raise ProviderError("LLM_RESPONSE_LIMIT")
        if length and int(length) != len(raw):
            raise ProviderError("LLM_PROTOCOL")
        status = response.status
        if status != 200:
            error = {401: "LLM_AUTH", 403: "LLM_AUTH", 429: "LLM_RATE_LIMIT", 413: "LLM_CONTEXT", 504: "LLM_TIMEOUT"}.get(status,
                "LLM_REDIRECT" if 300 <= status < 400 else "LLM_PROVIDER")
            if status == 400:
                try:
                    message = strict_json(raw).get("error", {}).get("message", "")
                    if isinstance(message, str) and any(term in message.lower() for term in ("context", "too many tokens", "prompt is too long")):
                        error = "LLM_CONTEXT"
                except ProviderError:
                    pass
    except ProviderError as exc:
        error = exc.code
    except (TimeoutError, socket.timeout):
        error = "LLM_TIMEOUT"
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        error = "LLM_NETWORK"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if prior_timer[0]:
            signal.setitimer(signal.ITIMER_REAL, max(.001, prior_timer[0]-(time.monotonic()-started)), prior_timer[1])
        if connection:
            connection.close()
    if key.encode() in raw:
        raw = raw.replace(key.encode(), b"<credential redacted>")
        error = "LLM_SECRET_ECHO"
        metadata["response_redacted"] = True
    metadata["duration_ms"] = round((time.monotonic()-started)*1000)
    return raw, metadata, error


def parse_message(raw):
    message = strict_json(raw)
    if type(message) is not dict:
        raise ProviderError("LLM_PROTOCOL")
    metadata = {}
    usage = message.get("usage", {})
    if type(usage) is not dict:
        raise ProviderError("LLM_PROTOCOL")
    for name in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        if name in usage:
            value = usage[name]
            if type(value) is not int or not 0 <= value < 2**63:
                raise ProviderError("LLM_PROTOCOL")
            metadata[name] = value
    model = message.get("model")
    if type(model) is not str or len(model) > 100 or model != MODEL or message.get("type") != "message" or message.get("role") != "assistant":
        raise ProviderError("LLM_PROTOCOL")
    metadata = {"reported_model": model, "stop_reason": message.get("stop_reason"), "usage": metadata}
    # Usage is retained by the child even for refusal/truncation; neither is success.
    failure = {"refusal": "LLM_REFUSAL", "max_tokens": "LLM_TRUNCATED"}.get(message.get("stop_reason"))
    if failure:
        return None, metadata, failure
    if message.get("stop_reason") != "end_turn":
        metadata.pop("stop_reason", None)
        raise ProviderError("LLM_PROTOCOL", metadata)
    content = message.get("content")
    if type(content) is not list or len(content) != 1 or type(content[0]) is not dict or content[0].get("type") != "text" or type(content[0].get("text")) is not str:
        raise ProviderError("LLM_PROTOCOL", metadata)
    try:
        return strict_json(content[0]["text"]), metadata, None
    except ProviderError as exc:
        raise ProviderError(exc.code, metadata) from None
