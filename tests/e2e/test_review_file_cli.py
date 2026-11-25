"""`run_cycles.py --review-file`: the reviewer loop through the CLI, and byte-identical results across
processes with different hash seeds (set iteration order differs between processes, not within one)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STREAM = ROOT / "tests" / "fixtures" / "cycles" / "stream_demo.json"
DEMO_KG = ROOT / "tests" / "fixtures" / "enrichment" / "kg_snapshot.json"
ALIGNMENT_KG = ROOT / "tests" / "fixtures" / "alignment" / "kg_snapshot.json"
ALIGNMENT_MESH = ROOT / "tests" / "fixtures" / "alignment" / "mesh_snapshot.json"
OUTPUTS = ("reports.json", "metrics.json", "kg_after.json", "relations.json")
MODES = {
    # Module 3 results replayed from the stream file (the KG fixture of the demo stream).
    "stream": ["--kg", str(DEMO_KG), "--align", "stream"],
    # Module 3 (rule adjudicator) on G_{t-1}, with the MeSH release of the alignment fixtures.
    "live": ["--kg", str(ALIGNMENT_KG), "--mesh", str(ALIGNMENT_MESH)],
}


def cli(review_file: Path, *extra: str, seed: str = "1", mode: str = "stream") -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_cycles.py"), "--stream", str(STREAM), *MODES[mode],
         "--review-file", str(review_file), *extra],
        capture_output=True, text=True, encoding="utf-8", env=env, cwd=ROOT, timeout=300)


def approve_undecided(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    undecided = [e for e in data["tasks"] if e["decision"] is None]
    for entry in undecided:
        entry.update(decision="APPROVE", reviewer="annotator_1", reason="supported by the quoted evidence")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(undecided)


def review_loop(workdir: Path, seed: str, mode: str) -> list[int]:
    review_file, codes = workdir / "full.json", []
    for _ in range(5):
        done = cli(review_file, "--out", str(workdir / "out"), seed=seed, mode=mode)
        codes.append(done.returncode)
        assert done.returncode in (0, 3), done.stdout + done.stderr
        if done.returncode == 0:
            return codes
        assert "awaiting review" in done.stdout and approve_undecided(review_file) > 0
    raise AssertionError(codes)


@pytest.mark.parametrize("mode, approved, records", [("stream", 12, False), ("live", 8, True)])
def test_review_loop_is_reproducible_across_processes(tmp_path, mode, approved, records):
    a, b = tmp_path / "a", tmp_path / "b"
    assert review_loop(a, seed="1", mode=mode) == [3, 3, 0]
    assert review_loop(b, seed="2", mode=mode) == [3, 3, 0]
    assert (a / "full.json").read_bytes() == (b / "full.json").read_bytes()
    assert (a / "full.alignments.jsonl").exists() is records
    if records:
        assert (a / "full.alignments.jsonl").read_bytes() == (b / "full.alignments.jsonl").read_bytes()
    for name in OUTPUTS:
        assert (a / "out" / name).read_bytes() == (b / "out" / name).read_bytes(), name
    metrics = json.loads((a / "out" / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["review_tasks"]["approved"] == approved
    # A third replay in yet another process verifies every recorded cycle.
    again = cli(a / "full.json", seed="3", mode=mode)
    assert again.returncode == 0 and again.stdout.count("replay VERIFIED") == 3
    if records:
        assert "0 decided now" in again.stdout and "decided now" in again.stdout


def test_a_file_of_another_configuration_is_refused(tmp_path):
    review_file = tmp_path / "full.json"
    assert cli(review_file).returncode == 3
    refused = cli(review_file, "--variant", "wo_alignment")
    assert refused.returncode == 2 and "EXPERIMENT_MISMATCH" in refused.stdout
    live = cli(review_file, mode="live")  # same configuration but Module 3 live: another experiment
    assert live.returncode == 2 and "EXPERIMENT_MISMATCH" in live.stdout
    no_out = cli(tmp_path / "x.json", "--out", str(tmp_path / "out"))
    assert no_out.returncode == 3 and not (tmp_path / "out").exists()  # no metrics before the reviews are done


def test_live_alignment_needs_the_mesh_release(tmp_path):
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_cycles.py"), "--stream", str(STREAM), "--kg", str(DEMO_KG),
         "--review-file", str(tmp_path / "f.json")],
        capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"}, cwd=ROOT)
    assert done.returncode == 2 and "needs the MeSH release" in done.stdout
