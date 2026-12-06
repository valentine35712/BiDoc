import copy
import hashlib
from io import BytesIO, StringIO
import ipaddress
import json
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.db import IntegrityError, transaction
from django.test import Client, SimpleTestCase
from django.utils import timezone

from documents.extraction import extract
from documents.llm.config import (MODEL, ProviderError, canonical, configure, digest, load_configuration, read_private,
                                  strict_json, write_private)
from documents.llm.schema import input_text, request_body, validate_candidates
from documents.llm.transport import PinnedConnection, exchange, parse_message
from documents.llm.workflow import confirm, preview, run_hosted, source_input
from documents.models import Asset, Document, ProcessingAttempt, ProviderCall, RecordRevision
from documents.review import mark_reviewed, review_state
from documents.services import WorkflowError, finish_deletions, request_deletion, retry
from documents.storage import controlled_path, open_verified
from documents.worker import claim_next
from tests.llm_fixtures import message, suggestions
from tests.test_extraction import evidence_for, invoice
from tests.test_review import ReviewFixture

KEY = "fictional-api-key-never-live-1234567890"


class HostedSchemaTests(SimpleTestCase):
    def test_quoted_headers_rows_exact_values_and_unreviewed_checks(self):
        evidence = invoice()
        record, report = validate_candidates(suggestions(evidence), evidence)
        self.assertEqual(record['fields']['total']['value'], 1610)
        self.assertEqual(record['fields']['currency']['value'], 'USD')
        self.assertEqual(len(record['rows']), 2)
        self.assertFalse(record['rows_confirmed'])
        self.assertFalse(report['export_eligible'])
        self.assertEqual(record['fields']['supplier']['origin'], 'LLM_SUGGESTION')
        self.assertEqual(record['rows'][0]['quantity']['value'], '2')
        self.assertTrue(record['fields']['total']['evidence'])

    def test_money_cannot_be_calculated_or_invented_outside_exact_quote(self):
        evidence = invoice()
        result = suggestions(evidence)
        result['fields']['tax']['text'] = '99.99'
        with self.assertRaises(ProviderError): validate_candidates(result, evidence)
        for name,raw in (('subtotal','4.00'),('total','6.10')):
            result=suggestions(evidence)
            result['fields'][name]['text']=raw
            with self.subTest(fragment=raw),self.assertRaises(ProviderError): validate_candidates(result,evidence)
        percent=invoice(extra=[(920,[(40,'Tax 15%')])])
        result=suggestions(invoice())
        token=next(token for token in percent['tokens'] if token['text']=='15%')
        result['fields']['tax']={'state':'PRESENT','text':'15','quote':'15%','token_ids':[token['id']]}
        with self.assertRaises(ProviderError): validate_candidates(result,percent)
        result = suggestions(evidence)
        result['fields']['subtotal']['token_ids'] = ['not-in-this-input']
        with self.assertRaises(ProviderError): validate_candidates(result, evidence)
        result = suggestions(evidence)
        result['fields']['total']['quote'] = 'Other receipt Total 16.10'
        with self.assertRaises(ProviderError): validate_candidates(result, evidence)

    def test_bare_dollar_and_ambiguous_date_cannot_be_resolved_by_model(self):
        evidence = evidence_for([(35, [(40, 'Supplier: Fictional Traders')]), (80, [(40, 'Date: 03/04/2026')]), (120, [(40, 'Total $ 10.00')])])
        result = suggestions(evidence)
        result['fields']['currency']['state'] = 'PRESENT'
        result['fields']['document_date']['state'] = 'PRESENT'
        record, _ = validate_candidates(result, evidence)
        self.assertEqual(record['fields']['currency']['state'], 'AMBIGUOUS')
        self.assertIsNone(record['fields']['currency']['value'])
        self.assertEqual(record['fields']['document_date']['state'], 'AMBIGUOUS')
        result['fields']['currency']['text'] = 'USD'
        with self.assertRaises(ProviderError): validate_candidates(result, evidence)

    def test_conflicting_codes_remain_unresolved_even_with_one_supported_quote(self):
        evidence = invoice(extra=[(900, [(40, 'ZWG')])])
        result = suggestions(evidence)
        token = next(token for token in evidence['tokens'] if token['text']=='USD')
        result['fields']['currency'] = {'state':'PRESENT','text':'USD','quote':'USD','token_ids':[token['id']]}
        record, _ = validate_candidates(result, evidence)
        self.assertEqual(record['fields']['currency']['state'], 'AMBIGUOUS')

    def test_privileged_keys_duplicate_keys_boolean_version_lengths_and_rows_rejected(self):
        evidence = invoice()
        for change in ('approval', 'extra_field', 'boolean', 'rows', 'text', 'ids'):
            result = suggestions(evidence)
            if change == 'approval': result['reviewed'] = True
            elif change == 'extra_field': result['fields']['owner_id'] = 1
            elif change == 'boolean': result['schema_version'] = True
            elif change == 'rows': result['rows'] *= 6
            elif change == 'text': result['fields']['supplier']['text'] = 'x'*201
            elif change == 'ids': result['fields']['total']['token_ids'] *= 2
            with self.subTest(change=change), self.assertRaises(ProviderError): validate_candidates(result, evidence)
        for raw in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}', '{broken'):
            with self.assertRaises(ProviderError): strict_json(raw)

    def test_incomplete_complete_rows_are_downgraded_and_false_tax_claim_unresolved(self):
        evidence = invoice()
        result = suggestions(evidence)
        result['rows'][0]['quantity'] = {'state':'MISSING','text':'','token_ids':[],'quote':''}
        tax = next(token for token in evidence['tokens'] if token['text']=='Tax')
        result['tax_presentation'] = {'value':'EXCLUSIVE','quote':'Tax','token_ids':[tax['id']]}
        record, _ = validate_candidates(result, evidence)
        self.assertEqual(record['row_status'], 'PARTIAL')
        self.assertEqual(record['tax_presentation'], 'UNKNOWN')

    def test_outbound_payload_contains_only_token_text_ids_line_ids_and_fixed_schema(self):
        text = input_text(invoice())
        raw = request_body(text)
        value = strict_json(raw)
        self.assertEqual(value['model'], MODEL)
        self.assertNotIn('tools', value)
        self.assertEqual(value['thinking'], {'type':'between_tools'})
        self.assertEqual(value['output_config']['effort'],'low')
        document = strict_json(value['messages'][0]['content'])
        self.assertEqual(set(document), {'page','tokens'})
        self.assertEqual(set(document['tokens'][0]), {'id','line_id','text'})
        with self.assertRaises(ProviderError): input_text({'tokens': []})
        evidence = invoice()
        evidence['tokens'][0]['text'] = 'x'*65536
        with self.assertRaises(ProviderError): input_text(evidence)

    def test_refusal_truncation_model_tools_usage_and_envelope_failures(self):
        result = suggestions(invoice())
        for stop, error in (('refusal','LLM_REFUSAL'),('max_tokens','LLM_TRUNCATED')):
            parsed, meta, failure = parse_message(message(result, stop_reason=stop))
            self.assertEqual(failure,error)
            self.assertEqual(meta['usage']['output_tokens'],456)
        for changes in ({'model':'unknown'}, {'content':[{'type':'tool_use','id':'x'}]}, {'usage':{'input_tokens':True}}, {'stop_reason':'pause_turn'}):
            with self.assertRaises(ProviderError): parse_message(message(result, **changes))
        with self.assertRaises(ProviderError) as invalid:
            parse_message(message(result,content=[{'type':'text','text':'{bad json'}]))
        self.assertEqual(invalid.exception.metadata['usage']['output_tokens'],456)

    def test_dns_public_only_and_tls_hostname_binding(self):
        for address in ('127.0.0.1','10.0.0.1','169.254.169.254','::1','::ffff:127.0.0.1'):
            with patch('documents.llm.transport.socket.getaddrinfo', return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',(address,443))]), patch('documents.llm.transport.socket.create_connection') as connect:
                with self.assertRaises(ProviderError): PinnedConnection().connect()
                connect.assert_not_called()
        context=Mock(); context.wrap_socket.return_value=Mock()
        with patch('documents.llm.transport.ssl.create_default_context', return_value=context), patch('documents.llm.transport.socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('1.1.1.1',443))]), patch('documents.llm.transport.socket.create_connection') as connect:
            PinnedConnection().connect()
            self.assertEqual(connect.call_args.args[0],('1.1.1.1',443))
            self.assertEqual(context.wrap_socket.call_args.kwargs['server_hostname'],'api.anthropic.com')


class HostedWorkflowTests(ReviewFixture):
    def setUp(self):
        super().setUp()
        configure(self.root, self.owner.pk, KEY)

    def queued(self):
        result = preview(self.document.id, self.owner)
        return confirm(self.document.id, self.owner, result['token'], True)

    def fake_child(self, invalid=False, status=200):
        evidence, _, _, _ = source_input(self.document)
        result = suggestions(evidence)
        if invalid: result['reviewed'] = True
        raw = message(result)
        def start(command, **kwargs):
            workspace = Path(command[-1])
            write_private(workspace, 'response.json', raw)
            write_private(workspace, 'result.json', canonical({'status':'SUCCEEDED','error':'','metadata':{'http_status':status,'request_id':'req_fixture','duration_ms':2,'request_sent':True},
                'response':{'bytes':len(raw),'sha256':digest(raw)}}))
            child=Mock(pid=987654321,returncode=0)
            child.poll.return_value=0
            child.wait.return_value=0
            return child
        return start

    def run_fixture(self, invalid=False):
        attempt=claim_next()
        with patch('documents.llm.workflow.subprocess.Popen',side_effect=self.fake_child(invalid)), patch('documents.llm.workflow.stop_child'):
            published=run_hosted(attempt)
        attempt.refresh_from_db(); self.document.refresh_from_db()
        return attempt,published

    def test_preview_does_not_call_provider_and_key_never_enters_browser_request_or_decoder(self):
        with patch('documents.llm.workflow.subprocess.Popen') as child:
            result=preview(self.document.id,self.owner)
            child.assert_not_called()
        self.assertNotIn(KEY,result['request_body'])
        response=self.client.get(f'/documents/{self.document.id}/hosted/')
        self.assertContains(response,'Confirm hosted assistance')
        self.assertNotContains(response,KEY)
        self.assertNotContains(response,'key_sha256')
        self.assertEqual(ProviderCall.objects.count(),0)
        response=self.client.get('/documents/hosted/')
        self.assertContains(response,'Configured for your account')
        self.assertNotContains(response,KEY)

    def test_consented_call_is_idempotent_and_cannot_auto_retry_or_approve(self):
        self.reviewed()
        parent=self.document.current_revision
        result=preview(self.document.id,self.owner)
        with self.assertRaises(WorkflowError): confirm(self.document.id,self.owner,result['token'],False)
        attempt=confirm(self.document.id,self.owner,result['token'],True)
        self.assertEqual(confirm(self.document.id,self.owner,result['token'],True).id,attempt.id)
        self.assertEqual(ProviderCall.objects.count(),1)
        self.document.refresh_from_db()
        self.assertIsNone(self.document.reviewed_revision_id)
        self.assertEqual(self.document.current_revision_id,parent.id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProviderCall.objects.filter(attempt=attempt).update(consent={})
        attempt,ok=self.run_fixture()
        self.assertTrue(ok)
        revision=self.document.current_revision
        self.assertEqual(revision.actor,'LLM')
        self.assertEqual(revision.parent_id,parent.id)
        self.assertEqual(revision.payload['recognition'],parent.payload['recognition'])
        self.assertIsNone(self.document.reviewed_revision_id)
        self.assertEqual(revision.payload['hosted']['usage']['output_tokens'],456)
        self.assertEqual(attempt.assets.filter(role__startswith='LLM').count(),3)
        self.assertTrue(review_state(self.document)['blockers'])
        response=self.client.get(f'/documents/{self.document.id}/')
        self.assertContains(response,'Hosted suggestion')
        self.assertContains(response,'Quoted OCR text')
        self.assertNotContains(response,"This draft&#x27;s evidence is missing")
        self.assertContains(response,'data-layout-quad=')

    def test_save_review_after_hosted_preserves_original_and_saved_ocr_layout(self):
        self.queued(); self.run_fixture()
        original=self.document.assets.get(role='SOURCE')
        before=controlled_path(original.relative_path).read_bytes()
        self.save({'tax_presentation':'EXCLUSIVE'})
        mark_reviewed(self.document.id,self.owner,self.document.lock_version)
        self.document.refresh_from_db()
        self.assertEqual(self.document.reviewed_revision_id,self.document.current_revision_id)
        self.assertEqual(controlled_path(original.relative_path).read_bytes(),before)

    def test_stale_input_revision_key_configuration_and_expiry_reject_confirmation(self):
        result=preview(self.document.id,self.owner)
        self.save({'notes':'Changed after provider preview'})
        with self.assertRaises(WorkflowError): confirm(self.document.id,self.owner,result['token'],True)
        result=preview(self.document.id,self.owner)
        configure(self.root,self.owner.pk,KEY+'rotated')
        with self.assertRaises(WorkflowError): confirm(self.document.id,self.owner,result['token'],True)
        result=preview(self.document.id,self.owner)
        with patch('django.core.signing.time.time',return_value=time.time()+601):
            with self.assertRaises(WorkflowError): confirm(self.document.id,self.owner,result['token'],True)
        with self.assertRaises(WorkflowError): confirm(self.document.id,self.owner,result['token']+'x',True)
        self.assertFalse(ProviderCall.objects.exists())

    def test_configuration_change_after_queue_blocks_network_without_losing_saved_work(self):
        self.queued()
        previous=self.document.current_revision_id
        configure(self.root,self.owner.pk,KEY+'rotated')
        attempt=claim_next()
        with patch('documents.llm.workflow.subprocess.Popen') as child:
            self.assertFalse(run_hosted(attempt))
            child.assert_not_called()
        self.document.refresh_from_db(); attempt.refresh_from_db()
        self.assertEqual(self.document.current_revision_id,previous)
        self.assertEqual(attempt.error_code,'LLM_CONFIG_CHANGED')
        with self.assertRaises(WorkflowError): retry(self.document.id,self.owner,self.document.lock_version)

    def test_invalid_response_retains_private_failure_and_previous_draft(self):
        self.queued()
        previous=self.document.current_revision_id
        attempt,ok=self.run_fixture(invalid=True)
        self.assertFalse(ok)
        self.assertEqual(attempt.error_code,'LLM_INVALID_OUTPUT')
        self.assertEqual(self.document.current_revision_id,previous)
        response=attempt.assets.get(role='LLM_OUT')
        result=self.client.get(f'/documents/{self.document.id}/assets/{response.id}/')
        self.assertEqual(result.status_code,200)
        self.assertIn('attachment',result['Content-Disposition'])
        self.assertEqual(result['Content-Security-Policy'],"default-src 'none'; sandbox")
        result.close()

    def test_deletion_revokes_call_outputs_and_metadata_and_late_publish(self):
        self.queued(); self.run_fixture()
        self.document.refresh_from_db()
        asset=self.document.assets.get(role='LLM_OUT')
        request_deletion(self.document.id,self.owner,self.document.lock_version)
        self.assertEqual(self.client.get(f'/documents/{self.document.id}/assets/{asset.id}/').status_code,404)
        finish_deletions()
        self.assertFalse(ProviderCall.objects.exists())
        self.assertFalse((self.root/'attempts'/str(self.document.id)).exists())

    def test_owner_isolation_csrf_and_account_bound_credential(self):
        result=preview(self.document.id,self.owner)
        outsider=get_user_model().objects.create_user('hosted-outsider')
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(f'/documents/{self.document.id}/hosted/').status_code,404)
        self.assertEqual(self.client.post(f'/documents/{self.document.id}/hosted/confirm/',{'token':result['token'],'consent':'on'}).status_code,404)
        self.assertContains(self.client.get('/documents/hosted/'),'Not enabled for your account')
        with self.assertRaises(ProviderError): load_configuration(self.root,outsider.pk)
        csrf=Client(enforce_csrf_checks=True); csrf.force_login(self.owner)
        self.assertEqual(csrf.post(f'/documents/{self.document.id}/hosted/confirm/',{'token':result['token'],'consent':'on'}).status_code,403)

    def test_private_key_files_config_tampering_and_explicit_diagnostic_authorisation(self):
        profile=load_configuration(self.root,self.owner.pk)
        self.assertEqual(controlled_path(profile.values['key_reference']).stat().st_mode & 0o077,0)
        with patch('documents.management.commands.test_llm.subprocess.Popen') as child:
            with self.assertRaises(CommandError): call_command('test_llm',stdout=StringIO())
            child.assert_not_called()
        values=copy.deepcopy(profile.values); values['base_url']='http://127.0.0.1'
        write_private(self.root,'llm/config.json',canonical(values))
        with self.assertRaises(ProviderError): load_configuration(self.root,self.owner.pk)
        with self.assertRaises(WorkflowError): preview(self.document.id,self.owner)

    def test_cancelled_running_call_cannot_publish_and_deletion_waits_for_client_stop(self):
        self.queued()
        attempt=claim_next()
        child=Mock(pid=987654321,returncode=None)
        child.poll.return_value=None
        def cancel():
            self.document.refresh_from_db()
            request_deletion(self.document.id,self.owner,self.document.lock_version)
            finish_deletions()
            self.assertTrue(Document.objects.filter(pk=self.document.id).exists())
            return True
        with patch('documents.llm.workflow.subprocess.Popen',return_value=child),patch('documents.llm.workflow.stop_child') as stop:
            self.assertFalse(run_hosted(attempt,cancel))
            stop.assert_called_once_with(child)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status,'CANCELLED')
        self.assertIsNotNone(attempt.finished_at)
        finish_deletions()
        self.assertFalse(ProviderCall.objects.exists())
        self.assertFalse((self.root/'attempts'/str(self.document.id)).exists())

    def test_late_response_cannot_replace_a_changed_base_revision_or_report_success(self):
        self.queued()
        attempt=claim_next()
        original_factory=self.fake_child()
        def concurrent_save(command,**kwargs):
            child=original_factory(command,**kwargs)
            old=self.document.current_revision
            newer=RecordRevision.objects.create(document=self.document,revision_number=old.revision_number+1,parent=old,
                attempt=old.attempt,actor='USER',payload=old.payload,check_report=old.check_report)
            Document.objects.filter(pk=self.document.pk).update(current_revision=newer)
            return child
        with patch('documents.llm.workflow.subprocess.Popen',side_effect=concurrent_save),patch('documents.llm.workflow.stop_child'):
            self.assertFalse(run_hosted(attempt))
        attempt.refresh_from_db(); self.document.refresh_from_db()
        self.assertEqual(attempt.error_code,'STALE_DRAFT')
        self.assertEqual(self.document.current_revision.actor,'USER')
        self.assertEqual(ProviderCall.objects.get(attempt=attempt).provenance['outcome'],'STALE_DRAFT')
        self.assertTrue(attempt.assets.filter(role='LLM_OUT').exists())

    def test_modified_consent_input_blocks_client_start_and_preserves_saved_revision(self):
        self.queued()
        attempt=claim_next()
        body=attempt.assets.get(role='LLM_IN')
        controlled_path(body.relative_path).write_bytes(b'changed')
        previous=self.document.current_revision_id
        with patch('documents.llm.workflow.subprocess.Popen') as child:
            self.assertFalse(run_hosted(attempt))
            child.assert_not_called()
        self.document.refresh_from_db()
        self.assertEqual(self.document.current_revision_id,previous)

    def test_real_client_subprocess_uses_private_key_and_minimal_environment_with_fake_exchange(self):
        self.queued()
        attempt=claim_next()
        evidence,_,_,_=source_input(self.document)
        raw=message(suggestions(evidence))
        actual_popen=subprocess.Popen
        def fixture_client(command,**kwargs):
            workspace=Path(command[-1])
            write_private(workspace,'fixture-response.json',raw)
            self.assertEqual(set(kwargs['env']),{'PATH','LANG'})
            code='import os,sys; from pathlib import Path; from unittest.mock import patch; from documents.llm.run import main; assert "DJANGO_SETTINGS_MODULE" not in os.environ; response=(Path(sys.argv[2])/"fixture-response.json").read_bytes(); fake=patch("documents.llm.run.exchange",return_value=(response,{"http_status":200,"request_id":"req_subprocess_fixture","duration_ms":1,"request_sent":True},None)); fake.start(); main(sys.argv[1:])'
            return actual_popen([sys.executable,'-c',code,command[-2],command[-1]],**kwargs)
        with patch('documents.llm.workflow.subprocess.Popen',side_effect=fixture_client):
            self.assertTrue(run_hosted(attempt))
        attempt.refresh_from_db()
        self.assertEqual(attempt.status,'SUCCEEDED')
        for asset in attempt.assets.filter(role__in=['LLM_IN','LLM_OUT','LLM_META']):
            with open_verified(asset) as handle: self.assertNotIn(KEY.encode(),handle.read())
