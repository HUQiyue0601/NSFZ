"""kviz — agent-friendly knowledge-visualisation clips built on manim.

Public API::

    from kviz import Session
    s = Session.create("demo", canvas={"width": 1080, "height": 720, "fps": 30})
    s.add_clip({"objects": [{"id": "t", "type": "text", "text": "勾股定理"}],
                "steps": [{"op": "write", "target": "t"}]})
"""

from __future__ import annotations

__version__ = "0.1.0"

from .session import Session, SessionError, default_root, sessions_dir  # noqa: E402
from .spec import SpecError, normalize_spec, spec_hash  # noqa: E402
from .state import ChainError  # noqa: E402
from .theme import COLOR_TOKENS, SIZE_TOKENS, resolve_theme, theme_names  # noqa: E402

__all__ = [
    "__version__",
    "Session",
    "SessionError",
    "ChainError",
    "SpecError",
    "default_root",
    "sessions_dir",
    "normalize_spec",
    "spec_hash",
    "resolve_theme",
    "theme_names",
    "COLOR_TOKENS",
    "SIZE_TOKENS",
]
