"""Semantic word units; legacy snapshots retain their original interpretation."""
from documents.reconstruction.render import semantic_nodes as legacy_nodes


def semantic_nodes(data):
    if data['schema_version']==1:return legacy_nodes(data)
    by_run={identity:unit for unit in data['word_units'] for identity in unit['run_ids']}
    def text(identities):
        seen=set();words=[]
        for identity in identities:
            unit=by_run[identity]
            if unit['id'] not in seen:words.append(unit['text']);seen.add(unit['id'])
        return ' '.join(words)
    blocks={block['id']:block for block in data['blocks']};tables={table['id']:table for table in data['tables']};result=[]
    for node in data['reading_order']:
        if node['type']=='block':
            block=blocks[node['id']];result.append({'type':'block','text':text(block['run_ids']),'box':block['box']})
        else:
            table=tables[node['id']];lookup={(cell['row'],cell['column']):cell for cell in table['cells']}
            result.append({'type':'table','rows':[[text(lookup[(row,column)]['run_ids']) for column in range(table['columns'])] for row in range(table['rows'])],'box':table['box']})
    return result
