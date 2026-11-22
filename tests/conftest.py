import tempfile
from pathlib import Path

import pytest

from tests.support.environment import FixtureEnvironment
from medevolve.ingestion.models import Experiment
from medevolve.ingestion.runtime import Pipeline
from medevolve.ingestion.storage import ArtifactStore, State


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Isolate Windows temp ACLs between interactive and agent sessions."""
    parent = Path(config.rootpath) / "data" / "pytest-runs"
    parent.mkdir(parents=True, exist_ok=True)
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
