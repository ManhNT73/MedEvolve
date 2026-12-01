"""Medical entity recognition and linking of the test queries against the frozen reference KG.

A mention is only linked to an existing KG node; NEW or AMBIGUOUS mentions stay unlinked and
nothing is written back to the KG. Uses no documents, rankings or relevance labels.

python -m medevolve.link_queries      writes work/mentions.jsonl (calls the LLM API; responses are cached)
"""
import json
import multiprocessing
import re
import sqlite3
import time
import unicodedata
from difflib import get_close_matches

from .common import config, digest, queries, write_json, write_jsonl
from .kg import lexicon, load_graph, normalize, read_csv
from .llm import api_key, chat, strip_fence

PROMPT_VERSION = 'local-evidence-v2'
TYPES = {'DISEASE', 'SYMPTOM', 'DRUG', 'CHECK', 'PROCEDURE', 'ANATOMY', 'ORGANISM', 'OTHER_MEDICAL'}
NER_TASK = 'Extract medical mentions in Vietnamese. JSON {"mentions":[{"text":literal substring,"start":character offset,"end":exclusive character offset,"preferred_label":Vietnamese canonical name,"name_en":English or null,"entity_type":one allowed type,"context_flags":list}]}. Include questioned and negated concepts; flags: negated,hypothetical,questioned.'
LINK_TASK = 'Link the medical mention using query context. Return {"entity_id":candidate ID or null,"decision":"MATCH" or "NEW" or "AMBIGUOUS","reason":short explanation}. Use AMBIGUOUS for insufficient context, NEW only for a distinct medical concept. Close match or broader meaning is NOT identity.'

CONTEXT = {}


def ask(cfg, folder, task, payload):
    settings = cfg['query_linking']
    generation = dict(settings['options'], max_tokens=settings['max_tokens'])
    cache = sqlite3.connect(str(folder / 'cache.sqlite'))
    cache.execute('CREATE TABLE IF NOT EXISTS responses(key TEXT PRIMARY KEY, response TEXT)')
    h = digest([PROMPT_VERSION, cfg['llm']['base_url'], settings['model'], generation, task, payload])
    try:
        row = cache.execute('SELECT response FROM responses WHERE key=?', [h]).fetchone()
        if row:
            return json.loads(row[0])
        messages = [{'role': 'system', 'content': task + '\nReturn JSON only. Never invent IDs, quotes or source facts.'},
                    {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]
        for attempt in range(3):
            try:
                content, finish = chat(cfg, settings['model'], messages, **generation)
                if finish == 'length':
                    raise ValueError('Output truncated; increase max_tokens')
                parsed = json.loads(strip_fence(content))
                cache.execute('INSERT OR REPLACE INTO responses VALUES (?,?)', [h, json.dumps(parsed, ensure_ascii=False)])
                cache.commit()
                return parsed
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
    finally:
        cache.close()


def find_span(text, literal, supplied, used):
    """Ground the offset in the literal query text; the model's offset is only a hint."""
    positions = [m.start() for m in re.finditer(re.escape(literal), text)]
    if not positions:
        raise ValueError('Mention absent from query')
    available = [p for p in positions if p not in used] or positions
    if isinstance(supplied, int):
        return min(available, key=lambda p: (abs(p - supplied), p))
    return available[0]


def chosen_id(choice, candidates):
    """Accept only a supplied candidate (a missing namespace prefix is recovered if unique)."""
    cid = choice.get('entity_id') if isinstance(choice, dict) else None
    cid = cid.strip() if isinstance(cid, str) else None
    if cid in (None, '', 'null', 'None', 'NIL') or choice.get('decision', 'MATCH') != 'MATCH':
        return None
    if cid in candidates:
        return cid
    matches = [c for c in candidates if c in ('VMK:' + cid, 'MESH:' + cid)]
    return matches[0] if len(matches) == 1 else None


def link_query(q):
    cfg, nodes, aliases, names = CONTEXT['linking']
    target = cfg['paths']['work'] / 'linking' / q['id'] / 'mentions.json'
    if target.exists():
        return q['id'], None
    try:
        text = unicodedata.normalize('NFC', q['vi'])
        folder = target.parent
        folder.mkdir(parents=True, exist_ok=True)
        response = ask(cfg, folder, NER_TASK, dict(query=text, types=sorted(TYPES)))
        mentions = []
        for m in response.get('mentions', []):
            try:
                literal, label = m['text'], m['preferred_label']
                if not literal.strip() or not label.strip() or m['entity_type'] not in TYPES:
                    raise ValueError('Invalid mention')
                flags = m.get('context_flags') or []
                begin = find_span(text, literal, m.get('start'), [x['start'] for x in mentions if x['text'] == literal])
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            keys = [normalize(literal), normalize(label), normalize(m.get('name_en') or '')]
            candidates = set()
            for key in keys:
                candidates.update(aliases.get(key, []))
                if key:
                    for near in get_close_matches(key, names, n=5, cutoff=.55):
                        candidates.update(aliases[near])
            candidates.intersection_update(nodes)
            candidates = sorted(candidates, key=lambda n: (not any(n in aliases.get(k, []) for k in keys), n))[:10]
            choice = ask(cfg, folder, LINK_TASK, dict(query=text, mention=m, candidates=[
                {k: nodes[c].get(k) for k in ('id', 'name_vi', 'name_en', 'mesh_scope_note', 'vmk_description')} for c in candidates]))
            mentions.append(dict(text=literal, start=begin, entity_type=m['entity_type'], context_flags=flags,
                                 linked_concept_id=chosen_id(choice, candidates)))
        write_json(target, dict(query_id=q['id'], mentions=mentions))
        return q['id'], None
    except Exception as error:
        return q['id'], f'{type(error).__name__}: {error}'


def prepare(cfg):
    nodes, _ = load_graph(cfg)
    aliases = lexicon(nodes, read_csv(cfg['paths']['work'] / 'kg/aliases.csv'))
    CONTEXT['linking'] = cfg, nodes, aliases, list(aliases)


def main():
    cfg = config()
    api_key(cfg)
    prepare(cfg)
    wanted, failed = queries(cfg), []
    with multiprocessing.get_context('fork').Pool(cfg['query_linking']['workers']) as pool:
        for i, (qid, error) in enumerate(pool.imap_unordered(link_query, wanted), 1):
            print(f'{i}/{len(wanted)} query {qid}: {error or "done"}', flush=True)
            if error:
                failed.append(qid)
    if failed:
        raise SystemExit(f'{len(failed)} queries failed; rerun to resume')
    rows = [json.loads((cfg['paths']['work'] / 'linking' / q['id'] / 'mentions.json').read_text()) for q in wanted]
    write_jsonl(cfg['paths']['work'] / 'mentions.jsonl', rows)
    print('mentions', sum(len(r['mentions']) for r in rows),
          'linked', sum(bool(m['linked_concept_id']) for r in rows for m in r['mentions']))


if __name__ == '__main__':
    main()
