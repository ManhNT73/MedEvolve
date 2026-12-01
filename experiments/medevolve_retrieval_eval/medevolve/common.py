"""Configuration, paths and small file helpers shared by every step."""
import gzip
import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_env():
    path = ROOT / '.env'
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip().removeprefix('export ')
            if line and not line.startswith('#') and '=' in line:
                name, value = line.split('=', 1)
                os.environ.setdefault(name.strip(), value.strip().strip('"\''))


def config():
    load_env()
    cfg = json.loads(Path(os.getenv('MEDEVOLVE_CONFIG') or ROOT / 'config.json').read_text())
    cfg['paths'] = {k: Path(v) if Path(v).is_absolute() else ROOT / v for k, v in cfg['paths'].items()}
    return cfg


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def queries(cfg):
    return read_jsonl(cfg['paths']['queries'])


def shards(folder):
    found = sorted(p for p in Path(folder).rglob('*') if p.is_file() and p.name.endswith(('.jsonl', '.jsonl.gz'))
                   and not any(x.startswith('_') for x in p.relative_to(folder).parts))
    if not found:
        raise ValueError(f'No JSONL shards under {folder}')
    return found


def read_rows(path):
    opener = gzip.open if Path(path).name.endswith('.gz') else open
    with opener(path, 'rt', encoding='utf-8') as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def has_body(row):
    """Records without text are excluded from the index and from document annotation."""
    return isinstance(row.get('text'), str) and bool(row['text'].strip())


def read_jsonl(path):
    return list(read_rows(Path(path)))


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
    tmp.replace(path)


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)
