"""Build one shared Vietnamese + English BM25 index (Tantivy).

python -m medevolve.index
"""
import json
import sqlite3

import tantivy

from .common import config, has_body, read_rows, shards, write_json

FIELDS = ('doc_id', 'pmid', 'title', 'text', 'url')


def analyzer():
    """Simple tokenizer, lowercase, English stop words and stemmer, applied to both languages."""
    return (tantivy.TextAnalyzerBuilder(tantivy.Tokenizer.simple()).filter(tantivy.Filter.lowercase())
            .filter(tantivy.Filter.stopword('english')).filter(tantivy.Filter.stemmer('english')).build())


def index_dir(cfg):
    return cfg['paths']['work'] / 'index'


def open_index(cfg):
    dest = index_dir(cfg)
    if not (dest / 'manifest.json').exists():
        raise ValueError('Index is missing or incomplete; run: python -m medevolve.index')
    return tantivy.Index.open(str(dest))


def vietnamese_ids(cfg):
    return sqlite3.connect(f'file:{index_dir(cfg) / "vietnamese_ids.sqlite"}?mode=ro', uri=True)


def build(cfg):
    dest = index_dir(cfg)
    if dest.exists():
        raise SystemExit(f'{dest} already exists; remove it to rebuild')
    dest.mkdir(parents=True)
    schema = tantivy.SchemaBuilder()
    schema.add_text_field('content', tokenizer_name='default')
    for name in FIELDS:
        schema.add_text_field(name, stored=True, tokenizer_name='raw')
    index = tantivy.Index(schema.build(), path=str(dest))
    writer = index.writer(cfg['index']['writer_heap_bytes'], cfg['index']['threads'])
    registry = sqlite3.connect(str(dest / 'vietnamese_ids.sqlite'))
    registry.execute('CREATE TABLE docs (doc_id TEXT PRIMARY KEY)')
    tokens, counts = analyzer(), dict(en=0, vi=0)
    for language in ('en', 'vi'):
        for shard in shards(cfg['paths'][f'corpus_{language}']):
            for row in read_rows(shard):
                if not has_body(row):
                    continue
                cid, title = row.get('chunk_id') or row.get('doc_id'), row.get('title') or ''
                if language == 'vi':
                    registry.execute('INSERT INTO docs VALUES (?)', (cid,))     # fails on duplicate IDs
                pmid = row.get('pmid') or (row.get('metadata') or {}).get('pmid', '')
                writer.add_document(tantivy.Document(
                    content=[' '.join(tokens.analyze(title + '\n' + row['text']))], doc_id=[cid], title=[title],
                    text=[row['text']], pmid=[str(pmid)], url=[str(row.get('url') or '')]))
                counts[language] += 1
            writer.commit()
            registry.commit()
            print(f'indexed {shard.name}: {counts}', flush=True)
    writer.wait_merging_threads()
    registry.close()
    write_json(dest / 'manifest.json', dict(documents_by_language=counts))
    print(json.dumps(counts))


if __name__ == '__main__':
    build(config())
