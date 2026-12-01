"""Build the 8 rankings: BM25 VI, BM25 EN, BGE-M3, Hybrid (RRF of BM25 VI and BGE-M3), each with and without KG.

KG reranking, applied to every top-1000 candidate list:
    min-max(baseline score) + lambda * field / max(field)
field is BM25 over concept IDs: the query concepts (negated mentions excluded) plus, at lower weight,
non-generic concepts shared by the first documents of that baseline. All values come from config.json.

python -m medevolve.rerank      writes work/rankings.jsonl and work/pairs.jsonl (no API calls)
"""
import json
import math
from collections import Counter, defaultdict

import duckdb
import pyarrow as pa
import tantivy

from .common import config, digest, read_jsonl, write_jsonl, queries
from .index import open_index
from .runs import load_run

BASELINES = ('bm25_vi', 'bm25_en', 'bge', 'hybrid')
EN_LINKS = 'en_links'


def document_id(row, vi_docs):
    """Chunk-level hit -> article-level document ID."""
    if row['doc_language'] == 'vi':
        return vi_docs[row['doc_id']]
    pmid = str(row['pmid'] or '').strip()
    if not pmid.isdigit() and not pmid.upper().startswith('PMC'):
        pmid = row['doc_id'].split(':ck:')[0]
    if not (pmid.isdigit() or pmid.upper().startswith('PMC')):
        raise ValueError('Missing PMID/PMCID: ' + row['doc_id'])
    return 'en:' + pmid.upper()


def load_baselines(cfg):
    db = duckdb.connect(str(cfg['paths']['work'] / 'documents.duckdb'), read_only=True)
    vi_docs = dict(db.execute('SELECT raw_id,document_id FROM vi_docs').fetchall())
    db.close()
    text = {q['id']: q for q in queries(cfg)}
    baselines = {}
    for run in ('bm25_vi', 'bm25_en', 'bge'):
        by_query = defaultdict(list)
        for row in load_run(cfg, run):
            by_query[row['query_id']].append(row)
        if set(by_query) != set(text):
            raise ValueError(f'Run {run} does not cover exactly the test queries')
        for qid, rows in by_query.items():
            docs, scores, chunks = [], {}, {}
            for r in sorted(rows, key=lambda r: (r['rank'], r['doc_id'])):
                d = document_id(r, vi_docs)
                if d not in scores:             # a document ranks at its best chunk
                    docs.append(d)
                    scores[d], chunks[d] = r['score'], r['doc_id']
            baselines[qid, run] = dict(query=text[qid]['en' if run == 'bm25_en' else 'vi'],
                                       docs=docs[:cfg['retrieval']['top_k']], scores=scores, chunks=chunks)
    for qid in text:
        parts = [baselines[qid, 'bm25_vi'], baselines[qid, 'bge']]
        baselines[qid, 'hybrid'] = reciprocal_rank_fusion(parts, cfg['retrieval']['rrf_k'], cfg['retrieval']['top_k'])
    return baselines


def reciprocal_rank_fusion(parts, k, depth):
    score = defaultdict(float)
    for part in parts:
        for i, d in enumerate(part['docs'], 1):
            score[d] += 1 / (k + i)
    docs = sorted(score, key=lambda d: (-score[d], d))[:depth]
    # Text shown to the judges: the chunk from the list that ranks the document higher.
    chunks = {d: min((p for p in parts if d in p['chunks'] and d in p['docs']),
                     key=lambda p: p['docs'].index(d))['chunks'][d] for d in docs}
    return dict(query=parts[0]['query'], docs=docs, scores={d: score[d] for d in docs}, chunks=chunks)


def query_concepts(cfg, mapping):
    rows = read_jsonl(cfg['paths']['work'] / 'mentions.jsonl')
    return {r['query_id']: {mapping[m['linked_concept_id']] for m in r['mentions']
                            if m['linked_concept_id'] in mapping and 'negated' not in m['context_flags']} for r in rows}


def concept_index(cfg, mapping, candidates, seeds):
    """Concept sets, salience (Vietnamese ABOUT / PubMed major topic) and corpus statistics."""
    work = cfg['paths']['work']
    db = duckdb.connect(str(work / 'documents.duckdb'), read_only=True)
    db.execute('SET memory_limit=?', [cfg['duckdb']['memory_limit']])
    db.execute(f"SET threads={int(cfg['duckdb']['threads'])}")
    docs = sorted(candidates)
    english = [d for d in docs if d.startswith('en:')]
    db.register('cand', pa.table({'document_id': docs}))
    concepts, salient, en_concepts = defaultdict(set), defaultdict(set), defaultdict(set)
    for d, e in db.execute(f"SELECT DISTINCT document_id,equivalence_id FROM {EN_LINKS} JOIN cand USING(document_id) WHERE document_id LIKE 'en:%'").fetchall():
        en_concepts[d].add(e)
    memory = duckdb.connect()
    memory.register('p', pa.table({'pmid': [d[3:] for d in english]}))
    manifest = str(cfg['paths']['en_mesh_manifest'] / '*.parquet')
    major = {'en:' + p: {'MESH:' + x for x in (m or [])} for p, m in memory.execute(
        f"SELECT pmid,major_descriptor_uis FROM read_parquet('{manifest}') JOIN p USING(pmid)").fetchall()}
    memory.close()
    en_n, en_total = db.execute(f"SELECT count(DISTINCT document_id),count(*) FROM {EN_LINKS} WHERE document_id LIKE 'en:%'").fetchall()[0]
    con = duckdb.connect()
    con.register('cand', pa.table({'document_id': docs}))
    con.execute(f"CREATE VIEW p AS SELECT equivalence_id c,document_id,about FROM read_parquet('{work / 'vi_postings.parquet'}')")
    for e, d, about in con.execute('SELECT c,document_id,bool_or(about) FROM p JOIN cand USING(document_id) GROUP BY c,document_id').fetchall():
        concepts[d].add(e)
        if about:
            salient[d].add(e)
    for d in english:
        concepts[d] = en_concepts.get(d, set())
        salient[d] = {mapping[x] for x in major.get(d, set()) if x in mapping}
    wanted = sorted(set().union(*seeds.values()) | {e for es in concepts.values() for e in es})
    con.register('cc', pa.table({'c': wanted}))
    vi_df = dict(con.execute('SELECT c,count(DISTINCT document_id) FROM p JOIN cc USING(c) GROUP BY c').fetchall())
    vi_n, vi_total = con.execute('SELECT count(DISTINCT document_id),count(DISTINCT (c,document_id)) FROM p').fetchall()[0]
    con.close()
    db.register('cc', pa.table({'c': wanted}))
    en_df = dict(db.execute(f"SELECT c,count(DISTINCT document_id) FROM {EN_LINKS} JOIN cc ON equivalence_id=c WHERE document_id LIKE 'en:%' GROUP BY c").fetchall())
    db.close()
    return dict(concepts=concepts, salient=salient, df={e: vi_df.get(e, 0) + en_df.get(e, 0) for e in wanted},
                ndocs=en_n + vi_n, average=dict(vi=vi_total / vi_n, en=en_total / en_n))


def concept_field(params, index, seeds, docs):
    N, df, k1, b = index['ndocs'], index['df'], params['k1'], params['b']
    idf = lambda e: math.log(1 + (N - df.get(e, 0) + .5) / (df.get(e, 0) + .5))
    shared = Counter()
    for d in docs[:params['feedback_docs']]:
        shared.update(index['concepts'].get(d, set()))
    extra = {e for e, n in shared.items() if n >= params['feedback_min'] and e not in seeds
             and df.get(e, 0) <= params['generic_share'] * N}
    field = {}
    for d in docs:
        concepts = index['concepts'].get(d, set())
        total = 0
        for e in concepts & (seeds | extra):
            tf = 1. if e in index['salient'].get(d, ()) else params['minor_tf']
            norm = tf + k1 * (1 - b + b * len(concepts) / index['average'][d[:2]])
            total += (1 if e in seeds else params['feedback_weight']) * idf(e) * (k1 + 1) * tf / norm
        field[d] = total
    return field


def rerank(docs, scores, field, lam, top=10):
    low, high = min(scores[d] for d in docs), max(scores[d] for d in docs)
    peak = max((field.get(d, 0) for d in docs), default=0)
    order = {d: i for i, d in enumerate(docs)}

    def score(d):
        base = (scores[d] - low) / (high - low) if high > low else 0
        return base + (lam * field.get(d, 0) / peak if peak > 0 else 0)
    return sorted(docs, key=lambda d: (-score(d), order[d]))[:top]


def pair_texts(cfg, rankings, baselines):
    """Text of every (query, document) pair to be judged: the chunk retrieved by that baseline."""
    index = open_index(cfg)
    searcher = index.searcher()
    vietnamese = {q['id']: q['vi'] for q in queries(cfg)}
    pairs = {}
    for row in sorted(rankings, key=lambda r: (r['query_id'], r['run'])):    # deterministic chunk choice
        for d in row['documents']:
            if (row['query_id'], d) in pairs:
                continue
            base = baselines[row['query_id'], row['run']]
            hits = searcher.search(tantivy.Query.term_query(index.schema, 'doc_id', base['chunks'][d]), limit=1).hits
            text = (searcher.doc(hits[0][1]).to_dict().get('text') or [''])[0] if hits else ''
            if not text.strip():
                raise ValueError(f"No indexed text for chunk {base['chunks'][d]}")
            # A pair is judged once, always against the original Vietnamese query.
            pairs[row['query_id'], d] = dict(query_id=row['query_id'], doc_id=d, query=vietnamese[row['query_id']],
                                             text=text, text_sha256=digest(text))
    return [pairs[k] for k in sorted(pairs)]


def build_rankings(cfg):
    mapping = json.loads((cfg['paths']['work'] / 'kg/identity.json').read_text())['mapping']
    baselines = load_baselines(cfg)
    seeds = query_concepts(cfg, mapping)
    index = concept_index(cfg, mapping, {d for v in baselines.values() for d in v['docs']}, seeds)
    rankings = []
    for (qid, run), base in sorted(baselines.items()):
        field = concept_field(cfg['kg_rerank'], index, seeds[qid], base['docs'])
        for method, documents in (('baseline', base['docs'][:10]),
                                  ('kg', rerank(base['docs'], base['scores'], field, cfg['kg_rerank']['lambda']))):
            rankings.append(dict(query_id=qid, run=run, method=method, documents=documents))
    return rankings, baselines


def main():
    cfg = config()
    rankings, baselines = build_rankings(cfg)
    write_jsonl(cfg['paths']['work'] / 'rankings.jsonl', rankings)
    pairs = pair_texts(cfg, rankings, baselines)
    write_jsonl(cfg['paths']['work'] / 'pairs.jsonl', pairs)
    print(f'rankings={len(rankings)} pairs_to_judge={len(pairs)}')


if __name__ == '__main__':
    main()
