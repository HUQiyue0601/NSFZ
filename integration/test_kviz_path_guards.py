"""Regression tests for the MCP path-containment guards.

Covers both model-controlled path inputs in `kviz/mcp.py`:
  * `render_spec`'s `out`      -> `_safe_out_dir`
  * `image`/`svg` `objects[].src` -> `_safe_asset_src` / `_check_asset_sources`

Run:  python integration/test_kviz_path_guards.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

KVIZ_SRC = Path(__file__).resolve().parent.parent / "manim-modification-repository" / "src"
sys.path.insert(0, str(KVIZ_SRC))

# `_safe_out_dir` / `default_root` read KVIZ_HOME at call time, so the temp root
# must be set before importing — but import itself is safe, only calls matter.
from kviz.mcp import (  # noqa: E402
    ToolError,
    _check_asset_sources,
    _safe_out_dir,
)

PASSED = 0
FAILED: list[str] = []


def check(name: str, fn) -> None:
    global PASSED
    try:
        fn()
        PASSED += 1
        print(f"  PASS  {name}")
    except AssertionError as exc:
        FAILED.append(f"{name}: {exc}")
        print(f"  FAIL  {name}: {exc}")
    except Exception as exc:  # noqa: BLE001
        FAILED.append(f"{name}: unexpected {type(exc).__name__}: {exc}")
        print(f"  ERROR {name}: {type(exc).__name__}: {exc}")


def expect_reject(raw, label: str):
    def run() -> None:
        try:
            result = _safe_out_dir(raw)
        except ToolError:
            return
        raise AssertionError(f"{label!r} should be rejected, got {result}")

    return run


def expect_accept(raw, label: str, root: Path):
    def run() -> None:
        result = _safe_out_dir(raw)
        assert result.is_relative_to(root), f"{label!r} resolved outside root: {result}"

    return run


def expect_src_reject(spec, label: str, root: Path):
    def run() -> None:
        try:
            _check_asset_sources(spec, root)
        except ToolError:
            return
        raise AssertionError(f"{label!r} should be rejected")

    return run


def expect_src_accept(spec, label: str):
    def run() -> None:
        _check_asset_sources(spec, root)  # must not raise

    return run


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp).resolve() / "kviz-home"
    (root / "sessions" / "s1" / "clips" / "c1").mkdir(parents=True)
    (root / "assets").mkdir()
    (root / "assets" / "ok.png").write_bytes(b"x")
    outside = Path(tmp).resolve() / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"x")
    os.environ["KVIZ_HOME"] = str(root)

    print(f"KVIZ_HOME = {root}\n")

    print("[out] must be rejected (escapes KVIZ_HOME):")
    check("../escape", expect_reject("../escape", "../escape"))
    check("kviz-out/../../../secret", expect_reject("kviz-out/../../../secret", "kviz-out/../../../secret"))
    check("absolute /etc/passwd", expect_reject("/etc/passwd", "/etc/passwd"))
    check("windows C:/Users/Eutopia", expect_reject("C:/Users/Eutopia", "C:/Users/Eutopia"))
    check("windows backslash ..\\..\\x", expect_reject("..\\..\\x", "..\\..\\x"))
    check("UNC \\\\server\\share", expect_reject("\\\\server\\share", "\\\\server\\share"))
    check("extended \\\\?\\C:\\x", expect_reject("\\\\?\\C:\\x", "\\\\?\\C:\\x"))
    check("drive root C:\\", expect_reject("C:\\", "C:\\"))
    check("sibling prefix kviz-home-evil", expect_reject(str(root.parent / "kviz-home-evil"), "kviz-home-evil"))
    check("absolute inside-out path", expect_reject(str(outside), "absolute outside dir"))
    check("empty string", expect_reject("", "empty"))
    check("whitespace only", expect_reject("   ", "whitespace"))
    check("non-string (int)", expect_reject(123, "int"))
    check("non-string (list)", expect_reject(["a"], "list"))

    print("\n[out] must be accepted (stays inside KVIZ_HOME):")
    check("relative kviz-out/clip", expect_accept("kviz-out/clip", "kviz-out/clip", root))
    check("relative with dot", expect_accept("./clip", "./clip", root))
    check("session clip dir", expect_accept("sessions/s1/clips/c1", "session clip dir", root))
    check("absolute inside root", expect_accept(str(root / "out"), "absolute inside", root))
    check("None -> default", expect_accept(None, "None", root))

    print("\n[src] must be rejected (escapes KVIZ_HOME):")
    check(
        "top-level absolute src",
        expect_src_reject({"objects": [{"type": "image", "src": str(outside / "secret.png")}]}, "abs src", root),
    )
    check(
        "relative ../ src",
        expect_src_reject({"objects": [{"type": "svg", "src": "../outside/secret.png"}]}, "../ src", root),
    )
    check(
        "src nested under steps",
        expect_src_reject(
            {"steps": [{"add": {"type": "image", "src": str(outside / "secret.png")}}]},
            "nested src",
            root,
        ),
    )
    check(
        "src deep in arbitrary nesting",
        expect_src_reject({"a": {"b": [{"c": {"src": "C:/Windows/win.ini"}}]}}, "deep src", root),
    )
    check(
        "backslash traversal",
        expect_src_reject({"objects": [{"src": "..\\..\\outside\\secret.png"}]}, "backslash src", root),
    )

    print("\n[src] must be accepted (stays inside KVIZ_HOME):")
    check("relative inside root", expect_src_accept({"objects": [{"src": "assets/ok.png"}]}, "rel inside"))
    check("absolute inside root", expect_src_accept({"objects": [{"src": str(root / "assets" / "ok.png")}]}, "abs inside"))
    check("no src at all", expect_src_accept({"objects": [{"type": "text", "text": "hi"}]}, "no src"))
    check("empty src left to spec.py", expect_src_accept({"objects": [{"src": ""}]}, "empty src"))

print(f"\n{PASSED} passed, {len(FAILED)} failed")
if FAILED:
    for line in FAILED:
        print(f"  - {line}")
    sys.exit(1)
print("all path-containment guards hold")
