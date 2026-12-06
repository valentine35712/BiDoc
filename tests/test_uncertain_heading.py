from django.test import SimpleTestCase

from documents.extraction import extract
from tests.test_extraction import evidence_for


class UncertainHeadingTests(SimpleTestCase):
    def evidence(self,label='qry',confidence='21.0',description='Description'):
        value=evidence_for([(100,[(20,description),(400,label),(700,'Unit'),(745,'price'),(1000,'Amount')]),
                            (140,[(20,'Paper'),(400,'2'),(700,'10.00'),(1000,'20.00')])])
        for token in value['tokens']:
            if token['text']==label:token['confidence']=confidence
        return value

    def test_three_exact_headings_and_one_uncertain_heading_offer_partial_candidates(self):
        evidence=self.evidence();record=extract(evidence)['record']
        self.assertEqual(len(record['rows']),1);self.assertEqual(record['row_status'],'PARTIAL')
        self.assertIn('heading is uncertain',record['row_reason'])
        self.assertEqual(record['rows'][0]['quantity']['value'],'2')
        self.assertEqual(record['rows'][0]['amount']['value'],2000)
        self.assertFalse(record['rows_confirmed'])
        token=next(token for token in evidence['tokens'] if token['text']=='qry')
        self.assertIn(token['id'],record['row_evidence'][0]['token_ids'])
        self.assertIn('qry',[token['text'] for token in evidence['tokens']])

    def test_high_confidence_unrecognised_label_is_not_silently_reinterpreted(self):
        record=extract(self.evidence(confidence='95.0'))['record']
        self.assertEqual(record['row_status'],'UNSUPPORTED');self.assertEqual(record['rows'],[])

    def test_two_uncertain_headings_do_not_establish_a_supported_table(self):
        record=extract(self.evidence(description='Unreadable'))['record']
        self.assertEqual(record['row_status'],'UNSUPPORTED');self.assertEqual(record['rows'],[])
