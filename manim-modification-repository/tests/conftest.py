import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("KVIZ_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    return tmp_path / "home"


def tiny_spec(**overrides):
    spec = {
        "canvas": {"width": 480, "height": 270, "fps": 15},
        "theme": "paper",
        "objects": [
            {"id": "title", "type": "text", "text": "测试标题", "at": [240, 60], "size": "title"},
        ],
        "steps": [
            {"op": "write", "target": "title", "run_time": 0.4},
            {"op": "wait", "seconds": 0.2},
        ],
        "tail": 0.1,
    }
    spec.update(overrides)
    return spec


def run_cli(*args, home=None, stdin=None, timeout=180):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    if home:
        env["KVIZ_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, "-m", "kviz.cli", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        input=stdin,
        timeout=timeout,
    )


def has_latex() -> bool:
    from kviz.render import latex_available

    return latex_available()
