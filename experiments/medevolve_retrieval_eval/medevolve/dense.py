"""BGE-M3 baseline through a dense search API (Vietnamese query).

The API ranks its own collection. Hits are paged through and kept only when their text matches
exactly one record of the local VI+EN index, until top_k local documents are collected.
Server-side coverage of the local corpus is therefore not guaranteed.

API: POST {query, top_k, offset, with_payload} -> {hits: [{id, score, payload: {text, ...}}]}

python -m medevolve.dense            (resumes from per-query checkpoints)
"""
import gzip
import json
import math
import multiprocessing
import os
import re
import time
import urllib.error
import urllib.request

import tantivy

from .common import config, queries
from .index import analyzer, open_index, vietnamese_ids
from .runs import save_run


def request_page(api, url, query, offset):
    body = {'query': query, 'top_k': api['page_size'], 'offset': offset, '-no_save': True,
            'with_payload': ['title', 'text', 'lang', 'url', 'pmid', 'source_id', 'chunk_id', 'doc_id']}
    for attempt in range(api['retries']):
        try:
            request = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                                             headers={'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(request, timeout=api['timeout']) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code < 500 and error.code != 429:
                raise
            failure = error
        except OSError as error:
            failure = error
        if attempt + 1 == api['retries']:
            raise failure
        time.sleep(min(2 ** attempt, 4))


def parse_hits(response):
    if isinstance(response, dict):
        response = next(response[k] for k in ('hits', 'results', 'result', 'docs') if isinstance(response.get(k), list))
    parsed = []
    for hit in response:
        payload = hit.get('payload') or {}
        row = {**payload, **{k: v for k, v in hit.items() if k != 'payload'}}
        point = hit.get('id') or hit.get('doc_id') or payload.get('doc_id')
        score = float(row['score'])
        if point in (None, '') or not math.isfinite(score):
            raise ValueError('API hit needs an ID and a finite score')
        parsed.append(dict(row, api_doc_id=str(point), score=score))
    return parsed


class Resolver:
    """Map an API record to an exact record of the local index; ambiguous matches are rejected."""
    def __init__(self, cfg):
        self.index = open_index(cfg)
        self.searcher = self.index.searcher()
        self.registry = vietnamese_ids(cfg)
        self.tokens = analyzer()

    def language(self, cid):
        return 'vi' if self.registry.execute('SELECT 1 FROM docs WHERE doc_id=?', (cid,)).fetchone() else 'en'

    def candidates(self, field, value):
        if not isinstance(value, str) or not value:
            return []
        result = self.searcher.search(tantivy.Query.term_query(self.index.schema, field, value), limit=100)
        return [] if result.count > 100 else [self.searcher.doc(a).to_dict() for _, a in result.hits]

    def matching(self, candidates, text, language):
        found = {}
        for doc in candidates:
            cid = doc['doc_id'][0]
            doc_language = self.language(cid)
            if (doc.get('text') or [''])[0].strip() == text.strip() and language in (None, doc_language):
                found[cid] = dict(doc_id=cid, pmid=(doc.get('pmid') or [''])[0], doc_language=doc_language)
        return list(found.values())

    def resolve(self, hit):
        language = str(hit.get('lang', '')).lower()
        language = language if language in ('vi', 'en') else None
        text = hit.get('text')
        if not isinstance(text, str) or not text.strip():
            return None
        for key in ('chunk_id', 'corpus_doc_id', 'document_id', 'doc_id', 'source_id', 'api_doc_id'):
            if hit.get(key) is not None:
                value = str(hit[key]).removeprefix('pubmed:::')
                found = self.matching(self.candidates('doc_id', value), text, language)
                if len(found) == 1:
                    return found[0]
        candidates = self.candidates('url', hit.get('url'))
        pmid = hit.get('pmid')
        if not pmid:
            match = re.search(r'pubmed\.ncbi\.nlm\.nih\.gov/(\d+)', str(hit.get('url', '')))
            pmid = match.group(1) if match else None
        if pmid:
            candidates.extend(self.candidates('pmid', str(pmid)))
        found = self.matching(candidates, text, language)
        if not found:
            # Fall back to the four rarest long terms of the text.
            words = sorted(set(self.tokens.analyze(text)), key=lambda t: (-len(t), t))[:24]
            frequency = sorted((self.searcher.doc_freq('content', w), w) for w in words)
            rare = [w for count, w in frequency if count > 0][:4]
            if rare:
                must = [(tantivy.Occur.Must, tantivy.Query.term_query(self.index.schema, 'content', w)) for w in rare]
                result = self.searcher.search(tantivy.Query.boolean_query(must), limit=100)
                if result.count <= 100:
                    found = self.matching([self.searcher.doc(a).to_dict() for _, a in result.hits], text, language)
        return found[0] if len(found) == 1 else None


def retrieve_query(cfg, url, query, transport=request_page):
    api, top_k = cfg['retrieval']['dense'], cfg['retrieval']['top_k']
    resolver, accepted, points, local = Resolver(cfg), [], set(), set()
    for page in range(api['max_pages']):
        hits = parse_hits(transport(api, url, query['vi'], page * api['page_size']))
        new = 0
        for hit in hits:
            if hit['api_doc_id'] in points:
                continue
            points.add(hit['api_doc_id'])
            new += 1
            doc = resolver.resolve(hit)
            if doc is None or doc['doc_id'] in local:
                continue
            local.add(doc['doc_id'])
            accepted.append(dict(query_id=query['id'], score=hit['score'], **doc))
            if len(accepted) >= top_k:
                accepted.sort(key=lambda r: r['score'], reverse=True)
                return [dict(r, rank=i) for i, r in enumerate(accepted, 1)]
        if hits and new == 0:
            raise ValueError('API repeats the same page; offset may be ignored')
        if len(hits) < api['page_size']:
            break
    raise ValueError(f'Only {len(accepted)}/{top_k} local documents found for query {query["id"]}')


def worker(query):
    cfg = config()
    path = cfg['paths']['work'] / 'dense_checkpoints' / f"{query['id']}.json.gz"
    try:
        if not path.exists():
            rows = retrieve_query(cfg, os.environ[cfg['retrieval']['dense']['api_url_env']], query)
            tmp = path.with_name(path.name + '.tmp')
            with gzip.open(tmp, 'wt', encoding='utf-8') as f:
                json.dump(rows, f, ensure_ascii=False)
            tmp.replace(path)
        return query['id'], None
    except Exception as error:
        return query['id'], f'{type(error).__name__}: {error}'


def main():
    cfg = config()
    if not os.getenv(cfg['retrieval']['dense']['api_url_env']):
        raise SystemExit('Set DENSE_API_URL (see .env.example)')
    folder = cfg['paths']['work'] / 'dense_checkpoints'
    folder.mkdir(parents=True, exist_ok=True)
    wanted, failed = queries(cfg), []
    with multiprocessing.Pool(cfg['retrieval']['dense']['workers']) as pool:
        for i, (qid, error) in enumerate(pool.imap_unordered(worker, wanted), 1):
            print(f'{i}/{len(wanted)} query {qid}: {error or "done"}', flush=True)
            if error:
                failed.append(qid)
    if failed:
        raise SystemExit(f'{len(failed)} queries failed; rerun to resume')
    rows = []
    for q in wanted:
        with gzip.open(folder / f"{q['id']}.json.gz", 'rt', encoding='utf-8') as f:
            rows += json.load(f)
    save_run(cfg, 'bge', rows)


if __name__ == '__main__':
    main()
