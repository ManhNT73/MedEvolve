#!/bin/sh
# Full pipeline, in order. Steps already completed can be commented out.
set -eu
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
$PY -m medevolve.index           # BM25 index over VI + EN (skipped if built: remove the line)
$PY -m medevolve.kg              # frozen reference KG: concept groups and aliases
$PY -m medevolve.annotate        # document concept annotations
$PY -m medevolve.bm25            # BM25 VI and BM25 EN
$PY -m medevolve.dense           # BGE-M3 (dense search API)
$PY -m medevolve.link_queries    # query entity linking (LLM API)
$PY -m medevolve.rerank          # RRF hybrid + KG reranking
$PY -m medevolve.judge           # relevance judging (LLM API)
$PY -m medevolve.evaluate        # metrics and significance
