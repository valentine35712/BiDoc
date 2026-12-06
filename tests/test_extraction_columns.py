from django.test import SimpleTestCase

from documents.extraction import extract
from tests.test_extraction import evidence_for


class ColumnFieldTests(SimpleTestCase):
    def test_table_heading_is_never_a_supplier_and_created_date_is_labelled(self):
        evidence=evidence_for([(20,[(20,'Created:'),(100,'19'),(130,'November'),(240,'2026')]),
                               (100,[(20,'First'),(80,'LLP'),(700,'Second'),(790,'Inc.')]),
                               (260,[(20,'Item'),(700,'Price')]),(310,[(20,'Paper'),(700,'12.00')]),
                               (370,[(20,'Total:'),(700,'12.00')])])
        result=extract(evidence)['record']
        self.assertEqual(result['fields']['supplier']['state'],'AMBIGUOUS')
        self.assertNotIn('Item',result['fields']['supplier']['raw'])
        self.assertEqual(result['fields']['document_date']['value'],'2026-11-19')

    def test_far_column_date_is_not_an_identifier_and_same_column_id_below_is_used(self):
        evidence=evidence_for([(20,[(20,'Reference'),(700,'19'),(740,'November'),(850,'2026')]),
                               (90,[(20,'Invoice'),(100,'No.'),(700,'Qty'),(760,'Description'),(950,'Price')]),
                               (115,[(20,'B-009872')])])
        result=extract(evidence)['record']
        self.assertEqual(result['fields']['document_number']['value'],'B-009872')
        self.assertEqual(result['fields']['document_date']['value'],'2026-11-19')
        self.assertNotIn('November',result['fields']['document_number']['raw'])
