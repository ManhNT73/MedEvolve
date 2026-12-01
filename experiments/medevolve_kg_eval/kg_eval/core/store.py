"""Files of a run directory: the judgement store (judgments.json), JSON outputs and CSV sheets for human raters."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable, Iterator, Protocol, TypeVar

from pydantic import BaseModel

from medevolve.llm import replace_file


class EvalVersionMismatch(ValueError):
    """A file of the run directory was written with another eval_version: use a new output directory."""


def write_json(path: str | Path, data: Any) -> None:
    """Atomic write (retried while a reader holds the file open on Windows)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str) + "\n", encoding="utf-8")
    replace_file(tmp, path)


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def check_eval_version(path: str | Path, eval_version: str) -> None:
    """Refuse to extend a file written with another eval_version (a missing file is fine)."""
    path = Path(path)
    if path.exists():
        found = read_json(path).get("eval_version")
        if found != eval_version:
            raise EvalVersionMismatch(f"{path} was written with eval_version {found!r}, the config has "
                                      f"{eval_version!r}: use a new --out directory")


# --------------------------------------------------------------------------- judgements


class Keyed(Protocol):
    rater: str
    status: str

    @property
    def key(self) -> str: ...


J = TypeVar("J", bound=BaseModel)
Raters = dict[str, dict[str, Any]]  # rater -> item key -> judgement


def merge_judgements(raters: Raters, new: Iterable[Keyed]) -> None:
    """Latest answer wins, except that an ERROR never replaces an OK score."""
    for j in new:
        rows = raters.setdefault(j.rater, {})
        old = rows.get(j.key)
        if j.status == "ERROR" and old is not None and old.status == "OK":
            continue
        rows[j.key] = j


class JudgementStore:
    """judgments.json of a run: {"eval_version", "raters": {rater: {item key: judgement}}}. Saved after every
    merge, so an interrupted run keeps what it got."""

    def __init__(self, path: str | Path, model: type[J], eval_version: str):
        self.path, self.model, self.eval_version = Path(path), model, eval_version
        check_eval_version(self.path, eval_version)
        self.raters: Raters = {}
        if self.path.exists():
            self.raters = {rater: {k: model.model_validate(j) for k, j in rows.items()}
                           for rater, rows in read_json(self.path)["raters"].items()}

    def rows(self, rater: str) -> dict[str, Any]:
        return self.raters.get(rater, {})

    def scored(self, rater: str, key: str) -> bool:
        j = self.rows(rater).get(key)
        return j is not None and j.status == "OK"

    def merge(self, new: Iterable[Keyed]) -> None:
        merge_judgements(self.raters, new)
        self.save()

    def replace_rater(self, rater: str, new: Iterable[Keyed]) -> None:
        """A human sheet is the whole pass of its rater: importing it again replaces the earlier import."""
        self.raters[rater] = {}
        self.merge(new)

    def save(self) -> None:
        write_json(self.path, {"eval_version": self.eval_version,
                               "raters": {r: {k: j.model_dump() for k, j in sorted(rows.items())}
                                          for r, rows in sorted(self.raters.items())}})


# --------------------------------------------------------------------------- CSV sheets (UTF-8 with BOM, for Excel)


def write_sheet(path: str | Path, columns: list[str], rows: Iterable[dict[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def read_sheet(path: str | Path) -> Iterator[tuple[int, dict[str, str]]]:
    """(line number in the file, row) for every data row."""
    with Path(path).open(encoding="utf-8-sig", newline="") as fh:
        for line_no, row in enumerate(csv.DictReader(fh), start=2):
            yield line_no, {k: (v or "").strip() for k, v in row.items()}
