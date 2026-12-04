"""Install an isolated TeX distribution (TinyTeX) inside the uv virtualenv.

Keeps the host machine clean: everything lands in ``<venv>/tinytex/TinyTeX`` and
kviz only prepends that ``bin`` directory to the PATH of manim subprocesses.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

TINYTEX_RELEASES = "https://api.github.com/repos/rstudio/tinytex-releases/releases/latest"

#: Packages manim's LaTeX pipeline needs (TeX Live names).
PACKAGES = [
    "standalone",
    "preview",
    "amsmath",
    "amsfonts",
    "doublestroke",  # provides dsfont.sty
    "setspace",
    "tipa",
    "relsize",
    "textcomp",
    "jknapltx",  # provides mathrsfs.sty
    "wasysym",
    "ragged2e",
    "physics",
    "xcolor",
    "microtype",
    "babel-english",
    "lmodern",
    "dvisvgm",
]


def venv_dir() -> Path:
    return Path(sys.executable).parent.parent


def tex_root() -> Path:
    return venv_dir() / "tinytex"


def tex_bin_dir() -> Path:
    return tex_root() / "TinyTeX" / "bin" / "windows"


def _log(message: str, quiet: bool) -> None:
    if not quiet:
        print(message, file=sys.stderr, flush=True)


def _download(url: str, target: Path, quiet: bool) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "kviz"})
    with urllib.request.urlopen(request, timeout=120) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        last_report = 0
        with open(target, "wb") as handle:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if not quiet and total and done - last_report > 8 * 1024 * 1024:
                    last_report = done
                    _log(f"  downloaded {done / 1048576:.0f}/{total / 1048576:.0f} MB", quiet)


def _installer_url() -> str:
    request = urllib.request.Request(TINYTEX_RELEASES, headers={"User-Agent": "kviz"})
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.load(response)
    for asset in payload.get("assets", []):
        name = asset.get("name", "")
        if name.startswith("TinyTeX-1-windows") and name.endswith(".exe"):
            return asset["browser_download_url"]
    raise RuntimeError(
        "could not find a TinyTeX-1 Windows asset in the latest release; "
        "install TeX Live manually and set KVIZ_TEX_BIN"
    )


def _latex_version() -> str | None:
    latex = tex_bin_dir() / "latex.exe"
    if not latex.exists():
        return None
    try:
        out = subprocess.run([str(latex), "--version"], capture_output=True, text=True,
                             timeout=30).stdout
        return out.splitlines()[0].strip() if out else None
    except Exception:  # pragma: no cover
        return None


def install_tinytex(*, force: bool = False, quiet: bool = False) -> dict:
    if os.name != "nt":
        raise RuntimeError(
            "kviz setup-tex currently automates Windows only. On macOS/Linux install "
            "TeX Live (e.g. `tlmgr install ...`) and set KVIZ_TEX_BIN."
        )
    bin_dir = tex_bin_dir()
    if (bin_dir / "latex.exe").exists() and not force:
        _log(f"TinyTeX already installed at {bin_dir}", quiet)
        return {
            "ok": True,
            "reused": True,
            "bin": str(bin_dir),
            "latex": _latex_version(),
            "packages": PACKAGES,
        }

    tex_root().mkdir(parents=True, exist_ok=True)
    url = _installer_url()
    _log(f"downloading {url}", quiet)
    with tempfile.TemporaryDirectory(prefix="kviz-tex-") as tmp:
        installer = Path(tmp) / "tinytex-installer.exe"
        _download(url, installer, quiet)
        _log("extracting TinyTeX ...", quiet)
        proc = subprocess.run(
            [str(installer), "-y", f"-o{tex_root()}"],
            capture_output=True, text=True, timeout=900,
        )
        if proc.returncode != 0 and not (bin_dir / "latex.exe").exists():
            tail = "\n".join((proc.stderr or proc.stdout or "").splitlines()[-10:])
            raise RuntimeError(f"TinyTeX extraction failed: {tail}")

    if not (bin_dir / "latex.exe").exists():
        raise RuntimeError(f"latex.exe not found after extraction: {bin_dir}")

    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    tlmgr = bin_dir / "tlmgr.bat"
    if not tlmgr.exists():
        tlmgr = bin_dir / "tlmgr.exe"
    _log("installing LaTeX packages (tlmgr) ...", quiet)
    proc = subprocess.run(
        [str(tlmgr), "install", *PACKAGES],
        capture_output=True, text=True, timeout=1800, env=env,
    )
    log = (proc.stdout or "") + (proc.stderr or "")
    _log("\n".join(log.splitlines()[-6:]), quiet)

    missing = [name for name in ("latex.exe", "dvisvgm.exe") if not (bin_dir / name).exists()]
    if missing:
        raise RuntimeError(f"TinyTeX incomplete, missing {missing}; see tlmgr output")

    return {
        "ok": True,
        "reused": False,
        "bin": str(bin_dir),
        "latex": _latex_version(),
        "packages": PACKAGES,
        "tlmgr_warnings": log.splitlines()[-6:],
    }
