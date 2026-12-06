#!/usr/bin/env python3
"""Disposable real-browser hosted UI test, with a simulated provider and zero API calls."""
from contextlib import contextmanager
import csv
from io import StringIO
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen
from urllib.error import URLError
from zipfile import ZipFile

from smoke_foundation import BASE,check,command


@contextmanager
def fixture_server(env,port):
    children=[]
    try:
        for arguments in (['manage.py','serve','--web-only','--port',str(port)], ['scripts/fixture_hosted_worker.py','--fictional-only']):
            children.append(subprocess.Popen([sys.executable,*arguments],cwd=BASE,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True))
        deadline=time.monotonic()+15
        while True:
            check(all(child.poll() is None for child in children),'A disposable QA process exited before readiness.')
            try:
                with urlopen(f'http://127.0.0.1:{port}/login/',timeout=1) as response:
                    if response.status==200: break
            except (URLError,TimeoutError):
                check(time.monotonic()<deadline,'Disposable server readiness timed out.')
                time.sleep(.1)
        yield
    finally:
        for child in children:
            if child.poll() is None: os.killpg(child.pid,signal.SIGTERM)
        for child in children:
            try: child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid,signal.SIGKILL); child.wait(timeout=3)


def main():
    with TemporaryDirectory(prefix='bidoc-hosted-browser-') as temporary:
        root=Path(temporary)/'private'
        env={**os.environ,'BIDOC_DATA_DIR':str(root)}
        command(env,'setup_local','--verbosity','0')
        (root/'fictional-qa-only.marker').write_text('No real documents, provider credentials or external provider calls permitted.')
        username='hosted-qa-'+secrets.token_hex(5)
        password=secrets.token_urlsafe(32)
        setup='import json,sys; from django.conf import settings; from django.contrib.auth import get_user_model; from documents.llm.config import configure; data=json.load(sys.stdin); user=get_user_model().objects.create_user(data["username"],password=data["password"]); configure(settings.BIDOC_DATA_DIR,user.pk,"fictional-browser-credential-never-live-123456789"); get_user_model().objects.create_user(data["username"]+"-local",password=data["password"])'
        command(env,'shell','-c',setup,input_text=json.dumps({'username':username,'password':password}))
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1',0)); port=reservation.getsockname()[1]
        artifacts=Path(os.environ.get('BIDOC_QA_ARTIFACT_DIR',str(BASE/'output/qa/hosted-2026-11-19/browser')))
        artifacts.mkdir(parents=True,exist_ok=True)
        with fixture_server(env,port):
            result=subprocess.run([os.environ.get('BIDOC_NODE','node'),str(BASE/'scripts/smoke_hosted_browser.mjs'),
                f'http://127.0.0.1:{port}',str(artifacts)],cwd=BASE,env=env,input=json.dumps({'username':username,'password':password,'unconfiguredUsername':username+'-local'}),
                capture_output=True,text=True,timeout=100)
            print(result.stdout,end='')
            if result.returncode: print(result.stderr.replace(password,'<temporary password>'),end='')
            check(result.returncode==0,'Hosted fixture browser workflow failed.')
            calls=(root/'fixture-calls.txt').read_text().splitlines()
            check(len(calls)==1,'Viewing/cancelling/replaying confirmation made an extra simulated call.')
            with ZipFile(artifacts/'hosted-reviewed.zip') as archive:
                records=list(csv.DictReader(StringIO(archive.read('records.csv').decode())))
                manifest=json.loads(archive.read('manifest.json'))
                check(len(records)==1 and records[0]['total']=='13.80','Reviewed hosted CSV value mismatch.')
                check(manifest['records'][0]['hosted']['protocol']=='anthropic-messages-json/v1','Export lost hosted provenance.')
        print('PASS: exactly one simulated provider attempt; cancelling/viewing did not call; exported reviewed data retains hosted provenance. Zero live provider calls.')


if __name__=='__main__': main()
