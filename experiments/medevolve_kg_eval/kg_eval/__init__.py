"""Evaluation of a MedEvolve KG update with LLM judges (README.md):

- `claims`   claim precision: MedKGent's triple assessment of the Module 2 claims.
- `mapping`  mapping precision: the alignment links an update added (alias → MeSH / local concept,
             BROADER / NARROWER / RELATED), MedKGent's scale on a stratified sample.
- `coverage` coverage: MINE (KGGen) reference facts checked against the KG before and after the update.

`core` holds what the three share: judge endpoints, cached model calls, the judgement store, agreement
statistics and the command-line plumbing.
"""

from pathlib import Path

EXPERIMENT_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = EXPERIMENT_DIR.parents[1]
PROMPT_DIR = EXPERIMENT_DIR / "prompts"
CONFIG_DIR = EXPERIMENT_DIR / "configs"
