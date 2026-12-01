"""BM25 baselines: Vietnamese query (bm25_vi) and paired English query (bm25_en).

python -m medevolve.bm25
"""
import tantivy

from .common import config, queries
from .index import analyzer, open_index, vietnamese_ids
from .runs import save_run


def search(cfg):
    index = open_index(cfg)
    searcher, tokens, registry = index.searcher(), analyzer(), vietnamese_ids(cfg)
    for language in ('vi', 'en'):
        rows = []
        for q in queries(cfg):
            terms = list(dict.fromkeys(tokens.analyze(q[language])))
            query = tantivy.Query.boolean_query([(tantivy.Occur.Should, tantivy.Query.term_query(index.schema, 'content', t))
                                                 for t in terms])
            hits = searcher.search(query, limit=cfg['retrieval']['top_k']).hits if terms else []
            for rank, (score, address) in enumerate(hits, 1):
                stored = searcher.doc(address).to_dict()
                cid = stored['doc_id'][0]
                vietnamese = registry.execute('SELECT 1 FROM docs WHERE doc_id=?', (cid,)).fetchone()
                rows.append(dict(query_id=q['id'], doc_id=cid, doc_language='vi' if vietnamese else 'en',
                                 pmid=(stored.get('pmid') or [''])[0], rank=rank, score=float(score)))
        save_run(cfg, f'bm25_{language}', rows)
        print(f'bm25_{language}: {len(rows)} hits', flush=True)


if __name__ == '__main__':
    search(config())
