import shutil
import tempfile
import time
from pathlib import Path

import pytest

from tests.support.environment import FixtureEnvironment
from medevolve.ingestion.models import Experiment
from medevolve.ingestion.runtime import Pipeline
from medevolve.ingestion.storage import ArtifactStore, State


_KEEP_RUNS = 3
_MIN_AGE_SECONDS = 3600  # never touch a run directory a concurrent session may still use


def _prune_old_runs(parent: Path) -> None:
    """Keep the newest `_KEEP_RUNS` session directories; older ones (> 1 h) are removed."""
    runs = sorted((p for p in parent.glob("run-*") if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    now = time.time()
    for old in runs[_KEEP_RUNS:]:
        if now - old.stat().st_mtime > _MIN_AGE_SECONDS:
            shutil.rmtree(old, ignore_errors=True)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Isolate Windows temp ACLs between interactive and agent sessions."""
    parent = Path(config.rootpath) / "data" / "pytest-runs"
    parent.mkdir(parents=True, exist_ok=True)
    _prune_old_runs(parent)
    session_root = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    if config.option.basetemp is None:
        config.option.basetemp = str(session_root / "tmp")


@pytest.fixture
def lab(tmp_path):
    with FixtureEnvironment() as environment:
        config = Experiment(state_db=str(tmp_path / "state.sqlite"), artifact_root=str(tmp_path / "artifacts"), gold_dir=str(tmp_path / "gold"))
        state = State(config.state_db)
        pipeline = Pipeline(state, ArtifactStore(config.artifact_root), config, fetcher_factory=environment.fetcher_factory)
        source, adapter = environment.setup(pipeline)
        try:
            yield environment, pipeline, source, adapter
        finally:
            state.close()
