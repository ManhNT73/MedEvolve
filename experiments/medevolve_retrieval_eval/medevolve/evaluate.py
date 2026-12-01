"""Majority-vote labels, P@10 / nDCG@10 / MRR@10 / Hit@k for the 8 settings and paired significance tests.

nDCG@10 takes its ideal ranking from the judged pool of these 8 settings. p-values come from a
two-sided paired sign-flip randomisation test over queries, without multiple-comparison correction.

python -m medevolve.evaluate      writes work/results/report.md and summary.json (no API calls)
"""
import math
from collections import Counter

import numpy as np

from .common import config, read_jsonl, write_json
from .judge import labels, load_pairs
from .rerank import BASELINES

NAMES = dict(bm25_vi='BM25 VI', bm25_en='BM25 EN', bge='BGE-M3', hybrid='Hybrid (RRF)')


def vote(values):
    """Majority of the available labels. With a refusal, the remaining labels must agree."""
    positive, total = sum(values), len(values)
    if not total or 2 * positive == total:
        raise ValueError('No majority')
    return int(2 * positive > total)


def final_labels(cfg):
    pairs = load_pairs(cfg)
    stores = {m: labels(cfg, m, pairs) for m in cfg['judging']['models']}
    final, refused = {}, []
    for key in pairs:
        absent = [m for m, s in stores.items() if key not in s]
        if absent:
            raise SystemExit(f'Missing labels for {key}: {absent}; run python -m medevolve.judge')
        values = [s[key]['label'] for s in stores.values() if s[key]['label'] is not None]
        if len(values) < len(stores):
            refused.append(f'query {key[0]} / {key[1]}: {len(values)} of {len(stores)} models answered')
        try:
            final[key] = vote(values)
        except ValueError:
            raise SystemExit(f'No majority for {key} after refusals; resolve it manually')
    return final, refused


def metrics(relevance, relevant_in_pool, hit_k):
    dcg = sum(y / math.log2(i + 2) for i, y in enumerate(relevance))
    ideal = sum(1 / math.log2(i + 2) for i in range(min(10, relevant_in_pool)))
    first = next((1 / (i + 1) for i, y in enumerate(relevance) if y), 0.)
    return [sum(relevance) / 10, dcg / ideal if ideal else 0., first, float(any(relevance[:hit_k]))]


def p_value(delta, draws, seed):
    delta = np.asarray(delta, float)
    flips = np.random.default_rng(seed).choice([-1., 1.], (draws, len(delta)))
    return float((1 + (np.abs((flips * delta).mean(axis=1)) >= abs(delta.mean()) - 1e-12).sum()) / (draws + 1))


def main():
    cfg = config()
    settings = cfg['evaluation']
    relevance, refused = final_labels(cfg)
    rankings = {(r['query_id'], r['run'], r['method']): r['documents'] for r in read_jsonl(cfg['paths']['work'] / 'rankings.jsonl')}
    queries = sorted({k[0] for k in rankings}, key=int)
    pool = Counter(q for (q, _), y in relevance.items() if y)
    columns = ('P@10', 'nDCG@10', 'MRR@10', f"Hit@{settings['hit_k']}")
    values = {(run, m): np.array([metrics([relevance[q, d] for d in rankings[q, run, m]], pool[q], settings['hit_k']) for q in queries])
              for run in BASELINES for m in ('baseline', 'kg')}
    lines = ['# Retrieval results', '',
             f"{len(queries)} test queries, top 10, {len(relevance)} judged pairs, majority vote of {', '.join(cfg['judging']['models'])}. "
             f"Values in %. KG lambda = {cfg['kg_rerank']['lambda']}.", '',
             '| Baseline | Setting | ' + ' | '.join(columns) + ' |', '| --- | --- |' + ' ---: |' * 4]
    summary, deltas = {}, ['', '## KG minus baseline (points, p-value)', '', '| Baseline | ' + ' | '.join(columns) + ' |', '| --- |' + ' ---: |' * 4]
    for run in BASELINES:
        base, kg = values[run, 'baseline'], values[run, 'kg']
        ps = [p_value(kg[:, j] - base[:, j], settings['permutations'], settings['seed']) for j in range(4)]
        lines.append(f'| {NAMES[run]} | Baseline | ' + ' | '.join(f'{100 * x:.2f}' for x in base.mean(0)) + ' |')
        lines.append(f'| {NAMES[run]} | + KG | ' + ' | '.join(f"{100 * x:.2f}{'*' if p < .05 else ''}" for x, p in zip(kg.mean(0), ps)) + ' |')
        deltas.append(f'| {NAMES[run]} | ' + ' | '.join(f'{100 * (kg[:, j].mean() - base[:, j].mean()):+.2f} ({ps[j]:.4f})' for j in range(4)) + ' |')
        summary[run] = {c: dict(baseline=float(base[:, j].mean()), kg=float(kg[:, j].mean()), p=ps[j]) for j, c in enumerate(columns)}
    for method, label in (('baseline', 'Baseline'), ('kg', '+ KG')):
        mean = np.mean([values[r, method].mean(0) for r in BASELINES], axis=0)
        lines.append(f'| Mean of 4 | {label} | ' + ' | '.join(f'{100 * x:.2f}' for x in mean) + ' |')
    lines += deltas + ['', '\\* p < 0.05 against the same baseline (uncorrected).']
    if refused:
        lines += ['', 'Content-filter refusals: ' + '; '.join(refused) + '.']
    folder = cfg['paths']['work'] / 'results'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    write_json(folder / 'summary.json', dict(settings=summary, judged_pairs=len(relevance), refusals=refused))
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
