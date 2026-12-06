from django.test import SimpleTestCase

from documents.reconstruction.analyze import reading_structure


class ReadingSectionTests(SimpleTestCase):
    def word(self,identity,x,y,w=120,h=15):
        return {'id':identity,'text':identity,'quad':[[x*1000,y*1000],[(x+w)*1000,y*1000],
                [(x+w)*1000,(y+h)*1000],[x*1000,(y+h)*1000]]}

    def page(self):
        words=[self.word('heading',20,30,500)]
        for row in range(8):
            words.extend([self.word(f'left-{row}',20,180+28*row),self.word(f'right-{row}',350,180+28*row)])
        words.extend([self.word('cell-a',20,500),self.word('cell-b',350,500)])
        table={'id':'table-001','box':[20_000,500_000,540_000,40_000],
               'cells':[{'run_ids':['cell-a']},{'run_ids':['cell-b']}]}
        return words,table

    def test_headers_and_footers_keep_their_actual_columns(self):
        for header_y in (85,150):
            with self.subTest(header_y=header_y):
                words,table=self.page()
                words.extend([self.word('left-header',20,header_y),self.word('right-header',350,header_y),
                              self.word('left-footer',20,710),self.word('right-footer',350,710)])
                reasons=[];columns,blocks,order=reading_structure(words,[table],600,800,reasons)
                self.assertEqual(len(columns),2)
                by_id={block['id']:block for block in blocks}
                labels=[identity for node in order if node['type']=='block' for identity in by_id[node['id']]['run_ids']]
                self.assertEqual(labels,['heading','left-header']+[f'left-{i}' for i in range(8)]
                                 +['right-header']+[f'right-{i}' for i in range(8)]+['left-footer','right-footer'])
                for block in blocks:
                    for identity in block['run_ids']:
                        if identity.startswith('left-'):self.assertEqual(block['column'],'column-1')
                        elif identity.startswith('right-'):self.assertEqual(block['column'],'column-2')
                self.assertEqual(order[-3],{'type':'table','id':'table-001'})
                self.assertEqual(reasons,[])

    def test_actual_cross_column_overlap_still_requires_inspection(self):
        words,table=self.page()
        words.extend([self.word('crossing',200,120,200),self.word('right-overlap',350,125)])
        reasons=[];columns,blocks,order=reading_structure(words,[table],600,800,reasons)
        self.assertEqual(len(columns),2)
        self.assertIn('overlapping_spanning_reading_order_requires_inspection',[reason['code'] for reason in reasons])
        identities=[identity for block in blocks for identity in block['run_ids']]
        self.assertEqual(set(identities),{word['id'] for word in words}-{'cell-a','cell-b'})
        self.assertEqual(len(identities),len(set(identities)))

    def test_unmodelled_table_keeps_row_order_in_the_partial_transcript(self):
        words=[]
        for row in range(8):
            words.extend([self.word(f'left-{row}',20,180+28*row),self.word(f'right-{row}',350,180+28*row)])
        columns,blocks,order=reading_structure(words,[],600,800,[],allow_columns=False)
        self.assertEqual(len(columns),1)
        by_id={block['id']:block for block in blocks}
        identities=[i for node in order for i in by_id[node['id']]['run_ids']]
        self.assertEqual(identities,[i for row in range(8) for i in (f'left-{row}',f'right-{row}')])
