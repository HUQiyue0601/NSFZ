"""MCP (Model Context Protocol) server over stdio.

Implements the subset of MCP that an agent needs to author and verify clips:
initialize, tools/list, tools/call, resources/list, resources/read, ping.

Design rules borrowed from the MCP tool conventions:
* tools are small and verb-based; ``inputSchema`` is the contract
* binary artifacts are returned as file paths, not base64 (except previews)
* every result carries structured JSON so the model need not parse prose
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__, encode
from .capabilities import capabilities
from .docs import dsl_reference
from .render import RenderOptions, RenderError, render_plan
from .session import Session, SessionError, default_root
from .spec import SpecError, normalize_spec

PROTOCOL_VERSIONS = ("2025-06-18", "2024-11-05")
SERVER_NAME = "kviz"


class ToolError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# tool implementations
# --------------------------------------------------------------------------


def _render_formats(value: Any, default: list[str]) -> list[str]:
    if value is None:
        return list(default)
    if isinstance(value, str):
        formats = [v.strip().lower() for v in value.split(",") if v.strip()]
    elif isinstance(value, list) and all(isinstance(v, str) for v in value):
        formats = [v.strip().lower() for v in value if v.strip()]
    else:
        raise ToolError("formats must be a comma string or a list of strings")
    unknown = [f for f in formats if f not in encode.FORMATS]
    if unknown:
        raise ToolError(f"unknown formats {unknown}; supported: {sorted(encode.FORMATS)}")
    return formats


def _safe_out_dir(raw: Any) -> Path:
    """Constrain `render_spec`'s output directory to inside KVIZ_HOME.

    `out` comes straight from the model, and the model can be steered by text
    inside a document it was asked to explain (prompt injection). `render_plan`
    creates the directory and then `shutil.rmtree`s `<out>/media`, `<out>/frames`
    and `<out>/__pycache__`, so an unvalidated absolute path such as
    `C:/Users/<name>` would let a crafted spec wipe arbitrary user directories.

    Relative paths resolve under KVIZ_HOME; absolute paths must already be
    inside it. Anything that escapes (via `..`, a symlink or a different drive)
    is rejected rather than silently rewritten, so the model gets a clear error
    instead of writing somewhere it did not ask for.
    """
    if raw is None:
        raw = "kviz-out/clip"
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError("out must be a non-empty string")
    candidate = raw.strip()
    root = default_root().resolve()
    target = Path(candidate)
    resolved = (target if target.is_absolute() else root / target).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ToolError(
            f"out must stay inside KVIZ_HOME ({root}); got {candidate!r} "
            f"which resolves to {resolved}"
        ) from None
    return resolved


def _safe_asset_src(raw: Any, root: Path, where: str) -> None:
    """Reject an `image`/`svg` source that escapes KVIZ_HOME.

    `normalize_spec` only checks that `src` exists and is a file; an absolute
    path is used verbatim and a relative one resolves against the process cwd
    (`spec.py:_norm_asset`). The source comes from the model, so a crafted spec
    could point at any readable image on the machine and have it rendered into
    the clip — and `kviz_preview` hands frames back to the model as base64,
    which turns that into a data-exfiltration primitive. Constrain it the same
    way `out` is constrained.
    """
    if not isinstance(raw, str) or not raw.strip():
        # Non-string / empty values are left to spec.py's own validation, which
        # already fails them with a clear message.
        return
    candidate = raw.strip()
    target = Path(candidate)
    resolved = (target if target.is_absolute() else root / target).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ToolError(
            f"{where} must stay inside KVIZ_HOME ({root}); got {candidate!r} "
            f"which resolves to {resolved}"
        ) from None


def _check_asset_sources(node: Any, root: Path, where: str = "spec") -> None:
    """Walk a spec and validate every `src` key, however deeply nested.

    Recursive rather than "top-level objects only": `normalize_step` also
    normalizes inline objects (`spec.py:560`), so `src` can appear under steps
    as well. A conservative scan over every `src` key is cheap (specs are small)
    and cannot miss a nesting level that gets added later.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "src":
                _safe_asset_src(value, root, f"{where}.{key}")
            else:
                _check_asset_sources(value, root, f"{where}.{key}")
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _check_asset_sources(item, root, f"{where}[{i}]")


def _session(name: str) -> Session:
    if not isinstance(name, str) or not name:
        raise ToolError("session name is required")
    try:
        return Session.open(name)
    except SessionError as exc:        raise ToolError(str(exc)) from exc


def tool_capabilities(_args: dict) -> dict:
    return capabilities()


def tool_create_session(args: dict) -> dict:
    name = args.get("name")
    if not name:
        raise ToolError("name is required")
    canvas = {
        "width": args.get("width", 1080),
        "height": args.get("height", 720),
        "fps": args.get("fps", 30),
    }
    try:
        session = Session.create(
            name,
            canvas=canvas,
            theme=args.get("theme") or "paper",
            overwrite=bool(args.get("overwrite", False)),
        )
    except (SessionError, SpecError) as exc:
        raise ToolError(str(exc)) from exc
    return {"ok": True, **session.summary()}


def tool_add_clip(args: dict) -> dict:
    session = _session(args.get("session") or "")
    spec = args.get("spec")
    if not isinstance(spec, dict):
        raise ToolError("spec must be an object with 'objects' and 'steps'")
    formats = _render_formats(args.get("formats"), ["webm", "png"])
    quality = args.get("quality") or "medium"
    root = default_root().resolve()
    _check_asset_sources(spec, root)
    try:
        result = session.add_clip(
            spec,
            quality=quality,
            formats=formats,
            strict=bool(args.get("strict", True)),
            force=bool(args.get("force", False)),
            base_dir=root,
        )
    except (SpecError, SessionError) as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:  # chain/render errors carry useful messages
        raise ToolError(f"{type(exc).__name__}: {exc}") from exc
    return result


def tool_render_spec(args: dict) -> dict:
    spec = args.get("spec")
    if not isinstance(spec, dict):
        raise ToolError("spec must be an object")
    out = _safe_out_dir(args.get("out"))
    formats = _render_formats(args.get("formats"), ["webm", "png"])
    root = default_root().resolve()
    _check_asset_sources(spec, root)
    try:
        plan = normalize_spec(spec, base_dir=root)
    except SpecError as exc:
        raise ToolError(str(exc)) from exc
    manifest = render_plan(
        plan,
        out,
        RenderOptions(
            quality=args.get("quality") or "medium",
            formats=tuple(formats),
            keep_frames="png" in formats,
        ),
    )
    return {
        "ok": True,
        "out": str(out),
        "duration": manifest["duration"],
        "pixel": manifest["pixel"],
        "fps": manifest["fps"],
        "transparent": manifest["transparent"],
        "alpha": manifest["alpha"],
        "formats": {k: v["path"] for k, v in manifest["formats"].items()},
        "poster": manifest["first_frame"],
        "last_frame": manifest["last_frame"],
        "manifest": str(Path(out) / "clip.json"),
    }


def tool_list_sessions(_args: dict) -> dict:
    return {"sessions": Session.list()}


def tool_get_session(args: dict) -> dict:
    return _session(args.get("session") or "").summary()


def tool_get_clip(args: dict) -> dict:
    session = _session(args.get("session") or "")
    clip = args.get("clip")
    if clip is None:
        raise ToolError("clip is required (e.g. '0001' or 1)")
    try:
        return session.manifest(clip)
    except SessionError as exc:
        raise ToolError(str(exc)) from exc


def tool_verify(args: dict) -> dict:
    return _session(args.get("session") or "").verify_chain()


def tool_export(args: dict) -> dict:
    session = _session(args.get("session") or "")
    clip = args.get("clip")
    if clip is None:
        raise ToolError("clip is required")
    formats = _render_formats(args.get("formats"), ["apng"])
    try:
        return session.export_clip(clip, formats)
    except SessionError as exc:
        raise ToolError(str(exc)) from exc


def tool_docs(_args: dict) -> dict:
    return {"dsl": dsl_reference(), "capabilities": capabilities()}


TOOLS: dict[str, dict] = {
    "kviz_capabilities": {
        "fn": tool_capabilities,
        "description": (
            "Report what this machine can render: manim/ffmpeg/LaTeX versions, "
            "available output formats, fonts, themes, object types and operations. "
            "Call this before authoring clips."
        ),
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "read_only": True,
    },
    "kviz_create_session": {
        "fn": tool_create_session,
        "description": (
            "Create a clip session (a chain of clips that continue each other). "
            "Choose canvas size, fps and theme once; later clips inherit them."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "session id, e.g. 'pythagoras'"},
                "width": {"type": "integer", "default": 1080},
                "height": {"type": "integer", "default": 720},
                "fps": {"type": "integer", "default": 30},
                "theme": {"type": "string", "default": "paper",
                          "description": "'paper' (light boards) or 'night' (dark boards)"},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "read_only": False,
    },
    "kviz_add_clip": {
        "fn": tool_add_clip,
        "description": (
            "Append a clip to a session and render it. The clip starts exactly where "
            "the previous clip ended (same canvas, inherited objects). Returns file "
            "paths (webm/png/poster), duration, alpha/bbox info and chain verification. "
            "Prefer 2-8 second clips; split longer explanations into several clips. "
            "Objects survive across clips: anything you do not fade out stays on screen "
            "in every later clip, so a new subtitle must REPLACE the previous one, never "
            "add on top of it — fade out the old caption and write the new one, or morph "
            "it in place (morph keeps the id and position and cannot leave a ghost)."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "spec": {
                    "type": "object",
                    "description": (
                        "Clip spec: {title?, objects:[...], steps:[...], tail?}. "
                        "See kviz_docs / resources 'kviz://docs/dsl' for the schema."
                    ),
                    "properties": {
                        "title": {"type": "string"},
                        "objects": {"type": "array", "items": {"type": "object"}},
                        "steps": {"type": "array", "items": {"type": "object"}},
                        "tail": {"type": "number"},
                    },
                    "required": ["objects", "steps"],
                    "additionalProperties": True,
                },
                "quality": {"type": "string", "enum": ["low", "medium", "high"],
                            "default": "medium"},
                "formats": {"oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ], "default": "webm,png"},
                "strict": {"type": "boolean", "default": True},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["session", "spec"],
            "additionalProperties": False,
        },
        "read_only": False,
    },
    "kviz_render_spec": {
        "fn": tool_render_spec,
        "description": (
            "Render a standalone clip spec (no session, no chaining) into a directory. "
            "Useful for one-off animations or previews. `out` must stay inside KVIZ_HOME "
            "(relative paths resolve there); prefer add_clip, which needs no `out`."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "spec": {"type": "object"},
                "out": {
                    "type": "string",
                    "description": "Output directory, relative to KVIZ_HOME. Must not escape it.",
                },
                "quality": {"type": "string", "enum": ["low", "medium", "high"]},
                "formats": {"oneOf": [{"type": "string"},
                                      {"type": "array", "items": {"type": "string"}}]},
            },
            "required": ["spec"],
            "additionalProperties": False,
        },
        "read_only": False,
    },
    "kviz_list_sessions": {
        "fn": tool_list_sessions,
        "description": "List sessions with clip counts, duration and canvas.",
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "read_only": True,
    },
    "kviz_get_session": {
        "fn": tool_get_session,
        "description": "Show one session: clips, state objects, next clip id, chain health.",
        "schema": {
            "type": "object",
            "properties": {"session": {"type": "string"}},
            "required": ["session"],
            "additionalProperties": False,
        },
        "read_only": True,
    },
    "kviz_get_clip": {
        "fn": tool_get_clip,
        "description": "Return a clip's full manifest (paths, alpha, bbox, chain info).",
        "schema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "clip": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
            },
            "required": ["session", "clip"],
            "additionalProperties": False,
        },
        "read_only": True,
    },
    "kviz_verify": {
        "fn": tool_verify,
        "description": (
            "Recompute all chain seams pixel by pixel. Use after editing clips or "
            "when a seam mismatch is reported."
        ),
        "schema": {
            "type": "object",
            "properties": {"session": {"type": "string"}},
            "required": ["session"],
            "additionalProperties": False,
        },
        "read_only": True,
    },
    "kviz_export": {
        "fn": tool_export,
        "description": "Add extra output formats (apng/webp/mov/mp4) to an existing clip.",
        "schema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "clip": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
                "formats": {"oneOf": [{"type": "string"},
                                      {"type": "array", "items": {"type": "string"}}]},
            },
            "required": ["session", "clip", "formats"],
            "additionalProperties": False,
        },
        "read_only": False,
    },
    "kviz_docs": {
        "fn": tool_docs,
        "description": "Return the DSL reference (object types, animation ops, chaining rules) "
                       "and current environment capabilities.",
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "read_only": True,
    },
}

#: extra convenience tool: render a clip and return a PNG preview as an image block
PREVIEW_TOOL = {
    "name": "kviz_preview",
    "description": (
        "Return the first or last frame of a clip as an image so you can visually "
        "check the result before continuing the chain."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "session": {"type": "string"},
            "clip": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
            "frame": {"type": "string", "enum": ["first", "last"], "default": "last"},
        },
        "required": ["session", "clip"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True},
}


# --------------------------------------------------------------------------
# protocol
# --------------------------------------------------------------------------


def _tool_descriptors() -> list[dict]:
    descriptors = []
    for name, spec in TOOLS.items():
        descriptors.append(
            {
                "name": name,
                "description": spec["description"],
                "inputSchema": spec["schema"],
                "annotations": {"readOnlyHint": bool(spec.get("read_only"))},
            }
        )
    descriptors.append(PREVIEW_TOOL)
    return descriptors


def _result(payload: Any) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "structuredContent": payload,
        "isError": False,
    }


def _error(message: str) -> dict:
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }


def _tool_call(params: dict) -> dict:
    name = params.get("name")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        return _error("arguments must be an object")
    if name == "kviz_preview":
        try:
            return _tool_preview(args)
        except (ToolError, SessionError) as exc:
            return _error(str(exc))
        except Exception as exc:
            return _error(f"{type(exc).__name__}: {exc}")
    spec = TOOLS.get(name)
    if spec is None:
        return _error(f"unknown tool {name!r}; available: {sorted(TOOLS) + ['kviz_preview']}")
    try:
        return _result(spec["fn"](args))
    except (ToolError, SpecError, SessionError, RenderError) as exc:
        return _error(str(exc))
    except Exception as exc:  # pragma: no cover - defensive
        return _error(f"{type(exc).__name__}: {exc}")


def _tool_preview(args: dict) -> dict:
    session = _session(args.get("session"))
    clip = args.get("clip")
    frame = args.get("frame") or "last"
    if frame not in ("first", "last"):
        return _error("frame must be 'first' or 'last'")
    try:
        manifest = session.manifest(clip)
    except SessionError as exc:
        return _error(str(exc))
    path = Path(manifest["first_frame"] if frame == "first" else manifest["last_frame"])
    if not path.exists():
        return _error(f"frame missing: {path}")
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    info = {
        "session": session.name,
        "clip": session._normalise_clip_id(clip),
        "frame": frame,
        "path": str(path),
        "width": manifest["pixel"]["width"],
        "height": manifest["pixel"]["height"],
        "duration": manifest["duration"],
        "chain": manifest.get("chain", {}),
    }
    return {
        "content": [
            {"type": "text", "text": json.dumps(info, ensure_ascii=False, indent=2)},
            {"type": "image", "data": data, "mimeType": "image/png"},
        ],
        "structuredContent": info,
        "isError": False,
    }


def _resource_list() -> dict:
    resources = [
        {
            "uri": "kviz://docs/dsl",
            "name": "kviz DSL reference",
            "description": "Clip spec schema, object types, animation ops, chaining rules",
            "mimeType": "text/markdown",
        },
        {
            "uri": "kviz://capabilities",
            "name": "kviz capabilities",
            "description": "Manim/ffmpeg/LaTeX versions and available formats",
            "mimeType": "application/json",
        },
    ]
    for item in Session.list():
        resources.append(
            {
                "uri": f"kviz://session/{item['name']}",
                "name": f"session {item['name']}",
                "description": (
                    f"{item['clips']} clips, {item['total_duration']}s, "
                    f"{item['canvas']['width']}x{item['canvas']['height']}"
                ),
                "mimeType": "application/json",
            }
        )
    return {"resources": resources}


def _resource_read(uri: str) -> dict:
    if not isinstance(uri, str) or not uri:
        raise ToolError("resource uri must be a string")
    if uri == "kviz://docs/dsl":
        return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": dsl_reference()}]}
    if uri == "kviz://capabilities":
        return {"contents": [{"uri": uri, "mimeType": "application/json",
                              "text": json.dumps(capabilities(), ensure_ascii=False, indent=2)}]}
    if uri.startswith("kviz://session/"):
        rest = uri[len("kviz://session/"):]
        if "/clip/" in rest:
            name, clip = rest.split("/clip/", 1)
            manifest = Session.open(name).manifest(clip)
            return {"contents": [{"uri": uri, "mimeType": "application/json",
                                  "text": json.dumps(manifest, ensure_ascii=False, indent=2)}]}
        summary = Session.open(rest).summary()
        return {"contents": [{"uri": uri, "mimeType": "application/json",
                              "text": json.dumps(summary, ensure_ascii=False, indent=2)}]}
    raise ToolError(f"unknown resource {uri!r}")


def handle(message: dict) -> dict | None:
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    is_notification = "id" not in message
    if not isinstance(params, dict):
        params = {}

    if is_notification:
        # JSON-RPC notifications never get a response (including initialize).
        return None
    if method == "initialize":
        requested = (params.get("protocolVersion") or "").strip()
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": (
                    "kviz renders short transparent animated clips for note boards. "
                    "Read kviz://docs/dsl, then kviz_create_session and kviz_add_clip. "
                    "Each clip continues from the previous clip's last frame."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _tool_descriptors()}}
    if method == "tools/call":
        return {"jsonrpc": "2.0", "id": msg_id, "result": _tool_call(params)}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": _resource_list()}
    if method == "resources/read":
        try:
            result = _resource_read(params.get("uri", ""))
        except (ToolError, SessionError) as exc:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32602, "message": str(exc)}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def run_stdio() -> None:
    # MCP is a UTF-8 JSON protocol even on Windows consoles using GBK.
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover
            pass
    print(f"kviz MCP server {__version__} speaking MCP over stdio", file=sys.stderr)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            print(f"ignoring invalid JSON: {exc}", file=sys.stderr)
            continue
        if not isinstance(message, dict):
            # A JSON string/list/number is not a JSON-RPC message; never let it
            # crash the stdio server (the error path below also assumes a dict).
            print("ignoring non-object JSON-RPC message", file=sys.stderr)
            continue
        try:
            response = handle(message)
        except Exception as exc:  # pragma: no cover - defensive
            msg_id = message.get("id")
            if msg_id is None:
                continue
            response = {"jsonrpc": "2.0", "id": msg_id,
                        "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)
