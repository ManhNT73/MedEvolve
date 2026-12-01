"""Annotate documents with KG concept IDs (independent of any query).

  Vietnamese: dictionary matching of VietMedKG aliases (matching.py).
  English:    MeSH descriptors indexed by PubMed (external manifest).

python -m medevolve.annotate [--workers 16]
"""
import argparse
import collections
import json
import multiprocessing
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .common import config, digest, has_body, read_rows, shards
from .kg import promote_same_group, read_csv
from .matching import Matcher, map_document

MATCHER = RULES = None


def clean_url(url):
    """Drop fragments and tracking parameters, keep parameters that identify the content."""
    url = (url or '').split('#')[0]
    if not url:
        return ''
    u = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(u.query) if not k.lower().startswith('utm_') and k not in ('fbclid', 'gclid')]
    return urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path.rstrip('/'), urlencode(kept), ''))


def vi_registry(cfg):
    """Chunk ID -> document ID. Chunks of one article, same URL or same text share one document."""
    registry, url_owner, text_owner, parents = {}, {}, {}, {}

    def root(cid):
        while cid in parents:
            cid = parents[cid]
        return cid
    for shard in shards(cfg['paths']['corpus_vi']):
        for r in read_rows(shard):
            if not has_body(r):
                continue
            raw, metadata = r['doc_id'], r.get('metadata') or {}
            cid = 'vi:' + (metadata.get('original_doc_id') or raw)
            url = clean_url(r.get('url'))
            if not metadata.get('original_doc_id'):
                text_key = digest(' '.join(unicodedata.normalize('NFC', r['text']).split()))
                owners = [registry[x] for x in (url_owner.get(url), text_owner.get(text_key)) if x]
                if owners:
                    roots = {root(c) for c in owners} | {root(cid)}
                    cid = min(roots)
                    for old in roots - {cid}:
                        parents[old] = cid
                if url:
                    url_owner[url] = raw
                text_owner[text_key] = raw
            registry[raw] = cid
    return {raw: root(cid) for raw, cid in registry.items()}


def init_worker(rules, aliases):
    global MATCHER, RULES
    RULES, MATCHER = rules, Matcher(aliases)


def annotate_shard(path):
    links = []
    for doc in read_rows(path):
        if has_body(doc):
            found, _ = map_document(doc, MATCHER, RULES)
            links += [(r['vmk_id'], r['doc_id'], r['relation'] == 'ABOUT') for r in found if r['status'] == 'accepted']
    return str(path), links


def main(workers):
    cfg = config()
    work = cfg['paths']['work']
    mapping = json.loads((work / 'kg/identity.json').read_text())['mapping']
    registry = vi_registry(cfg)
    print(f'Vietnamese records: {len(registry)}, documents: {len(set(registry.values()))}', flush=True)
    aliases = [r for r in promote_same_group(read_csv(work / 'kg/aliases.csv'), mapping) if r['status'] == 'accept']
    links = []
    files = shards(cfg['paths']['corpus_vi'])
    with multiprocessing.Pool(workers, init_worker, (cfg['vi_mapping'], aliases)) as pool:
        for i, (path, found) in enumerate(pool.imap_unordered(annotate_shard, files), 1):
            links += found
            print(f'[{i}/{len(files)}] {len(found)} links  {path}', flush=True)
    table = pa.table(dict(zip(('entity_id', 'raw_id', 'about'), map(list, zip(*links)))))
    ids = sorted({x[0] for x in links})
    con = duckdb.connect()
    con.register('l', table)
    con.register('v', pa.table(dict(raw_id=list(registry), document_id=list(registry.values()))))
    con.register('m', pa.table(dict(entity_id=ids, equivalence_id=[mapping.get(e, e) for e in ids])))
    postings = con.execute('SELECT equivalence_id,document_id,raw_id AS chunk_id,bool_or(about) about FROM l '
                           'JOIN m USING(entity_id) JOIN v USING(raw_id) GROUP BY ALL ORDER BY equivalence_id').to_arrow_table()
    pq.write_table(postings, work / 'vi_postings.parquet', compression='zstd')
    con.close()
    db = duckdb.connect(str(work / 'documents.duckdb'))
    db.execute('SET memory_limit=?', [cfg['duckdb']['memory_limit']])
    db.register('v', pa.table(dict(raw_id=list(registry), document_id=list(registry.values()))))
    db.execute('CREATE OR REPLACE TABLE vi_docs AS SELECT * FROM v')
    db.register('identities', pa.table(dict(entity_id=list(mapping), equivalence_id=list(mapping.values()))))
    db.execute("CREATE OR REPLACE TABLE en_links AS SELECT DISTINCT equivalence_id,document_id,document_id AS chunk_id FROM "
               "(SELECT 'MESH:' || unnest(descriptor_uis) AS entity_id, 'en:' || pmid AS document_id FROM read_parquet(?) WHERE has_mesh) "
               "JOIN identities USING(entity_id) ORDER BY equivalence_id", [str(cfg['paths']['en_mesh_manifest'] / '*.parquet')])
    print(f'VI postings: {postings.num_rows}, EN links: {db.execute("SELECT count(*) FROM en_links").fetchall()[0][0]}')
    db.close()


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--workers', type=int, default=16)
    main(ap.parse_args().workers)
