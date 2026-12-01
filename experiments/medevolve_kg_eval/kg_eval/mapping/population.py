"""The population of alignment links of Δ = G_T − G_0 and its stratified random sample."""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field

from kg_eval.core.endpoints import EvalConfig
from medevolve.domain.hashing import stable_hash
from medevolve.evaluation.kg_rule_metrics import Layer, compute_delta, norm

STRATA = ("NAME_OF_MESH", "NAME_OF_LOCAL", "HIERARCHY", "RELATED")
LOCAL_PREFIX, MESH_PREFIX = "MEDE:LC:", "mesh:"


class SampleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    size: int = Field(ge=1)
    min_per_stratum: int = Field(default=30, ge=0)


class MappingEvalConfig(EvalConfig):
    prompt_version: str = "link-quality-v1"
    sample: SampleConfig
    max_links_per_call: int = Field(default=5, ge=1)
    retry_rounds: int = Field(default=2, ge=0)


def link_id_for(*parts: str) -> str:
    return "L-" + stable_hash(list(parts))[:16]


class Candidate(BaseModel):
    """A link of the population before rendering."""

    model_config = ConfigDict(frozen=True)

    link_id: str
    stratum: str
    link: str  # NAME_OF | NARROWER | BROADER | RELATED
    head_id: str  # term id (NAME_OF) or source concept id
    target_id: str
    evidence_ids: tuple[str, ...]
    term_type: str | None = None


def population(before: Layer, after: Layer) -> tuple[list[Candidate], dict[str, int]]:
    """Alignment links of Δ, by stratum, and the counts of what was left out."""
    delta = compute_delta(before, after)
    new_concepts = set(delta.new["local_concepts"])
    out: list[Candidate] = []
    skipped: Counter = Counter()
    for term_id in delta.new["lexical_terms"]:
        term = after.terms[term_id]
        for target in term.get("denotes") or []:
            if target.startswith(MESH_PREFIX):
                stratum = "NAME_OF_MESH"
            elif target in new_concepts and norm(after.concepts[target]["preferred_label"]) == norm(term["surface"]):
                skipped["alias_is_own_label"] += 1  # the label of the concept created for this mention
                continue
            elif target in after.concepts:
                stratum = "NAME_OF_LOCAL"
            else:
                skipped["target_unknown"] += 1
                continue
            out.append(Candidate(link_id=link_id_for("NAME_OF", term_id, target), stratum=stratum, link="NAME_OF",
                                 head_id=term_id, target_id=target, term_type=term.get("term_type"),
                                 evidence_ids=tuple(term.get("evidence_ids") or ())))
    for key in delta.new["concept_relations"]:
        source, relation, target = key
        rel = after.relations[key]
        out.append(Candidate(link_id=link_id_for(relation, source, target),
                             stratum="RELATED" if relation == "RELATED" else "HIERARCHY", link=relation,
                             head_id=source, target_id=target, evidence_ids=tuple(rel.get("evidence_ids") or ())))
    return sorted(out, key=lambda c: c.link_id), dict(skipped)


def allocate(sizes: dict[str, int], total: int, minimum: int) -> dict[str, int]:
    """Stratum sample sizes: at least `minimum` (or the whole stratum), the rest proportional to size (largest
    remainder)."""
    alloc = {s: min(n, minimum) for s, n in sizes.items()}
    rest = total - sum(alloc.values())
    room = {s: sizes[s] - alloc[s] for s in sizes}
    pool = sum(room.values())
    if rest <= 0 or pool <= 0:
        return alloc
    rest = min(rest, pool)
    quotas = {s: rest * room[s] / pool for s in sizes}
    for s in sizes:
        alloc[s] += int(quotas[s])
    left = rest - sum(int(q) for q in quotas.values())
    for s in sorted(sizes, key=lambda s: (-(quotas[s] - int(quotas[s])), s))[:left]:
        alloc[s] += 1
    return alloc


def stratified_sample(candidates: list[Candidate], total: int, minimum: int, seed: str,
                      usable: Callable[[Candidate], bool]) -> tuple[list[Candidate], dict[str, int], dict[str, int]]:
    """(sample, population size per stratum, sample size per stratum). Only `usable` candidates (evidence that
    resolves to a document) are in the population."""
    by: dict[str, list[Candidate]] = defaultdict(list)
    for c in candidates:
        if usable(c):
            by[c.stratum].append(c)
    sizes = {s: len(by[s]) for s in STRATA if by[s]}
    alloc = allocate(sizes, total, minimum)
    sample = []
    for s in sizes:
        rng = random.Random(stable_hash([seed, "links", s]))
        sample += rng.sample(sorted(by[s], key=lambda c: c.link_id), alloc[s])
    return sample, sizes, alloc
