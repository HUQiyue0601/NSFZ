"""Session store: create clip chains, render them, verify the seams.

Layout (default root ``./.kviz/sessions``)::

    <name>/session.json
    <name>/clips/0001/{spec.json,plan.json,clip.json,first.png,last.png,clip.webm,frames/}
    <name>/clips/0002/...

The session owns the *end state* after the last clip.  Appending a clip replays
that state instantly and animates only the new steps, so the new clip starts on
exactly the previous final frame.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import encode, render
from .render import RenderOptions
from .spec import (
    SpecError,
    normalize_spec,
    spec_hash,
    to_raw,
    normalize_canvas,
)
from .state import apply_steps, ChainError
from .theme import Theme, resolve_theme
from .verify import compare_frames

SCHEMA_VERSION = 1
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")

DEFAULT_TAIL = 0.3
DEFAULT_FORMATS = ("webm", "png")


class SessionError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_root() -> Path:
    env = os.environ.get("KVIZ_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.cwd() / ".kviz").resolve()


def sessions_dir(root: str | os.PathLike | None = None) -> Path:
    return Path(root).resolve() / "sessions" if root else default_root() / "sessions"


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict:
    try:
        # utf-8-sig also accepts plain UTF-8; it just tolerates a BOM.
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SessionError(f"invalid session JSON {path}: {exc}") from exc


def _session_listing(base: Path) -> list[dict]:
    """Summarise every session directory in *base* (a ``sessions`` directory)."""
    result: list[dict] = []
    if not base.exists():
        return result
    for path in sorted(base.iterdir()):
        if not path.is_dir():
            continue
        meta = path / "session.json"
        if not meta.exists():
            continue
        try:
            data = _read_json(meta)
        except SessionError:
            continue
        result.append(
            {
                "name": data.get("name", path.name),
                "dir": str(path),
                "clips": len(data.get("clips", [])),
                "total_duration": data.get("total_duration", 0.0),
                "canvas": data.get("canvas"),
                "theme": data.get("theme", {}).get("resolved", {}).get("name"),
                "updated": data.get("updated"),
            }
        )
    return result


def list_sessions_in(directory: str | os.PathLike) -> list[dict]:
    """List sessions stored directly in *directory* (e.g. a custom serve root)."""
    return _session_listing(Path(directory))


def _theme_from_data(data: dict) -> Theme:
    resolved = data["theme"]["resolved"]
    return Theme(
        name=resolved.get("name", "custom"),
        font=resolved["font"],
        colors=dict(resolved["colors"]),
        sizes={k: int(v) for k, v in resolved["sizes"].items()},
        math_font=resolved.get("math_font", "default"),
    )


class Session:
    def __init__(self, path: Path, data: dict):
        self.dir = path
        self.data = data

    # ------------------------------------------------------------------
    # construction
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        name: str,
        *,
        root: str | os.PathLike | None = None,
        canvas: dict | None = None,
        theme: str | dict | None = None,
        overwrite: bool = False,
    ) -> "Session":
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise SessionError(
                "session name must match [A-Za-z0-9][A-Za-z0-9_-]{0,39}, e.g. 'demo'"
            )
        # Validate everything before touching the filesystem: a bad theme/canvas
        # must not leave a half-created session behind (and, with overwrite=True,
        # must not delete the existing one).
        canvas = normalize_canvas(canvas or {})
        theme_input = theme if theme is not None else "paper"
        try:
            theme_obj = resolve_theme(theme_input)
        except (TypeError, ValueError) as exc:
            raise SessionError(f"invalid theme: {exc}") from exc

        base = sessions_dir(root) / name
        if base.exists():
            if not overwrite:
                raise SessionError(
                    f"session {name!r} already exists at {base}; open it or pass --overwrite"
                )
            shutil.rmtree(base)
        base.mkdir(parents=True)
        (base / "clips").mkdir()

        data = {
            "schema": SCHEMA_VERSION,
            "name": name,
            "created": _now(),
            "updated": _now(),
            "canvas": canvas,
            "theme": {
                "input": theme_input,
                "resolved": theme_obj.to_dict(),
            },
            "defaults": {
                "quality": "medium",
                "formats": list(DEFAULT_FORMATS),
                "tail": DEFAULT_TAIL,
            },
            "clips": [],
            "state": {"objects": [], "updated_from_clip": None},
            "total_duration": 0.0,
            "chain_ok": True,
        }
        _atomic_write(base / "session.json", data)
        return cls(base, data)

    @classmethod
    def open(cls, name: str, *, root: str | os.PathLike | None = None) -> "Session":
        return cls.open_in(sessions_dir(root), name)

    @classmethod
    def open_in(cls, directory: str | os.PathLike, name: str) -> "Session":
        """Open a session stored directly inside *directory*."""
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise SessionError(
                "session name must match [A-Za-z0-9][A-Za-z0-9_-]{0,39}, e.g. 'demo'"
            )
        base = Path(directory) / name
        path = base / "session.json"
        if not path.exists():
            raise SessionError(
                f"session {name!r} not found at {path}; "
                f"create one first (kviz init {name})"
            )
        return cls(base, _read_json(path))

    @classmethod
    def list(cls, *, root: str | os.PathLike | None = None) -> list[dict]:
        return _session_listing(sessions_dir(root))

    def save(self) -> None:
        self.data["updated"] = _now()
        _atomic_write(self.dir / "session.json", self.data)

    # ------------------------------------------------------------------
    # accessors
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self.data["name"]

    @property
    def theme(self) -> Theme:
        return _theme_from_data(self.data)

    @property
    def clips(self) -> list[dict]:
        return self.data["clips"]

    def clip_dir(self, clip: str | int) -> Path:
        clip_id = self._normalise_clip_id(clip)
        return self.dir / "clips" / clip_id

    def clip(self, clip: str | int) -> dict:
        clip_id = self._normalise_clip_id(clip)
        for entry in self.data["clips"]:
            if entry["id"] == clip_id:
                return entry
        raise SessionError(
            f"clip {clip_id!r} not found in session {self.name!r}; "
            f"clips: {[c['id'] for c in self.data['clips']]}"
        )

    def last_clip(self) -> dict | None:
        return self.data["clips"][-1] if self.data["clips"] else None

    def _normalise_clip_id(self, clip: str | int) -> str:
        if isinstance(clip, int):
            return f"{clip:04d}"
        if isinstance(clip, str) and re.fullmatch(r"\d{1,4}", clip):
            return f"{int(clip):04d}"
        raise SessionError(f"clip id must be a number, got {clip!r}")

    def manifest(self, clip: str | int) -> dict:
        path = self.clip_dir(clip) / "clip.json"
        if not path.exists():
            raise SessionError(f"clip manifest missing: {path}")
        return json.loads(path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # appending clips
    # ------------------------------------------------------------------

    def add_clip(
        self,
        spec: dict,
        *,
        quality: str | None = None,
        formats: list[str] | None = None,
        strict: bool = True,
        tolerance: int = 0,
        force: bool = False,
        base_dir: str | os.PathLike | None = None,
    ) -> dict:
        """Validate, render and append a clip.  Returns the session clip record.

        ``base_dir`` resolves relative ``image``/``svg`` sources (the CLI passes
        the spec file's directory; inline/Python specs default to the cwd).
        """
        if not isinstance(spec, dict):
            raise SessionError("clip spec must be an object")
        new_objects = spec.get("objects") or []
        steps = spec.get("steps") or []
        if not new_objects and not steps:
            raise SessionError("a clip needs at least one object or step")

        quality = quality or self.data.get("defaults", {}).get("quality", "medium")
        formats = list(
            formats
            or self.data.get("defaults", {}).get("formats")
            or DEFAULT_FORMATS
        )
        if quality not in render.QUALITY_PRESETS:
            raise SessionError(
                f"unknown quality {quality!r}; expected {sorted(render.QUALITY_PRESETS)}"
            )
        unknown_formats = [fmt for fmt in formats if fmt not in encode.FORMATS]
        if unknown_formats:
            raise SessionError(
                f"unknown format(s) {unknown_formats}; supported: {sorted(encode.FORMATS)}"
            )
        formats = list(dict.fromkeys(formats))
        if tolerance < 0:
            raise SessionError("tolerance must be >= 0")
        request_hash = _spec_request_hash(spec, quality, formats, base_dir)

        # True retry idempotency: the same request against the same last clip is
        # returned as-is, even though the session state already moved on.
        last = self.last_clip()
        if not force and last and last.get("request_hash") == request_hash:
            missing = [fmt for fmt in formats if fmt not in (last.get("formats") or {})]
            if missing:
                self.export_clip(last["id"], missing)
            return self._clip_result(last["id"], reused=True)

        state_objects = self.data["state"]["objects"]
        state_ids = {obj["id"] for obj in state_objects}
        for obj in new_objects:
            if not isinstance(obj, dict):
                raise SpecError("each object must be an object")
            if obj.get("id") in state_ids:
                raise SpecError(
                    f"object id {obj.get('id')!r} already exists in the session state; "
                    "animate it with a step (move/color/morph) or pick a new id"
                )

        combined = [dict(obj) for obj in state_objects] + [
            dict(obj) for obj in new_objects
        ]
        for obj in combined[: len(state_objects)]:
            obj["initial"] = True
        for obj in combined[len(state_objects):]:
            obj["initial"] = False

        effective = {
            "version": 1,
            "canvas": self.data["canvas"],
            "theme": self.data["theme"]["input"],
            "objects": combined,
            "steps": steps,
            "tail": spec.get("tail", self.data.get("defaults", {}).get("tail", DEFAULT_TAIL)),
            "title": spec.get("title", ""),
            "notes": spec.get("notes", ""),
        }
        plan = normalize_spec(
            effective,
            theme=self.theme,
            canvas=self.data["canvas"],
            base_dir=base_dir,
        )

        clip_id = f"{len(self.data['clips']) + 1:04d}"
        clip_dir = self.dir / "clips" / clip_id

        options = RenderOptions(quality=quality, formats=tuple(formats), keep_frames=True)

        # Plan-level deduplication (same plan can arise from a different request).
        plan_hash = spec_hash(plan)
        if not force and last and last.get("spec_hash") == plan_hash:
            missing = [
                fmt for fmt in formats if fmt not in (last.get("formats") or {})
            ]
            if not missing:
                return self._clip_result(last["id"], reused=True)
            self.export_clip(last["id"], missing)
            return self._clip_result(last["id"], reused=True)

        # A new object that is not introduced by write/create/fade_in is added to
        # the scene *before* the first animation.  On a chained clip that makes
        # frame 0 differ from the previous clip's last frame, so fail early with
        # an actionable message instead of rendering and then rejecting the seam.
        if last is not None and strict:
            first_ops = _first_ops(plan["steps"])
            hidden = [
                obj["id"]
                for obj in plan["objects"]
                if not obj.get("initial")
                and first_ops.get(obj["id"]) not in ("write", "create", "fade_in")
            ]
            if hidden:
                raise SpecError(
                    "new object(s) "
                    + ", ".join(repr(i) for i in hidden)
                    + " are not revealed by write/create/fade_in, so they would "
                    "appear in the clip's first frame and break the seam; reveal "
                    "them, or pass strict=False to allow the mismatch"
                )

        # Simulate the end state before rendering: catches invalid transitions
        # (e.g. fading out axes still referenced by a plot) without paying for a
        # render that can never become a valid chain link.
        final_state = apply_steps(
            {obj["id"]: obj for obj in plan["objects"]}, plan["steps"]
        )

        clip_dir.mkdir(parents=True, exist_ok=True)
        (clip_dir / "spec.json").write_text(
            json.dumps(effective, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        manifest = render.render_plan(plan, clip_dir, options)

        chain: dict[str, Any] = {
            "previous": last["id"] if last else None,
            "status": "first_clip" if last is None else "unknown",
            "identical": None,
        }
        if last is not None:
            prev_dir = self.clip_dir(last["id"])
            comparison = compare_frames(prev_dir / "last.png", clip_dir / "first.png",
                                        tolerance=tolerance)
            chain.update(comparison)
            chain["previous"] = last["id"]
            chain["status"] = "ok" if comparison["identical"] else "mismatch"
            if not comparison["identical"]:
                chain["hint"] = (
                    "previous last frame != new first frame; the state replay "
                    "diverged (check fonts, morph targets or manually edited specs)"
                )
                if strict:
                    (clip_dir / "clip.json").write_text(
                        json.dumps({**manifest, "chain": chain}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    raise ChainError(
                        f"chain seam mismatch at clip {clip_id}: "
                        f"{comparison['pixels_changed']} pixels differ "
                        f"(max diff {comparison['max_diff']}); see "
                        f"{clip_dir / 'chain_diff.png'}"
                    )

        manifest["session"] = self.name
        manifest["clip"] = clip_id
        manifest["chain"] = chain
        manifest["artifacts"] = _artifacts(clip_dir, manifest)
        manifest["embed"] = _embed(clip_dir, manifest)
        (clip_dir / "clip.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        record = {
            "id": clip_id,
            "dir": str(clip_dir),
            "title": manifest.get("title") or "",
            "created": _now(),
            "duration": manifest["duration"],
            "frame_count": manifest["frame_count"],
            "fps": manifest["fps"],
            "width": manifest["pixel"]["width"],
            "height": manifest["pixel"]["height"],
            "formats": {k: v["path"] for k, v in manifest["formats"].items()},
            "spec_hash": plan_hash,
            "request_hash": request_hash,
            "first_frame_sha256": manifest["first_frame_sha256"],
            "last_frame_sha256": manifest["last_frame_sha256"],
            "chain": {
                "status": chain["status"],
                "identical": chain["identical"],
                "max_diff": chain.get("max_diff"),
                "pixels_changed": chain.get("pixels_changed"),
                "previous": chain.get("previous"),
            },
            "steps": manifest["steps"],
            "objects": manifest["objects"],
            "quality": manifest["quality"],
            # Remember the tolerance used for this clip's incoming seam so that
            # ``verify_chain`` does not report it as broken for a deliberately
            # tolerated difference.
            "tolerance": int(tolerance),
        }

        state = final_state
        self.data["clips"].append(record)
        self.data["state"] = {
            "objects": [to_raw(obj) for obj in state.values()],
            "updated_from_clip": clip_id,
        }
        self.data["total_duration"] = round(
            sum(c["duration"] for c in self.data["clips"]), 4
        )
        self.data["chain_ok"] = all(
            c.get("chain", {}).get("status") in ("ok", "first_clip")
            for c in self.data["clips"]
        )
        self.save()
        return self._clip_result(clip_id)

    def _clip_result(self, clip_id: str, *, reused: bool = False) -> dict:
        manifest = self.manifest(clip_id)
        return {
            "session": self.name,
            "clip": clip_id,
            "reused": reused,
            "dir": str(self.clip_dir(clip_id)),
            "duration": manifest["duration"],
            "fps": manifest["fps"],
            "pixel": manifest["pixel"],
            "transparent": manifest["transparent"],
            "alpha": manifest["alpha"],
            "bbox": manifest["bbox"],
            "chain": manifest.get("chain", {}),
            "formats": manifest.get("formats", {}),
            "artifacts": manifest.get("artifacts", {}),
            "embed": manifest.get("embed", {}),
            "poster": manifest.get("poster"),
            "last_frame": manifest.get("last_frame"),
            "spec_hash": manifest.get("spec_hash"),
        }

    # ------------------------------------------------------------------
    # reporting
    # ------------------------------------------------------------------

    def summary(self) -> dict:
        return {
            "name": self.name,
            "dir": str(self.dir),
            "canvas": self.data["canvas"],
            "theme": self.data["theme"]["resolved"]["name"],
            "clips": [
                {
                    "id": c["id"],
                    "title": c.get("title", ""),
                    "duration": c["duration"],
                    "formats": sorted(c.get("formats", {})),
                    "chain": c.get("chain", {}),
                    "poster": str(self.clip_dir(c["id"]) / "poster.png"),
                    "last_frame": str(self.clip_dir(c["id"]) / "last.png"),
                }
                for c in self.data["clips"]
            ],
            "clip_count": len(self.data["clips"]),
            "total_duration": self.data["total_duration"],
            "chain_ok": self.data.get("chain_ok", True),
            "state_objects": [
                {"id": o["id"], "type": o["type"], "at": o["at"]}
                for o in self.data["state"]["objects"]
            ],
            "next_clip": f"{len(self.data['clips']) + 1:04d}",
            "defaults": self.data.get("defaults", {}),
        }

    def verify_chain(self) -> dict:
        """Recompute seams from stored frames and hashes."""
        results = []
        prev: dict | None = None
        for entry in self.data["clips"]:
            clip_dir = self.clip_dir(entry["id"])
            item: dict[str, Any] = {
                "clip": entry["id"],
                "first_exists": (clip_dir / "first.png").exists(),
                "last_exists": (clip_dir / "last.png").exists(),
                "chain": entry.get("chain", {}),
            }
            if prev is not None:
                prev_last = self.clip_dir(prev["id"]) / "last.png"
                current_first = clip_dir / "first.png"
                if not prev_last.exists() or not current_first.exists():
                    item["ok"] = False
                    item["error"] = f"missing frame(s) for seam {prev['id']}->{entry['id']}"
                else:
                    comparison = compare_frames(
                        prev_last, current_first,
                        tolerance=int(entry.get("tolerance", 0)),
                    )
                    item["recomputed"] = comparison
                    item["ok"] = comparison["identical"]
            else:
                item["ok"] = bool(item["first_exists"] and item["last_exists"])
                if not item["ok"]:
                    item["error"] = "first clip is missing first.png/last.png"
            results.append(item)
            prev = entry
        return {
            "session": self.name,
            "ok": all(r["ok"] for r in results),
            "seams": results,
        }

    def export_clip(self, clip: str | int, formats: list[str], *, force: bool = False) -> dict:
        clip_id = self._normalise_clip_id(clip)
        entry = self.clip(clip_id)
        unknown = [fmt for fmt in formats if fmt not in encode.FORMATS]
        if unknown:
            raise SessionError(
                f"unknown format(s) {unknown}; supported: {sorted(encode.FORMATS)}"
            )
        clip_dir = self.clip_dir(clip_id)
        frames_dir = clip_dir / "frames"
        if not frames_dir.exists() or not any(frames_dir.glob("*.png")):
            raise SessionError(
                f"frames for clip {clip_id} are not kept; re-render the clip "
                "(kviz render --clip ... --force) to retarget formats"
            )
        manifest = self.manifest(clip_id)
        fps = manifest["fps"]
        width, height = manifest["pixel"]["width"], manifest["pixel"]["height"]
        new_formats = list(formats) if force else [
            f for f in formats if f not in manifest.get("formats", {})
        ]
        if "png" in new_formats:
            frames = sorted(
                frames_dir.glob("*.png"),
                key=lambda p: int(p.stem) if p.stem.isdigit() else 0,
            )
            timeline = encode.write_timeline(frames, fps, frames_dir, width=width, height=height)
            manifest["png_sequence"] = timeline
            manifest["formats"]["png"] = {
                "format": "png",
                "path": str(frames_dir),
                "bytes": sum(f.stat().st_size for f in frames),
                "codec": "png",
                "note": "PNG frame sequence + timeline.json",
            }
            new_formats = [f for f in new_formats if f != "png"]
        results = encode.encode_all(
            frames_dir, 0, fps, clip_dir, new_formats, width=width, height=height,
            ffmpeg=encode.find_ffmpeg() or "ffmpeg",
        )
        for result in results:
            manifest["formats"][result.fmt] = result.to_dict()
        manifest["artifacts"] = _artifacts(clip_dir, manifest)
        manifest["embed"] = _embed(clip_dir, manifest)
        (clip_dir / "clip.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        entry["formats"] = {k: v["path"] for k, v in manifest["formats"].items()}
        self.save()
        return {"clip": clip_id, "added": [r.fmt for r in results],
                "formats": manifest["formats"]}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _spec_request_hash(
    spec: dict, quality: str, formats: list[str], base_dir: str | os.PathLike | None
) -> str:
    try:
        return spec_hash(
            {
                "spec": spec,
                "quality": quality,
                "formats": sorted(formats),
                # Relative image/svg sources resolve against base_dir, so it is
                # part of what the request actually renders.
                "base_dir": str(Path(base_dir).resolve()) if base_dir else None,
            }
        )
    except (TypeError, ValueError) as exc:
        raise SpecError(f"clip spec must be JSON-serialisable: {exc}") from exc


def _first_ops(steps: list[dict]) -> dict[str, str]:
    """Map object id -> first op that references it (flattening groups)."""
    result: dict[str, str] = {}

    def visit(items: list[dict]) -> None:
        for step in items:
            if step["op"] == "group":
                visit(step["steps"])
            elif step["op"] != "wait":
                result.setdefault(step["target"], step["op"])

    visit(steps)
    return result


def _artifacts(clip_dir: Path, manifest: dict) -> dict:
    return {
        "poster": str(clip_dir / "poster.png"),
        "last_frame": str(clip_dir / "last.png"),
        "webm": str(clip_dir / "clip.webm") if "webm" in manifest.get("formats", {}) else None,
        "apng": str(clip_dir / "clip.apng") if "apng" in manifest.get("formats", {}) else None,
        "webp": str(clip_dir / "clip.webp") if "webp" in manifest.get("formats", {}) else None,
        "mov": str(clip_dir / "clip.mov") if "mov" in manifest.get("formats", {}) else None,
        "mp4": str(clip_dir / "clip.mp4") if "mp4" in manifest.get("formats", {}) else None,
        "frames_dir": str(clip_dir / "frames") if (clip_dir / "frames").exists() else None,
        "timeline": str(clip_dir / "frames" / "timeline.json")
        if (clip_dir / "frames" / "timeline.json").exists()
        else None,
        "manifest": str(clip_dir / "clip.json"),
    }


def _embed(clip_dir: Path, manifest: dict) -> dict:
    width = manifest["pixel"]["width"]
    embed: dict[str, Any] = {"loop": True}
    if "webm" in manifest.get("formats", {}):
        embed["webm"] = (
            f'<video src="clip.webm" autoplay muted loop playsinline '
            f'width="{width}"></video>'
        )
    if "apng" in manifest.get("formats", {}):
        embed["apng"] = f'<img src="clip.apng" width="{width}" alt="" />'
    if "webp" in manifest.get("formats", {}):
        embed["webp"] = f'<img src="clip.webp" width="{width}" alt="" />'
    embed["frame"] = f'<img src="poster.png" width="{width}" alt="" />'
    if (clip_dir / "frames" / "timeline.json").exists():
        embed["png_sequence"] = (
            f'<img data-kviz-timeline="frames/timeline.json" width="{width}" alt="" />'
        )
    return embed
