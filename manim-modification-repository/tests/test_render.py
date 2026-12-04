import json
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from kviz import Session

pytestmark = pytest.mark.slow


def test_chain_render_alpha_and_verification(home):
    session = Session.create(
        "chain", root=home, canvas={"width": 480, "height": 270, "fps": 15}, theme="paper"
    )
    clip1 = session.add_clip(
        {
            "objects": [
                {"id": "t", "type": "text", "text": "甲乙丙", "at": [240, 90], "size": "title"}
            ],
            "steps": [{"op": "write", "target": "t", "run_time": 0.5},
                      {"op": "wait", "seconds": 0.4}],
        },
        quality="low",
        formats=["webm", "png"],
    )
    assert clip1["clip"] == "0001"
    assert clip1["transparent"] is True
    assert clip1["alpha"]["background_alpha"] == 0
    webm = clip1["formats"]["webm"]["path"]
    assert webm.endswith(".webm")

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,pix_fmt",
         "-show_entries", "stream_tags=alpha_mode", "-of", "json", webm],
        capture_output=True, text=True,
    )
    assert probe.returncode == 0
    info = json.loads(probe.stdout)["streams"][0]
    assert info["codec_name"] == "vp9"
    tags = {k.lower(): v for k, v in (info.get("tags") or {}).items()}
    assert tags.get("alpha_mode") == "1"

    duration_probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", webm],
        capture_output=True, text=True,
    )
    webm_duration = float(json.loads(duration_probe.stdout)["format"]["duration"])
    assert webm_duration == pytest.approx(clip1["duration"], abs=0.1)
    assert Path(webm).stat().st_size > 1_000

    # first frame must be transparent at the corner
    with Image.open(session.clip_dir("0001") / "first.png") as image:
        rgba = image.convert("RGBA")
        assert rgba.getpixel((0, 0))[3] == 0

    # clip 2 adds an object; its first frame must equal clip 1's last frame
    clip2 = session.add_clip(
        {
            "objects": [{"id": "d", "type": "dot", "r": 10, "at": [240, 200], "color": "accent"}],
            "steps": [{"op": "fade_in", "target": "d"}],
        },
        quality="low",
        formats=["webm"],
    )
    assert clip2["chain"]["status"] == "ok"
    assert clip2["chain"]["identical"] is True

    # clip 3 removes an object and moves another
    clip3 = session.add_clip(
        {"steps": [{"op": "fade_out", "target": "t"},
                   {"op": "move", "target": "d", "to": [120, 120]}]},
        quality="low",
        formats=["webm"],
    )
    assert clip3["chain"]["identical"] is True

    report = session.verify_chain()
    assert report["ok"] is True
    assert len(report["seams"]) == 3

    summary = session.summary()
    assert summary["clip_count"] == 3
    assert summary["chain_ok"] is True
    assert summary["total_duration"] == pytest.approx(
        sum(c["duration"] for c in summary["clips"]), abs=1e-4
    )

    # png sequence timeline exists and matches frame count
    manifest = session.manifest("0001")
    timeline_path = session.clip_dir("0001") / "frames" / "timeline.json"
    assert timeline_path.exists()
    timeline = json.loads(timeline_path.read_text(encoding="utf-8"))
    assert timeline["frame_count"] == manifest["frame_count"]
    assert timeline["fps"] == 15
    assert len(timeline["frames"]) == timeline["frame_count"]


def test_idempotent_render_and_export(home):
    session = Session.create(
        "idem", root=home, canvas={"width": 320, "height": 180, "fps": 15}, theme="paper"
    )
    spec = {
        "objects": [{"id": "t", "type": "text", "text": "幂等", "size": "title"}],
        "steps": [{"op": "write", "target": "t", "run_time": 0.3}],
    }
    first = session.add_clip(spec, quality="low", formats=["webm"])
    second = session.add_clip(spec, quality="low", formats=["webm"])
    assert second["reused"] is True
    assert len(session.clips) == 1
    assert first["clip"] == second["clip"]

    exported = session.export_clip("0001", ["apng", "png"])
    assert exported["clip"] == "0001"
    assert (session.clip_dir("0001") / "clip.apng").exists()
    manifest = session.manifest("0001")
    assert "apng" in manifest["formats"]
    assert "png" in manifest["formats"]


def test_move_left_aligned_text_keeps_anchor(home):
    """``move`` must honour the text anchor; the rebuilt end frame proves it."""
    import numpy as np

    session = Session.create(
        "align", root=home, canvas={"width": 480, "height": 270, "fps": 15}, theme="paper"
    )
    session.add_clip(
        {"objects": [{"id": "t", "type": "text", "text": "左对齐文字", "at": [80, 100],
                      "align": "left", "size": "body"}],
         "steps": [{"op": "fade_in", "target": "t"}]},
        quality="low", formats=["webm"],
    )
    session.add_clip(
        {"steps": [{"op": "move", "target": "t", "to": [240, 150]}]},
        quality="low", formats=["webm"],
    )
    report = session.verify_chain()
    assert report["ok"] is True
    with Image.open(session.clip_dir("0002") / "last.png") as image:
        alpha = np.asarray(image.convert("RGBA"))[..., 3]
    xs = np.nonzero(alpha > 8)[1]
    assert xs.size
    # low quality renders at 0.5x, so design x=240 lands at pixel 120
    manifest = session.manifest("0002")
    scale = manifest["pixel"]["width"] / manifest["canvas"]["width"]
    assert abs(int(xs.min()) - round(240 * scale)) <= 3, xs.min()


def test_morph_chain(home):
    session = Session.create(
        "morph", root=home, canvas={"width": 480, "height": 270, "fps": 15}, theme="paper"
    )
    session.add_clip(
        {"objects": [{"id": "box", "type": "rect", "w": 120, "h": 80, "at": [240, 135],
                      "color": "accent", "fill_opacity": 0.2}],
         "steps": [{"op": "create", "target": "box", "run_time": 0.3}]},
        quality="low", formats=["webm"],
    )
    session.add_clip(
        {"steps": [{"op": "morph", "target": "box",
                    "to": {"type": "circle", "r": 40, "at": [240, 135], "color": "accent",
                           "fill_opacity": 0.2}}]},
        quality="low", formats=["webm"],
    )
    report = session.verify_chain()
    assert report["ok"] is True


def test_cli_render_and_add(home, tmp_path):
    from conftest import run_cli, tiny_spec

    spec_path = tmp_path / "clip.json"
    spec_path.write_text(json.dumps(tiny_spec(), ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "standalone"
    result = run_cli("render", str(spec_path), "-o", str(out), "--formats", "png,webm",
                     "--quality", "low", home=home)
    assert result.returncode == 0, result.stderr
    assert (out / "clip.json").exists()
    manifest = json.loads((out / "clip.json").read_text(encoding="utf-8"))
    assert manifest["transparent"] is True
    assert manifest["frame_count"] > 0

    assert run_cli("init", "cli", home=home).returncode == 0
    added = run_cli("add", "cli", "--spec", str(spec_path), "--formats", "webm",
                    "--quality", "low", "--json", home=home)
    assert added.returncode == 0, added.stderr
    payload = json.loads(added.stdout)
    assert payload["clip"] == "0001"
    assert payload["chain"]["status"] == "first_clip"
