"""Module 6 — KG Evolution Service: deterministic writer of the accepted local layer (§9). No LLM.

Entry points: `KGEvolutionService` (apply, rollback, temporal marks, reconciliation),
`MeshSyncService` (MeSH release import, §9.4) and `GraphQueries` (read side).
"""

from medevolve.evolution.config import EvolutionPolicyConfig, StaleRevisionPolicy, load_evolution_config
from medevolve.evolution.mesh_sync import MeshSyncService
from medevolve.evolution.patch_builder import PatchBuilder, PatchConflict, PatchInvalid, inverse_patch, read_keys_for
from medevolve.evolution.queries import GraphQueries
from medevolve.evolution.service import CompensationConflict, KGEvolutionService, ReconciliationReport

__all__ = [
    "CompensationConflict",
    "EvolutionPolicyConfig",
    "GraphQueries",
    "KGEvolutionService",
    "MeshSyncService",
    "PatchBuilder",
    "PatchConflict",
    "PatchInvalid",
    "ReconciliationReport",
    "StaleRevisionPolicy",
    "inverse_patch",
    "load_evolution_config",
    "read_keys_for",
]
