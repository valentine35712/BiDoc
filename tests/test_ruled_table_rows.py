from django.test import SimpleTestCase

from documents.reconstruction.analyze import explicit_table
from tests.test_layout_tables import word


def rule(y,width=610):
    return {'box':[10_000,y*1000,width*1000,1000]}


def page(wrapped=False,first='Service',rows=2):
    runs=[word('description','Description',20,30,140),word('qty','Qty',330,30,35),
          word('rate','Rate',420,30,45),word('amount','Amount',520,30,75)]
    for row in range(rows):
        y=85+row*50
        runs.extend([word(f'd{row}',first if row==0 else 'Other',20,y,140),
                     word(f'q{row}','2',340,y+8 if wrapped and row==0 else y,15),
                     word(f'r{row}','10.00',420,y+8 if wrapped and row==0 else y,55),
                     word(f'a{row}','20.00',535,y+8 if wrapped and row==0 else y,55)])
        if wrapped and row==0:runs.append(word('continued','continued description',20,109,200))
    return runs


class RuledTableRowTests(SimpleTestCase):
    def test_wrapped_description_and_centred_numbers_share_one_ruled_row(self):
        runs=page(wrapped=True)
        table=explicit_table(runs,650,800,rules=[rule(60),rule(130),rule(180)])
        self.assertEqual((table['rows'],table['columns']),(3,4))
        cells={(c['row'],c['column']):c['run_ids'] for c in table['cells']}
        self.assertEqual(cells[1,0],['d0','continued'])
        self.assertEqual(cells[1,1],['q0']);self.assertEqual(cells[2,0],['d1'])
        self.assertEqual({i for c in table['cells'] for i in c['run_ids']},{w['id'] for w in runs})

    def test_quantity_summary_outside_first_column_is_not_an_extra_row(self):
        for borders in ([],[rule(60),rule(130),rule(180)]):
            with self.subTest(ruled=bool(borders)):
                runs=page()+[word('label','Total items',330,215,130),word('count','4',550,215,20)]
                table=explicit_table(runs,650,800,rules=borders)
                self.assertEqual((table['rows'],table['columns']),(3,4))
                self.assertFalse({'label','count'} & {i for c in table['cells'] for i in c['run_ids']})

    def test_summary_like_product_descriptions_are_retained(self):
        for label in ('Shipping box','Delivery service','Synthetic oil','Total items','Tax'):
            with self.subTest(label=label):
                table=explicit_table(page(first=label),650,800)
                self.assertEqual((table['rows'],table['columns']),(3,4))
                self.assertIn('d0',[i for c in table['cells'] for i in c['run_ids']])

    def test_open_final_row_is_not_silently_dropped_at_last_rule(self):
        table=explicit_table(page(),650,800,rules=[rule(60),rule(130)])
        self.assertEqual((table['rows'],table['columns']),(3,4))
        self.assertIn('d1',[i for c in table['cells'] for i in c['run_ids']])

    def test_partial_product_named_total_items_in_second_description_column_is_retained(self):
        runs=[word('qty','Qty',20,30,40),word('description','Description',220,30,140),word('price','Price',500,30,55),
              word('q0','1',30,80,15),word('d0','Service',220,80,100),word('p0','5.00',500,80,55),
              word('d1','Total items',220,130,140),word('p1','8.00',500,130,55)]
        table=explicit_table(runs,650,800)
        self.assertEqual((table['rows'],table['columns']),(3,3))
        self.assertEqual(next(c['run_ids'] for c in table['cells'] if (c['row'],c['column'])==(2,1)),['d1'])

    def test_two_column_shipping_product_is_not_a_shipping_charge_footer(self):
        runs=[word('item','Item',20,30,100),word('price','Price',500,30,55),
              word('d0','Shipping box',20,80,140),word('p0','5.00',500,80,55)]
        table=explicit_table(runs,650,800)
        self.assertEqual((table['rows'],table['columns']),(2,2))

    def test_short_decorative_rules_do_not_establish_wrapped_rows(self):
        table=explicit_table(page(wrapped=True),650,800,rules=[rule(60,100),rule(130,100),rule(180,100)])
        self.assertEqual(table,{'uncertain':True})

    def test_more_than_ten_data_rows_remain_explicitly_over_limit(self):
        table=explicit_table(page(rows=11),650,800,rules=[rule(60)]+[rule(130+50*i) for i in range(11)])
        self.assertEqual(table,{'overflow':True})

    def test_empty_bordered_band_does_not_invent_an_empty_data_row(self):
        runs=page()
        for run in runs:
            if run['id'].endswith('0') or run['id'].endswith('1'):
                for point in run['quad']:point[1]+=25_000
        table=explicit_table(runs,650,800,rules=[rule(60),rule(90),rule(140),rule(200)])
        self.assertEqual((table['rows'],table['columns']),(3,4))
