#!/usr/bin/env python3
"""Exercise a fresh private workspace and real Waitress HTTP, without a permanent account.

Run with .venv/bin/python scripts/smoke_foundation.py. Uses only the stdlib plus
the app's locked dependencies. Temporary credentials go through stdin, never argv.
"""
from contextlib import contextmanager
import hashlib
from http.cookiejar import CookieJar
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPCookieProcessor, Request

BASE = Path(__file__).resolve().parent.parent


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(env, *arguments, input_text=None, expected=0):
    result = subprocess.run(
        [sys.executable, "manage.py", *arguments], cwd=BASE, env=env,
        input=input_text, text=True, capture_output=True, timeout=30,
    )
    check(result.returncode == expected, f"Management command failed: {arguments[0]}\n{result.stderr}")
    return result.stdout + result.stderr


@contextmanager
def running_server(env, port):
    process = subprocess.Popen(
        [sys.executable, "manage.py", "serve", "--port", str(port)],
        cwd=BASE, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            check(process.poll() is None, "Server exited before becoming ready.")
            try:
                with build_opener().open(f"http://127.0.0.1:{port}/login/", timeout=1) as response:
                    check(response.status == 200, "Login page did not open.")
                break
            except (URLError, TimeoutError):
                check(time.monotonic() < deadline, "Server readiness timed out.")
                time.sleep(0.1)
        yield process
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def expect_error(opener, request, expected):
    try:
        opener.open(request, timeout=5).close()
    except HTTPError as exc:
        check(exc.code == expected, f"Expected HTTP {expected}, got {exc.code}.")
        exc.close()
    else:
        raise RuntimeError(f"Expected HTTP {expected}.")


def exercise_http(base_url, password):
    cookies = CookieJar()
    opener = build_opener(HTTPCookieProcessor(cookies))
    with opener.open(base_url + "/documents/", timeout=5) as response:
        check("/login/" in response.url, "Anonymous list did not require login.")
        page = response.read().decode()
    style = re.search(r'<link rel="stylesheet" href="([^"]+)"', page).group(1)
    with opener.open(base_url + style, timeout=5) as response:
        check(response.headers.get_content_type() == "text/css", "Packaged CSS was not served.")
    credentials = {"username": "smoke-owner", "password": password}
    expect_error(opener, Request(base_url + "/login/", data=urlencode(credentials).encode()), 403)
    token = next(cookie.value for cookie in cookies if cookie.name == "csrftoken")
    form = {**credentials, "csrfmiddlewaretoken": token}
    with opener.open(Request(base_url + "/login/", data=urlencode(form).encode(), headers={"Origin": base_url}), timeout=5) as response:
        check(response.url == base_url + "/documents/", "Login did not reach the list.")
        check("No documents yet" in response.read().decode(), "Authenticated empty list failed.")
        check("no-store" in response.headers["Cache-Control"], "Private response was cacheable.")
    expect_error(opener, Request(base_url + "/login/", headers={"Host": "evil.example"}), 400)
    for path in ("/static/secret.key", "/var/bidoc/db.sqlite3", "/admin/"):
        expect_error(opener, base_url + path, 404)
    expect_error(opener, base_url + "/logout/", 405)
    token = next(cookie.value for cookie in cookies if cookie.name == "csrftoken")
    with opener.open(Request(base_url + "/logout/", data=urlencode({"csrfmiddlewaretoken": token}).encode()), timeout=5) as response:
        check("/login/" in response.url, "Logout did not return to sign-in.")
    with opener.open(base_url + "/documents/", timeout=5) as response:
        check("/login/" in response.url, "Logged-out session retained access.")


def main():
    with TemporaryDirectory(prefix="bidoc-foundation-smoke-") as temporary:
        data_dir = Path(temporary) / "private"
        env = {**os.environ, "BIDOC_DATA_DIR": str(data_dir)}
        result = command(env, "doctor", expected=1)
        check("migrations are pending" in result, "Missing migrations were not diagnosed.")
        command(env, "setup_local", "--verbosity", "0")
        result = command(env, "doctor")
        check("No active accounts yet" in result, "Fresh workspace did not explain account sign-up.")
        password = secrets.token_urlsafe(32)
        command(env, "createowner", "smoke-owner", input_text=f"{password}\n{password}\n")
        command(env, "doctor")
        secret_hash = hashlib.sha256((data_dir / "secret.key").read_bytes()).hexdigest()
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        for iteration in range(2):
            with running_server(env, port):
                exercise_http(f"http://127.0.0.1:{port}", password)
                if iteration == 0:
                    result = command(env, "serve", "--port", str(port), expected=1)
                    check("Cannot bind the local port" in result, "Port conflict was not diagnosed.")
            command(env, "setup_local", "--verbosity", "0")
            check(hashlib.sha256((data_dir / "secret.key").read_bytes()).hexdigest() == secret_hash, "Setup changed the persistent secret.")
        check((data_dir / "db.sqlite3").stat().st_mode & 0o077 == 0, "Database permissions are shared.")
        print("PASS: fresh setup, signup-bootstrap/migration diagnostics, real HTTP login/list/logout, CSRF, private routes, static CSS, port conflict and restart.")
        print("Temporary test account and runtime removed on exit; no permanent owner was created.")


if __name__ == "__main__":
    main()
