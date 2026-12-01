"""Reference KG (merged VietMedKG + MeSH). Read-only: no step adds nodes, edges or aliases to it.

python -m medevolve.kg      writes work/kg/identity.json and work/kg/aliases.csv
"""
import collections
import csv
import re
import unicodedata

from .common import config, write_json
from .matching import key

ALIAS_COLUMNS = ['vmk_id', 'alias', 'status', 'source', 'reason']


def normalize(text):
    return ' '.join(unicodedata.normalize('NFC', text).casefold().split())


def read_csv(path):
    with open(path, encoding='utf-8', newline='') as f:
        return list(csv.DictReader(f))


def load_graph(cfg):
    rows = read_csv(cfg['paths']['kg_nodes'])
    all_ids = {r['id'] for r in rows}
    if len(all_ids) != len(rows):
        raise ValueError('Duplicate KG node IDs')
    nodes = {r['id']: r for r in rows if r['vmk_kind'] != 'noise' and r['label'] != 'MeSH_Category'}
    edges = read_csv(cfg['paths']['kg_edges'])
    if any(e['src'] not in all_ids or e['dst'] not in all_ids for e in edges):
        raise ValueError('Dangling KG edge')
    return nodes, [e for e in edges if e['src'] in nodes and e['dst'] in nodes]


def same_as_groups(nodes, edges):
    """Contract SAME_AS transitively. Returns node ID -> concept ID (MeSH preferred, then VMK)."""
    parent = {n: n for n in nodes}

    def root(n):
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n
    for e in edges:
        if e['type'] == 'SAME_AS':
            a, b = root(e['src']), root(e['dst'])
            parent[a] = b
    groups = collections.defaultdict(list)
    for n in nodes:
        groups[root(n)].append(n)
    preference = lambda n: (0 if n.startswith('MESH:') else 1 if n.startswith('VMK:') else 2, n)
    return {n: min(group, key=preference) for group in groups.values() for n in group}


def alias_table(cfg):
    """VietMedKG aliases with accept / review / block decisions from fixed rules."""
    rules = cfg['vi_mapping']
    entities = [r for r in read_csv(cfg['paths']['kg_nodes']) if r['id'].startswith('VMK:') and r['vmk_kind'] != 'noise']
    blocked = {key(a) for a in rules['block_aliases']}
    review = {key(a) for a in rules['review_aliases']}
    suspicious = re.compile(rules['suspicious_alias_regex'], re.I)
    aliases = {}
    for entity in entities:
        for source in ('name_vi', 'name_en'):
            for alias in entity[source].split('|'):
                alias = alias.strip().strip('()[]{} ')
                k = key(alias)
                if not k or (entity['id'], k) in aliases:
                    continue
                status, reasons = 'accept', []
                if k in blocked:
                    status, reasons = 'block', ['blocked_alias']
                else:
                    if source == 'name_en':
                        reasons.append('english_alias_needs_review')
                    if entity['vmk_kind'] == 'multi':
                        reasons.append('composite_entity')
                    if entity['id'] in rules.get('review_entity_ids', []):
                        reasons.append('node_translation_needs_review')
                    if suspicious.search(alias):
                        reasons.append('suspicious_name')
                    if k in review:
                        reasons.append('generic_alias')
                    if len(k) == 1:
                        # Long western drug names such as amoxicillin can be used directly.
                        drug = entity['label'][4:] == 'Drug' and entity['vmk_kind'] == 'western'
                        if not (drug and re.fullmatch(r'[A-Za-z]{5,}', alias)):
                            reasons.append('single_word_or_abbreviation')
                    if len(k) > 14:
                        reasons.append('very_long_alias')
                    if reasons:
                        status = 'review'
                aliases[entity['id'], k] = dict(vmk_id=entity['id'], alias=alias, status=status, source=source,
                                                reason=';'.join(reasons))
    owners = collections.defaultdict(set)
    for row in aliases.values():
        if row['status'] != 'block':
            owners[key(row['alias'])].add(row['vmk_id'])
    for row in aliases.values():
        if row['status'] != 'block' and len(owners[key(row['alias'])]) > 1:
            row['status'] = 'review'
            row['reason'] = ';'.join(filter(None, [row['reason'], 'shared_alias']))
    return sorted(aliases.values(), key=lambda r: (r['vmk_id'], r['source'], r['alias']))


def promote_same_group(aliases, mapping):
    """For document annotation: accept an alias rejected only for being shared within one SAME_AS group."""
    owners = collections.defaultdict(set)
    for r in aliases:
        if r['status'] != 'block':
            owners[key(r['alias'])].add(r['vmk_id'])
    rows = []
    for r in aliases:
        groups = {mapping.get(i) for i in owners.get(key(r['alias']), ())}
        if r['status'] == 'review' and r['reason'] == 'shared_alias' and len(groups) == 1 and None not in groups:
            r = dict(r, status='accept', reason='shared_alias_same_group')
        rows.append(r)
    return rows


def lexicon(nodes, aliases):
    """Name -> node IDs, for query entity linking."""
    index = collections.defaultdict(set)
    for node_id, node in nodes.items():
        for field in ('name_vi', 'name_en', 'mesh_entry_terms'):
            for term in (node.get(field) or '').split('|'):
                if term.strip():
                    index[normalize(term)].add(node_id)
    for r in aliases:
        if r['status'] == 'accept' and r['vmk_id'] in nodes:
            index[normalize(r['alias'])].add(r['vmk_id'])
    return index


def main():
    cfg = config()
    folder = cfg['paths']['work'] / 'kg'
    folder.mkdir(parents=True, exist_ok=True)
    nodes, edges = load_graph(cfg)
    mapping = same_as_groups(nodes, edges)
    write_json(folder / 'identity.json', dict(mapping=mapping))
    rows = alias_table(cfg)
    with (folder / 'aliases.csv').open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=ALIAS_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f'nodes={len(nodes)} edges={len(edges)} concepts={len(set(mapping.values()))} aliases={len(rows)}')


if __name__ == '__main__':
    main()
