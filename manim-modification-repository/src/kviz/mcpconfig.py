"""Self-description of how to launch this kviz install as an MCP server.

A host that wants to mount kviz over stdio has to know three things: which
executable to spawn, which working directory it needs, and which environment
variables it reads. All three are facts only *this install* can answer
reliably:

* the console script sits next to ``sys.executable`` (``sys.prefix``), and
  ``kviz`` is usually **not** on PATH -- a host-side script that guessed the
  path produced a "connected, 0 tools" MCP server, with no error anywhere;
* the sessions root is :func:`kviz.session.default_root`, the same function
  every other command uses, so CLI sessions and MCP-rendered clips land in one
  place (they used to diverge, which looked like "render succeeded but the card
  404s");
* the TeX location must come from :func:`kviz.render.tex_bin`, the very function
  the renderer calls. A re-implementation on the host side once disagreed with
  it and *shadowed* a working TeX.

The manifest is deliberately **host-neutral**: it describes a stdio MCP server,
not any particular harness config schema. Mapping it onto a host's own fields
(``command`` / ``args`` / ``env`` / ``cwd`` / per-call timeout) is the host's
job -- this module only reports, it never writes anything outside
``KVIZ_HOME``.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from . import __version__
from .encode import find_ffmpeg
from .render import tex_bin
from .session import default_root

#: Rendering one clip runs manim and then ffmpeg, so a single tool call can
#: legitimately take minutes. Hosts that enforce per-call timeouts should use at
#: least this value; anything smaller can cut a healthy render in half.
RECOMMENDED_TOOL_TIMEOUT_S = 900

#: Size of the tool surface, so a host can sanity-check that it registered
#: everything instead of silently mounting zero tools.
MCP_TOOL_COUNT = 11


def _posix(path: str | Path) -> str:
    """Render a path with forward slashes.

    Windows accepts them in ``CreateProcess`` and in ``cwd``, and they keep the
    JSON free of doubled backslashes.
    """
    return str(path).replace(os.sep, "/")


def launcher() -> tuple[str, list[str]]:
    """Return ``(command, args)`` that starts the stdio MCP server.

    Prefers the installed console script (what the README documents). Falls back
    to ``<python> -m kviz.cli mcp`` for src-layout checkouts and test
    environments where the console script was never generated -- that fallback
    is always launchable, because it reuses the interpreter we are running on.
    """
    name = "kviz.exe" if os.name == "nt" else "kviz"
    scripts = Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")
    for candidate in (scripts / name, Path(sys.executable).parent / name):
        if candidate.is_file():
            return _posix(candidate), ["mcp"]
    found = shutil.which("kviz")
    if found:
        return _posix(Path(found)), ["mcp"]
    return _posix(sys.executable), ["-m", "kviz.cli", "mcp"]


def server_manifest() -> dict:
    """Describe this install as a stdio MCP server."""
    home = default_root()
    # The host hands `cwd` straight to the spawn call; a missing directory is a
    # hard spawn failure on its side. Create it here -- idempotent, and every
    # other command would create it on first use anyway.
    #
    # 用一个不可用的 KVIZ_HOME（例如同名文件）时，OSError 会在 cli.main 里被映射成
    # "渲染错误" 退出码，误导排查方向；这里改抛 ValueError（用户输入问题 → 退出码 2）。
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(
            f"cannot use KVIZ_HOME {home}: {exc} (expected a writable directory)"
        ) from exc

    command, args = launcher()
    env: dict[str, str] = {"KVIZ_HOME": _posix(home)}
    tex = tex_bin()
    if tex:
        env["KVIZ_TEX_BIN"] = _posix(tex)
    # `-m kviz.cli` only works when the package is importable. An installed venv
    # always is; a src-layout checkout may rely on PYTHONPATH -- or on `cwd`, in
    # which case nothing is set and the spawned child would fail to import. So in
    # fallback mode we always put the package's own directory on PYTHONPATH:
    # harmless when it is already importable, load-bearing when it is not.
    if args[:1] == ["-m"]:
        package_root = Path(__file__).resolve().parent.parent
        inherited = os.environ.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            str(package_root) + (os.pathsep + inherited if inherited else "")
        )

    return {
        "name": "kviz",
        "transport": "stdio",
        "command": command,
        "args": args,
        "cwd": _posix(home),
        "env": env,
        "recommended_tool_timeout_s": RECOMMENDED_TOOL_TIMEOUT_S,
        "tool_count": MCP_TOOL_COUNT,
    }


def manifest() -> dict:
    """Full self-description: version, server launch info and warnings."""
    server = server_manifest()
    notes: list[str] = []
    if server["args"][:2] == ["-m", "kviz.cli"]:
        notes.append(
            "console script not found; falling back to `<python> -m kviz.cli mcp` "
            "(src layout). `pip install -e .` would expose the `kviz` entry point."
        )
    if "KVIZ_TEX_BIN" not in server["env"]:
        notes.append(
            "no LaTeX found: `math` / MathTex objects will fail to render; "
            "run `kviz setup-tex` (or set KVIZ_TEX_BIN) and re-run this command."
        )
    if not find_ffmpeg():
        notes.append("ffmpeg not found: only PNG sequences can be produced.")
    return {"kviz": __version__, "server": server, "notes": notes}
