from django.test import SimpleTestCase

from documents.reconstruction.analyze import explicit_table,group_lines


def word(identity,text,x,y,w=70,h=16):
    return {'id':identity,'text':text,'quad':[
        [x*1000,y*1000],[(x+w)*1000,y*1000],
        [(x+w)*1000,(y+h)*1000],[x*1000,(y+h)*1000]]}


class TableGeometryTests(SimpleTestCase):
    def test_short_fragments_and_earlier_amounts_do_not_split_table_rows(self):
        runs=[word('metadata','Invoice No.',20,100,110),
              word('qty','Qty',400,98,35,27),word('description','Description',560,102,115),
              word('price','Price',900,102,50)]
        for row in range(3):
            y=155+row*52
            runs.extend([word(f'q{row}','1',400,y,10,14),word(f'd{row}','Services',560,y,85,14),
                         word(f'p{row}','$10.00',900,y-1,65,18)])
        runs.extend([word('tiny','7',580,155,12,2),word('dash','-',914,155,2,2)])
        lines=group_lines(runs)
        self.assertEqual(sorted(run['id'] for line in lines for run in line),sorted(run['id'] for run in runs))
        table=explicit_table(runs,1100,800)
        self.assertEqual((table['rows'],table['columns']),(4,3))
        cells={(cell['row'],cell['column']):cell['run_ids'] for cell in table['cells']}
        self.assertEqual(set(cells[1,1]),{'d0','tiny'});self.assertEqual(set(cells[1,2]),{'p0','dash'})
        self.assertNotIn('metadata',[identity for cell in table['cells'] for identity in cell['run_ids']])
        for row in range(3):
            self.assertIn(f'q{row}',cells[row+1,0]);self.assertIn(f'd{row}',cells[row+1,1]);self.assertIn(f'p{row}',cells[row+1,2])

    def test_wrapped_or_single_cell_body_is_uncertain_instead_of_truncated(self):
        runs=[word('item','Item',20,30),word('price','Price',300,30),
              word('first','Service',20,70),word('amount','10.00',300,70),word('continuation','Continuation',20,100,120),
              word('second','Other',20,140),word('amount2','20.00',300,140)]
        self.assertEqual(explicit_table(runs,600,800),{'uncertain':True})

    def test_rotated_tall_label_does_not_merge_separate_body_lines(self):
        runs=[word('rotated','RECEIPT',5,30,15,170),word('one','ONE',100,60),word('two','TWO',100,110)]
        lines=group_lines(runs)
        self.assertEqual(len(lines),3)
        self.assertEqual({tuple(run['id'] for run in line) for line in lines},{('rotated',),('one',),('two',)})
