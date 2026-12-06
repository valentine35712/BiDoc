#!/usr/bin/env python3
"""QA-only fake provider child. Never use against an ordinary/private workspace."""
import os
from pathlib import Path
import sys

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
root=Path(os.environ.get('BIDOC_DATA_DIR','')).absolute()
if (sys.argv[1:] != ['--fictional-only'] or root.name != 'private' or not root.parent.name.startswith('bidoc-hosted-browser-')
        or not str(root).startswith('/tmp/') or not (root/'fictional-qa-only.marker').is_file()):
    raise SystemExit('Refusing fixture worker outside its disposable fictional browser workspace.')
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
import django
django.setup()

from django.core.management import call_command
from documents.llm import workflow
from documents.llm.config import canonical,digest,write_private
from documents.models import ProcessingAttempt
from tests.llm_fixtures import message,suggestions

original=workflow.subprocess.Popen


class FinishedFixture:
    pid=0
    returncode=0
    def poll(self): return 0
    def wait(self,timeout=None): return 0


def intercept(command,*args,**kwargs):
    if command[1:3] != ['-m','documents.llm.run']:
        return original(command,*args,**kwargs)
    workspace=Path(command[-1])
    attempt=ProcessingAttempt.objects.select_related('document__current_revision').get(pk=workspace.parent.name)
    evidence,_,_,_=workflow.source_input(attempt.document)
    raw=message(suggestions(evidence))
    write_private(workspace,'response.json',raw)
    write_private(workspace,'result.json',canonical({'status':'SUCCEEDED','error':'','metadata':{
        'http_status':200,'request_id':'req_fixture_no_network','duration_ms':1,'request_sent':True},
        'response':{'bytes':len(raw),'sha256':digest(raw)}}))
    with (root/'fixture-calls.txt').open('a') as handle:
        handle.write(str(attempt.pk)+'\n')
    return FinishedFixture()


workflow.subprocess.Popen=intercept
workflow.stop_child=lambda child: None if isinstance(child,FinishedFixture) else __import__('documents.worker',fromlist=['stop_child']).stop_child(child)
call_command('worker')
