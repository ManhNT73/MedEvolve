"""Common format of a retrieval run: work/runs/<name>.parquet."""
import pyarrow as pa
import pyarrow.parquet as pq

SCHEMA = pa.schema([('query_id', pa.string()), ('doc_id', pa.string()), ('doc_language', pa.string()),
                    ('pmid', pa.string()), ('rank', pa.int64()), ('score', pa.float64())])


def run_path(cfg, name):
    return cfg['paths']['work'] / 'runs' / f'{name}.parquet'


def save_run(cfg, name, rows):
    path = run_path(cfg, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    pq.write_table(pa.Table.from_pylist([{k: r[k] for k in SCHEMA.names} for r in rows], schema=SCHEMA), tmp, compression='zstd')
    tmp.replace(path)


def load_run(cfg, name):
    return pq.read_table(run_path(cfg, name), columns=SCHEMA.names).to_pylist()
