"""Domain-level exceptions."""


class ContractViolation(ValueError):
    """Upstream data breaks an inter-module contract (§11). Nothing reaches the KG."""


class StaleSnapshotError(RuntimeError):
    """The KG snapshot given to a module is older than the data it must decide on."""


class OfficialMeshMutationError(ValueError):
    """A change would modify official NLM MeSH content (forbidden, §9.2 rule 1)."""


class ConcurrentStatusChange(RuntimeError):
    """A proposal's status changed between read and write (compare-and-set failed)."""


class DependencyBlocked(RuntimeError):
    """A KG-changing proposal references a concept introduced by a proposal that is not applied yet
    (paper §2: dependency order; deferral blocks only dependent proposals). Validate it later."""


class ReviewConflict(RuntimeError):
    """A review task was already decided differently, superseded, or is not the actor's to decide."""
