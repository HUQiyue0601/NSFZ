"""Command line interface for kviz."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import __version__, encode
from .capabilities import capabilities, format_capabilities
from .docs import dsl_reference
from .render import RenderOptions, RenderError, render_plan
from .session import (
    Session,
    SessionError,
    default_root,
)
from .spec import SpecError, load_spec_file, normalize_spec
from .state import ChainError

EXIT_SPEC = 2
EXIT_RENDER = 3
EXIT_CHAIN = 4


class CliError(RuntimeError):
    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def _parse_formats(value: str | None, default: list[str]) -> list[str]:
    if not value:
        return list(default)
    formats = [piece.strip().lower() for piece in value.split(",") if piece.strip()]
    unknown = [f for f in formats if f not in encode.FORMATS]
    if unknown:
        raise CliError(f"unknown format(s) {unknown}; supported: {sorted(encode.FORMATS)}")
    return formats


def _emit(payload: dict, *, as_json: bool, human: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("\n".join(human))


def _session_summary_lines(info: dict) -> list[str]:
    canvas = info["canvas"]
    lines = [
        f"session {info['name']}  ·  {canvas['width']}x{canvas['height']} @ {canvas['fps']}fps"
        f"  ·  theme {info['theme']}  ·  {info['clip_count']} clips  ·  "
        f"{info['total_duration']:.2f}s  ·  chain {'OK' if info['chain_ok'] else 'BROKEN'}",
        f"dir: {info['dir']}",
    ]
    for clip in info["clips"]:
        chain = clip.get("chain", {}).get("status", "?")
        lines.append(
            f"  {clip['id']}  {clip['duration']:5.2f}s  {', '.join(clip['formats']):12s}"
            f"  chain={chain}  {clip.get('title', '')}"
        )
        lines.append(f"        poster: {clip['poster']}")
    return lines


def _clip_lines(result: dict) -> list[str]:
    lines = [
        f"clip {result['clip']}  ·  {result['duration']:.2f}s  ·  "
        f"{result['pixel']['width']}x{result['pixel']['height']} @ {result['fps']}fps  ·  "
        f"transparent={result['transparent']}  ·  chain={result['chain'].get('status')}",
    ]
    if result.get("reused"):
        lines.append("(identical plan already rendered - reused)")
    for fmt, info in (result.get("formats") or {}).items():
        size = info.get("bytes", 0)
        lines.append(f"  {fmt:5s} {info.get('path')}  ({_human_bytes(size)})")
    lines.append(f"  poster {result.get('poster')}")
    lines.append(f"  last   {result.get('last_frame')}")
    if result.get("embed", {}).get("webm"):
        lines.append("  embed  " + result["embed"]["webm"])
    return lines


def _human_bytes(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


def cmd_doctor(args) -> int:
    info = capabilities()
    print(format_capabilities(info))

    print("\nmanim import check: ", end="")
    try:
        import manim  # noqa: F401

        print(f"ok ({manim.__version__})")
    except Exception as exc:  # pragma: no cover
        print(f"FAILED: {exc}")
        return EXIT_RENDER
    print("cairo/pango (Text) : ok" if manim else "")
    print("\nrender formats available: " +
          ", ".join(k for k, v in info["formats"].items() if v["available"]))
    if not info["latex"]["available"]:
        print("\nnote: LaTeX missing -> MathTex unavailable; run `kviz setup-tex`")
    return 0


def cmd_capabilities(args) -> int:
    info = capabilities()
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(format_capabilities(info))
    return 0


def cmd_docs(args) -> int:
    print(dsl_reference())
    return 0


def cmd_init(args) -> int:
    theme = args.theme
    if theme and theme.strip().startswith("{"):
        theme = json.loads(theme)
    canvas = {"width": args.width, "height": args.height, "fps": args.fps}
    session = Session.create(
        args.name,
        root=args.home,
        canvas=canvas,
        theme=theme,
        overwrite=args.overwrite,
    )
    info = session.summary()
    _emit(
        {"ok": True, **info},
        as_json=args.json,
        human=[
            f"created session {info['name']} at {info['dir']}",
            f"canvas {info['canvas']['width']}x{info['canvas']['height']} @ "
            f"{info['canvas']['fps']}fps, theme {info['theme']}",
        ],
    )
    return 0


def cmd_add(args) -> int:
    session = Session.open(args.session, root=args.home)
    base_dir = None
    if args.spec == "-":
        raw = sys.stdin.read().lstrip("\ufeff")
        try:
            spec = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CliError(f"stdin is not valid JSON: {exc}")
    else:
        spec = load_spec_file(args.spec)
        base_dir = Path(args.spec).resolve().parent
    formats = _parse_formats(
        args.formats, session.data.get("defaults", {}).get("formats") or ["webm", "png"]
    )
    result = session.add_clip(
        spec,
        quality=args.quality,
        formats=formats,
        strict=not args.no_strict,
        tolerance=args.tolerance,
        force=args.force,
        base_dir=base_dir,
    )
    _emit(result, as_json=args.json, human=_clip_lines(result))
    return 0


def cmd_render(args) -> int:
    spec = load_spec_file(args.spec)
    theme = None
    canvas = None
    if args.width or args.height or args.fps:
        base = dict(spec.get("canvas") or {})
        base["width"] = args.width or base.get("width", 1080)
        base["height"] = args.height or base.get("height", 720)
        base["fps"] = args.fps or base.get("fps", 30)
        canvas = base
    plan = normalize_spec(
        spec, canvas=canvas, theme=theme, base_dir=Path(args.spec).resolve().parent
    )
    out_dir = Path(args.out or "kviz-out")
    formats = _parse_formats(args.formats, ["webm"])
    manifest = render_plan(
        plan,
        out_dir,
        RenderOptions(quality=args.quality, formats=tuple(formats), keep_frames="png" in formats),
    )
    _emit(
        manifest,
        as_json=args.json,
        human=[
            f"rendered {out_dir}  ·  {manifest['duration']:.2f}s  ·  "
            f"{manifest['pixel']['width']}x{manifest['pixel']['height']} @ {manifest['fps']}fps",
            *[
                f"  {fmt:5s} {info['path']}"
                for fmt, info in manifest["formats"].items()
            ],
        ],
    )
    return 0


def cmd_list(args) -> int:
    sessions = Session.list(root=args.home)
    if args.json:
        print(json.dumps(sessions, ensure_ascii=False, indent=2))
        return 0
    if not sessions:
        print(f"no sessions under {default_root() / 'sessions'}")
        return 0
    for item in sessions:
        print(
            f"{item['name']:24s} {item['clips']:3d} clips  "
            f"{item['total_duration']:6.2f}s  {item['canvas']['width']}x{item['canvas']['height']}"
            f"  {item['theme']}  {item['dir']}"
        )
    return 0


def cmd_info(args) -> int:
    session = Session.open(args.session, root=args.home)
    info = session.summary()
    _emit(info, as_json=args.json, human=_session_summary_lines(info))
    return 0


def cmd_clip(args) -> int:
    session = Session.open(args.session, root=args.home)
    manifest = session.manifest(args.clip)
    _emit(manifest, as_json=True, human=[])
    return 0


def cmd_export(args) -> int:
    session = Session.open(args.session, root=args.home)
    formats = _parse_formats(args.formats, ["apng"])
    result = session.export_clip(args.clip, formats)
    _emit(
        result,
        as_json=args.json,
        human=[
            f"clip {result['clip']}: added {result['added']}" if result["added"]
            else f"clip {result['clip']}: already has {formats}",
            *[f"  {fmt:5s} {info['path']}" for fmt, info in result["formats"].items()],
        ],
    )
    return 0


def cmd_verify(args) -> int:
    session = Session.open(args.session, root=args.home)
    report = session.verify_chain()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else EXIT_CHAIN
    print(f"session {report['session']}: {'OK' if report['ok'] else 'BROKEN'}")
    for seam in report["seams"]:
        if seam["chain"]["status"] == "first_clip":
            print(f"  {seam['clip']}  first clip")
            continue
        cmp = seam.get("recomputed", {})
        print(
            f"  {seam['clip']}  seam {seam['chain'].get('previous')}->{seam['clip']}"
            f"  identical={cmp.get('identical')}  pixels_changed={cmp.get('pixels_changed')}"
            f"  max_diff={cmp.get('max_diff')}"
        )
    return 0 if report["ok"] else EXIT_CHAIN


def cmd_embed(args) -> int:
    session = Session.open(args.session, root=args.home)
    manifest = session.manifest(args.clip)
    embed = manifest.get("embed", {})
    wanted = args.kind
    if args.json:
        print(json.dumps(embed, ensure_ascii=False, indent=2))
    elif wanted:
        print(embed.get(wanted, ""))
    else:
        for key, value in embed.items():
            print(f"# {key}\n{value}\n")
    return 0


def cmd_batch(args) -> int:
    path = Path(args.file)
    if not path.exists():
        raise CliError(f"batch file not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    jobs = payload.get("jobs") if isinstance(payload, dict) else payload
    if not isinstance(jobs, list) or not jobs:
        raise CliError("batch file must contain a non-empty 'jobs' list")
    started = time.time()
    results = []
    for index, job in enumerate(jobs):
        if not isinstance(job, dict) or not isinstance(job.get("spec"), dict):
            raise CliError(f"jobs[{index}] must be an object with a 'spec' object")
        quality = job.get("quality") or args.quality
        raw_formats = job.get("formats")
        if isinstance(raw_formats, list) and all(isinstance(f, str) for f in raw_formats):
            raw_formats = ",".join(raw_formats)
        elif raw_formats is not None and not isinstance(raw_formats, str):
            raise CliError(f"jobs[{index}].formats must be a string or a list of strings")
        formats = _parse_formats(raw_formats, ["webm"])
        if job.get("session"):
            session = (Session.open(job["session"], root=args.home)
                       if not job.get("create") else
                       Session.create(job["session"], root=args.home,
                                      canvas=job["spec"].get("canvas"),
                                      theme=job["spec"].get("theme")))
            clip = session.add_clip(job["spec"], quality=quality, formats=formats,
                                    strict=not args.no_strict)
            results.append({"job": index, "session": job["session"],
                            "clip": clip["clip"], "paths": clip["formats"]})
        else:
            out = job.get("out") or f"kviz-out/job{index:02d}"
            plan = normalize_spec(job["spec"], canvas=job["spec"].get("canvas"))
            manifest = render_plan(plan, out,
                                   RenderOptions(quality=quality, formats=tuple(formats),
                                                 keep_frames="png" in formats))
            results.append({"job": index, "out": out,
                            "paths": {k: v["path"] for k, v in manifest["formats"].items()}})
        print(f"[{index + 1}/{len(jobs)}] ok  {results[-1].get('clip') or results[-1]['out']}",
              file=sys.stderr)
    _emit({"ok": True, "elapsed_s": round(time.time() - started, 2), "results": results},
          as_json=args.json,
          human=[f"batch {len(results)} jobs in {time.time() - started:.1f}s",
                 *[f"  job {r['job']}: {r.get('clip') or r['out']}" for r in results]])
    return 0


def cmd_mcp_config(args) -> int:
    """Print how to launch this install as an MCP server (always JSON).

    The host has to spawn us, so it needs the executable, the working
    directory and the env vars we read; only we can answer those correctly.
    See `kviz.mcpconfig` for why each field cannot be derived host-side.
    """
    from .mcpconfig import manifest

    print(json.dumps(manifest(), ensure_ascii=False, indent=2))
    return 0


def cmd_mcp(args) -> int:
    from .mcp import run_stdio

    run_stdio()
    return 0


def cmd_setup_tex(args) -> int:
    from .texinstall import install_tinytex

    result = install_tinytex(force=args.force, quiet=args.quiet)
    _emit(result, as_json=args.json,
          human=[f"TinyTeX installed at {result['bin']}",
                 f"latex: {result['latex']}",
                 f"installed packages: {', '.join(result['packages'])}"])
    return 0


def cmd_serve(args) -> int:
    from .serve import serve

    serve(port=args.port, host=args.host, root=args.root)
    return 0


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kviz",
        description="Agent-friendly transparent knowledge-visualisation clips (manim).",
    )
    parser.add_argument("--version", action="version", version=f"kviz {__version__}")
    parser.add_argument("--home", default=None,
                        help="sessions root (default: ./.kviz, env KVIZ_HOME)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="check manim/ffmpeg/latex/font health")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("capabilities", help="machine-readable environment capabilities")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_capabilities)

    p = sub.add_parser("docs", help="print the DSL reference (for agents)")
    p.set_defaults(func=cmd_docs)

    p = sub.add_parser("init", help="create a session")
    p.add_argument("name")
    p.add_argument("--width", type=int, default=1080)
    p.add_argument("--height", type=int, default=720)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--theme", default="paper")
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("add", help="append a clip to a session (renders immediately)")
    p.add_argument("session")
    p.add_argument("--spec", required=True, help="clip JSON file, or '-' for stdin")
    p.add_argument("--formats", default=None, help="e.g. webm,png,apng")
    p.add_argument("--quality", choices=["low", "medium", "high"], default=None)
    p.add_argument("--no-strict", action="store_true", help="do not fail on chain seam mismatch")
    p.add_argument("--tolerance", type=int, default=0,
                   help="allowed per-channel difference when checking the seam")
    p.add_argument("--force", action="store_true", help="re-render even if spec is unchanged")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("render", help="render a standalone clip spec")
    p.add_argument("spec")
    p.add_argument("-o", "--out", default=None)
    p.add_argument("--formats", default=None)
    p.add_argument("--quality", choices=["low", "medium", "high"], default="medium")
    p.add_argument("--width", type=int, default=None)
    p.add_argument("--height", type=int, default=None)
    p.add_argument("--fps", type=int, default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("list", help="list sessions")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("info", help="show a session and its clip chain")
    p.add_argument("session")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("manifest", help="dump one clip manifest")
    p.add_argument("session")
    p.add_argument("clip")
    p.set_defaults(func=cmd_clip)

    p = sub.add_parser("export", help="add output formats to an existing clip")
    p.add_argument("session")
    p.add_argument("--clip", required=True)
    p.add_argument("--formats", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("verify", help="verify chain seams pixel by pixel")
    p.add_argument("session")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("embed", help="print embedding snippets")
    p.add_argument("session")
    p.add_argument("--clip", required=True)
    p.add_argument("--kind", choices=["webm", "apng", "webp", "png_sequence", "frame"],
                   default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_embed)

    p = sub.add_parser("batch", help="render a JSON list of clips sequentially")
    p.add_argument("file")
    p.add_argument("--quality", choices=["low", "medium", "high"], default="medium")
    p.add_argument("--no-strict", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser(
        "mcp-config",
        help="print how to launch this install as an MCP server (JSON)",
        description="Host-neutral launch description for the stdio MCP server. "
                    "Honours the global --home (or KVIZ_HOME).",
    )
    p.set_defaults(func=cmd_mcp_config)

    p = sub.add_parser("mcp", help="run the MCP server over stdio")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("setup-tex", help="install TinyTeX inside .venv (isolated LaTeX)")
    p.add_argument("--force", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_setup_tex)

    p = sub.add_parser("serve", help="serve a transparent-clip gallery over HTTP")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--root", default=None, help="sessions directory to serve")
    p.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.home:
        os.environ["KVIZ_HOME"] = str(Path(args.home).resolve())
    try:
        return int(args.func(args))
    except CliError as exc:
        _report_error(exc, EXIT_SPEC)
        return exc.code
    except SpecError as exc:
        _report_error(exc, EXIT_SPEC)
        return EXIT_SPEC
    except ChainError as exc:
        _report_error(exc, EXIT_CHAIN)
        return EXIT_CHAIN
    except (RenderError, encode.EncodeError) as exc:
        _report_error(exc, EXIT_RENDER)
        return EXIT_RENDER
    except OSError as exc:
        # Output/asset I/O failures (permissions, full disk, bad ffmpeg path).
        _report_error(exc, EXIT_RENDER)
        return EXIT_RENDER
    except SessionError as exc:
        _report_error(exc, EXIT_SPEC)
        return EXIT_SPEC
    except ValueError as exc:
        # Theme/colour resolution and JSON decoding raise plain ValueError; they
        # are user-input problems, not crashes, so keep the exit code contract.
        _report_error(exc, EXIT_SPEC)
        return EXIT_SPEC
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


def _report_error(exc: Exception, code: int) -> None:
    print(f"error: {exc}", file=sys.stderr)
    if os.environ.get("KVIZ_DEBUG"):
        import traceback

        traceback.print_exc()


if __name__ == "__main__":
    sys.exit(main())
