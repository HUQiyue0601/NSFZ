"""Build the bundled demos: a pythagoras chain and an equation chain.

Usage::

    uv run python examples/build_demo.py            # renders into ./.kviz
    uv run python examples/build_demo.py --quality low --formats webm

Each clip continues from the previous one; the script verifies every seam.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from kviz import Session

HERE = Path(__file__).resolve().parent


def build_session(name: str, specs: list[Path], quality: str, formats: list[str],
                  root: str | None) -> dict:
    session = Session.create(
        name,
        root=root,
        canvas={"width": 1080, "height": 720, "fps": 30},
        theme="paper",
        overwrite=True,
    )
    for spec_path in specs:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        result = session.add_clip(spec, quality=quality, formats=formats)
        print(
            f"  {result['clip']}  {result['duration']:5.2f}s  "
            f"chain={result['chain'].get('status')}  {spec_path.name}"
        )
    report = session.verify_chain()
    return {"session": name, "ok": report["ok"], "summary": session.summary()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quality", choices=["low", "medium", "high"], default="medium")
    parser.add_argument("--formats", default="webm,png")
    parser.add_argument("--home", default=None)
    args = parser.parse_args(argv)
    formats = [f.strip() for f in args.formats.split(",") if f.strip()]

    demos = [
        ("pythagoras", sorted((HERE / "specs" / "pythagoras").glob("*.json"))),
        ("equation", sorted((HERE / "specs" / "equation").glob("*.json"))),
    ]
    results = []
    for name, specs in demos:
        print(f"building session {name} ...")
        results.append(build_session(name, specs, args.quality, formats, args.home))

    print()
    for item in results:
        state = "OK" if item["ok"] else "BROKEN"
        print(
            f"{item['session']}: {state}  "
            f"{item['summary']['clip_count']} clips, "
            f"{item['summary']['total_duration']:.2f}s, "
            f"dir={item['summary']['dir']}"
        )
    return 0 if all(r["ok"] for r in results) else 4


if __name__ == "__main__":
    sys.exit(main())
