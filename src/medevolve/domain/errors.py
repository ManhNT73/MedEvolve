"""Domain-level exceptions."""


class ContractViolation(ValueError):
    """Upstream data breaks an inter-module contract (§11). Nothing reaches the KG."""


class StaleSnapshotError(RuntimeError):
    """The KG snapshot given to a module is older than the data it must decide on."""


class OfficialMeshMutationError(ValueError):
    """A change would modify official NLM MeSH content (forbidden, §9.2 rule 1)."""
