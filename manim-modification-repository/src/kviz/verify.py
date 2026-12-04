"""Frame comparison used to prove the chain seam (clip N intro == clip N-1 end)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
from PIL import Image


def frame_hash(path: str | Path) -> str:
    with Image.open(path) as image:
        arr = np.asarray(image.convert("RGBA"))
    return hashlib.sha256(arr.tobytes()).hexdigest()


def compare_frames(
    previous: str | Path, current: str | Path, *, tolerance: int = 0
) -> dict:
    """Compare two RGBA frames and optionally write an amplified diff image."""
    prev_path, cur_path = Path(previous), Path(current)
    with Image.open(prev_path) as image:
        prev = np.asarray(image.convert("RGBA")).astype(np.int16)
    with Image.open(cur_path) as image:
        cur = np.asarray(image.convert("RGBA")).astype(np.int16)

    if prev.shape != cur.shape:
        return {
            "identical": False,
            "status": "size_mismatch",
            "previous_size": list(prev.shape[1::-1]),
            "current_size": list(cur.shape[1::-1]),
            "max_diff": 255,
            "pixels_changed": -1,
            "changed_ratio": 1.0,
            "diff_image": None,
        }

    delta = np.abs(prev - cur).max(axis=2)
    changed = delta > tolerance
    pixels = int(changed.sum())
    total = int(delta.size)
    result = {
        "identical": pixels == 0,
        "status": "ok" if pixels == 0 else "mismatch",
        "max_diff": int(delta.max()) if total else 0,
        "pixels_changed": pixels,
        "changed_ratio": round(pixels / total, 6) if total else 0.0,
        "previous_sha256": frame_hash(prev_path),
        "current_sha256": frame_hash(cur_path),
        "diff_image": None,
    }
    if pixels:
        diff_path = cur_path.parent / "chain_diff.png"
        # Amplified, visible diff: changed pixels in magenta over a dimmed copy.
        rgba = np.zeros((*delta.shape, 4), dtype=np.uint8)
        rgba[..., 0] = 255
        rgba[..., 1] = 0
        rgba[..., 2] = 255
        rgba[..., 3] = np.where(changed, 255, 0).astype(np.uint8)
        Image.fromarray(rgba, "RGBA").save(diff_path)
        result["diff_image"] = str(diff_path)
    return result
