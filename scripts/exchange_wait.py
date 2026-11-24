"""Block until a file-exchange request needs an answer (for a sub-agent acting as the model).

Usage: python scripts/exchange_wait.py DIR [DIR ...] [--timeout 540]
For the oldest `pending/<key>.json` without `answers/<key>.txt` it writes a readable view
(`view/<key>.txt`: each message, JSON contents pretty-printed) and prints
  REQUEST <view path>
  ANSWER_TO <answer path>
then exits. Prints DONE if `<first DIR>/DONE` exists; TIMEOUT after --timeout seconds without work.
"""
import argparse
import json
import sys
import time
from pathlib import Path


def render(pending: Path) -> Path:
    request = json.loads(pending.read_text(encoding="utf-8"))
    parts = [f"key: {request['key']}  model: {request.get('model')}  max_tokens: {request.get('max_tokens')}"]
    for i, message in enumerate(request.get("messages") or [], 1):
        content = message.get("content")
        try:
            content = json.dumps(json.loads(content), ensure_ascii=False, indent=1)
        except (TypeError, ValueError):
            pass
        parts.append(f"\n===== message {i}: {message.get('role')} =====\n{content}")
    view = pending.parent.parent / "view" / f"{pending.stem}.txt"
    view.parent.mkdir(parents=True, exist_ok=True)
    view.write_text("\n".join(parts) + "\n", encoding="utf-8")
    return view


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("dirs", nargs="+", type=Path)
    parser.add_argument("--timeout", type=float, default=540)
    args = parser.parse_args()
    end = time.monotonic() + args.timeout
    while time.monotonic() < end:
        waiting = [p for d in args.dirs for p in (d / "pending").glob("*.json") if not (d / "answers" / f"{p.stem}.txt").exists()]
        if waiting:
            pending = min(waiting, key=lambda p: p.stat().st_mtime)
            print("REQUEST", render(pending).resolve())
            print("ANSWER_TO", (pending.parent.parent / "answers" / f"{pending.stem}.txt").resolve())
            return 0
        if (args.dirs[0] / "DONE").exists():
            print("DONE")
            return 0
        time.sleep(1)
    print("TIMEOUT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
