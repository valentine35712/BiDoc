#!/usr/bin/env python3
"""Real HTTP upload/worker/restart/delete check in a disposable private workspace."""
from io import BytesIO
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPCookieProcessor, Request

from PIL import Image, ImageDraw

from smoke_foundation import check, command, expect_error, running_server


def sign_in(base_url, password):
    cookies = CookieJar()
    opener = build_opener(HTTPCookieProcessor(cookies))
    opener.open(base_url + "/login/", timeout=5).close()
    token = next(cookie.value for cookie in cookies if cookie.name == "csrftoken")
    data = urlencode({"username": "smoke-owner", "password": password, "csrfmiddlewaretoken": token}).encode()
    opener.open(Request(base_url + "/login/", data=data), timeout=5).close()
    return opener, cookies


def upload(base_url, opener, cookies, content, filename):
    token = next(cookie.value for cookie in cookies if cookie.name == "csrftoken")
    boundary = "bidoc-" + secrets.token_hex(16)
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrfmiddlewaretoken\"\r\n\r\n{token}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"source\"; filename=\"{filename}\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
    with opener.open(Request(base_url + "/documents/upload/", data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}), timeout=5) as response:
        identity = re.search(r"/documents/([0-9a-f-]+)/", response.url).group(1)
    deadline = time.monotonic() + 15
    while True:
        with opener.open(base_url + f"/documents/{identity}/status/", timeout=5) as response:
            state = json.load(response)
        if state["status"] not in ("QUEUED", "RUNNING"):
            return identity, state
        check(time.monotonic() < deadline, "Supervised worker did not finish the source.")
        time.sleep(0.1)


def main():
    page = Image.new("RGB", (600, 800), "white")
    ImageDraw.Draw(page).text((40, 40), "BIDOC FICTIONAL TEST INVOICE\n\nTotal: USD 10.00", fill="black")
    png, pdf = BytesIO(), BytesIO()
    page.save(png, format="PNG")
    page.save(pdf, format="PDF", resolution=144)
    with TemporaryDirectory(prefix="bidoc-source-smoke-") as temporary:
        data = Path(temporary) / "private"
        env = {**os.environ, "BIDOC_DATA_DIR": str(data)}
        command(env, "setup_local", "--verbosity", "0")
        password = secrets.token_urlsafe(32)
        command(env, "createowner", "smoke-owner", input_text=f"{password}\n{password}\n")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        identities = []
        with running_server(env, port) as supervisor:
            opener, cookies = sign_in(base, password)
            for filename, content in (("fictional.png", png.getvalue()), ("scanned.pdf", pdf.getvalue())):
                identity, state = upload(base, opener, cookies, content, filename)
                check(state["status"] == "SUCCEEDED", f"Source preparation failed: {state['error']}")
                identities.append(identity)
                with opener.open(base + f"/documents/{identity}/", timeout=5) as response:
                    html = response.read().decode()
                assets = list(dict.fromkeys(re.findall(rf"/documents/{identity}/assets/[0-9a-f-]+/", html)))
                check(len(assets) == 5, "Original, preview and three OCR artifacts were not present.")
                with opener.open(base + assets[0], timeout=5) as response:
                    check(response.read() == content, "Original download changed source bytes.")
                preview = re.search(r'<img[^>]+id="source-raster"[^>]+src="([^"]+)"', html).group(1)
                with opener.open(base + preview, timeout=5) as response:
                    check(response.read().startswith(b"\x89PNG\r\n\x1a\n"), "Preview was not PNG.")
                check("OCR draft · not reviewed" in html, "A successful OCR attempt did not create an unreviewed draft.")
            rejected, state = upload(base, opener, cookies, b"%PDF-1.7\ncorrupt", "bad.pdf")
            check(state["status"] == "FAILED", "Corrupt PDF was reported as ready.")
            with opener.open(base + f"/documents/{rejected}/", timeout=5) as response:
                check("Source rejected" in response.read().decode() or state["error"], "Rejection explanation missing.")
        # New server + worker processes, same immutable source storage and account.
        with running_server(env, port):
            opener, cookies = sign_in(base, password)
            for identity in identities + [rejected]:
                with opener.open(base + f"/documents/{identity}/status/", timeout=5) as response:
                    state = json.load(response)
                if identity != rejected:
                    check(state["status"] == "SUCCEEDED", "Source state did not survive restart.")
                token = next(cookie.value for cookie in cookies if cookie.name == "csrftoken")
                body = urlencode({"csrfmiddlewaretoken": token, "version": state["version"], "confirm": "on"}).encode()
                opener.open(Request(base + f"/documents/{identity}/delete/", data=body), timeout=5).close()
                expect_error(opener, base + f"/documents/{identity}/", 404)
            until = time.monotonic() + 10
            while any((data / "sources" / identity).exists() for identity in identities + [rejected]):
                check(time.monotonic() < until, "Deletion cleanup did not finish.")
                time.sleep(0.1)
        check(not list((data / "sources").iterdir()), "Source data remained after deletion.")
        check(not list((data / "attempts").iterdir()), "Attempt data remained after deletion.")
        with running_server(env, port) as supervisor:
            children_file = Path(f"/proc/{supervisor.pid}/task/{supervisor.pid}/children")
            children = [int(value) for value in children_file.read_text().split()]
            check(len(children) == 2, "Launcher did not supervise both services.")
            worker = next(pid for pid in children if b"worker" in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0"))
            os.kill(worker, signal.SIGTERM)
            check(supervisor.wait(timeout=10) != 0, "Launcher did not report worker failure.")
            check(all(not Path(f"/proc/{pid}").exists() for pid in children), "Launcher left a service running after its peer exited.")
    print("PASS: real HTTP image/scanned-PDF upload, local OCR and unreviewed drafts, private originals/preview/OCR artifacts, corrupt-PDF rejection, restart, deletion cleanup and peer-process failure shutdown.")


if __name__ == "__main__":
    main()
