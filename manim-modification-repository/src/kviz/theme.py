"""Themes, colour tokens and font resolution.

A theme is a small, serialisable palette + typography bundle.  Object specs may
reference either a token name (``"accent"``) or a literal colour (``"#4ea8ff"``).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass, field
from typing import Any

#: Named colours available inside specs / themes.
COLOR_TOKENS = (
    "text",
    "muted",
    "accent",
    "accent2",
    "math",
    "shape",
    "good",
    "bad",
    "surface",
    "border",
)

#: Typography scale, in *design pixels* (the same unit as canvas width/height).
SIZE_TOKENS = ("title", "subtitle", "body", "small", "math")

#: Preferred CJK-capable fonts, in order.  The first one installed wins.
_PREFERRED_FONTS = (
    "Microsoft YaHei",
    "Microsoft YaHei UI",
    "Noto Sans SC",
    "Source Han Sans SC",
    "PingFang SC",
    "Hiragino Sans GB",
    "Source Han Sans CN",
    "SimHei",
    "WenQuanYi Micro Hei",
    "Arial",
    "DejaVu Sans",
    "Liberation Sans",
)


@dataclass(frozen=True)
class Theme:
    """Resolved theme: colours + fonts + sizes, ready for the compiler."""

    name: str
    font: str
    colors: dict[str, str]
    sizes: dict[str, int]
    math_font: str = "default"
    extra: dict[str, Any] = field(default_factory=dict, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "font": self.font,
            "math_font": self.math_font,
            "colors": dict(self.colors),
            "sizes": dict(self.sizes),
            **({"extra": dict(self.extra)} if self.extra else {}),
        }

    def color(self, value: str | None, fallback: str = "text") -> str:
        """Resolve a token name / hex colour.  ``None`` -> theme fallback."""
        if value is None:
            value = fallback
        return resolve_color(value, self.colors)

    def size(self, value: int | float | str | None, fallback: str = "body") -> float:
        if value is None:
            value = fallback
        if isinstance(value, str):
            if value not in self.sizes:
                raise KeyError(
                    f"unknown size token {value!r}; expected one of {SIZE_TOKENS} "
                    "or a number"
                )
            return float(self.sizes[value])
        return float(value)


# --------------------------------------------------------------------------
# Built-in themes
# --------------------------------------------------------------------------

_THEME_DEFS: dict[str, dict[str, Any]] = {
    # For white / light note boards: dark ink, saturated accents.
    "paper": {
        "font": None,
        "colors": {
            "text": "#1F2937",
            "muted": "#6B7280",
            "accent": "#2563EB",
            "accent2": "#D97706",
            "math": "#B91C1C",
            "shape": "#0EA5E9",
            "good": "#16A34A",
            "bad": "#DC2626",
            "surface": "#FFFFFF",
            "border": "#111827",
        },
        "sizes": {"title": 84, "subtitle": 60, "body": 44, "small": 32, "math": 52},
    },
    # For dark boards / video editors: light ink, vivid accents.
    "night": {
        "font": None,
        "colors": {
            "text": "#F8FAFC",
            "muted": "#94A3B8",
            "accent": "#60A5FA",
            "accent2": "#FBBF24",
            "math": "#FDE68A",
            "shape": "#5EEAD4",
            "good": "#4ADE80",
            "bad": "#F87171",
            "surface": "#0F172A",
            "border": "#E5E7EB",
        },
        "sizes": {"title": 84, "subtitle": 60, "body": 44, "small": 32, "math": 52},
    },
}


def theme_names() -> list[str]:
    return sorted(_THEME_DEFS)


@functools.lru_cache(maxsize=1)
def installed_fonts() -> tuple[str, ...]:
    """Return installed font family names (cached); empty when Pango is absent."""
    try:
        import manimpango

        return tuple(manimpango.list_fonts())
    except Exception:  # pragma: no cover - depends on host installation
        return ()


def pick_font(preferred: str | None = None) -> str:
    """Pick a deterministic CJK-capable font family available on this host."""
    available = installed_fonts()
    lowered = {name.lower(): name for name in available}
    candidates: list[str] = []
    if preferred:
        candidates.append(preferred)
    candidates.extend(_PREFERRED_FONTS)
    for candidate in candidates:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    # Any font containing common CJK hints.
    for name in available:
        low = name.lower()
        if any(k in low for k in ("yahei", "song", "hei", "kai", "cjk", "noto sans sc")):
            return name
    return preferred or "sans-serif"


def resolve_color(value: str, colors: dict[str, str] | None = None) -> str:
    """Turn ``"accent"`` / ``"#aabbcc"`` / ``"#rrggbbaa"`` into a colour string."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid colour {value!r}")
    raw = value.strip()
    if raw.startswith("#"):
        body = raw[1:]
        if len(body) not in (3, 4, 6, 8) or any(
            ch not in "0123456789abcdefABCDEF" for ch in body
        ):
            raise ValueError(
                f"invalid hex colour {value!r}; expected #RGB, #RGBA, #RRGGBB or #RRGGBBAA"
            )
        return raw
    if colors and raw in colors:
        return colors[raw]
    raise ValueError(
        f"unknown colour token {value!r}; use a hex value like '#2563EB' or one "
        f"of {sorted(colors or COLOR_TOKENS)}"
    )


def resolve_theme(value: str | dict[str, Any] | None, font: str | None = None) -> Theme:
    """Resolve a theme name (``"paper"``/``"night"``) or an inline override dict."""
    if value is None:
        value = "paper"
    if isinstance(value, str):
        if value not in _THEME_DEFS:
            raise ValueError(
                f"unknown theme {value!r}; built-ins: {theme_names()} "
                "(or pass an inline object overriding colors/sizes/font)"
            )
        base = _THEME_DEFS[value]
        colors = dict(base["colors"])
        sizes = dict(base["sizes"])
        theme_font = base["font"]
        name = value
    elif isinstance(value, dict):
        base_name = value.get("extends", "paper")
        if base_name not in _THEME_DEFS:
            raise ValueError(f"unknown base theme {base_name!r} in 'extends'")
        base = _THEME_DEFS[base_name]
        colors = dict(base["colors"])
        sizes = dict(base["sizes"])
        name = str(value.get("name", f"custom:{base_name}"))
        theme_font = base["font"]
        color_overrides = value.get("colors") or {}
        size_overrides = value.get("sizes") or {}
        if not isinstance(color_overrides, dict):
            raise ValueError("theme 'colors' must be an object of token -> colour")
        if not isinstance(size_overrides, dict):
            raise ValueError("theme 'sizes' must be an object of token -> number")
        for key, val in color_overrides.items():
            if key not in COLOR_TOKENS:
                raise ValueError(
                    f"unknown theme colour key {key!r}; expected {COLOR_TOKENS}"
                )
            colors[key] = resolve_color(str(val), colors)
        for key, val in size_overrides.items():
            if key not in SIZE_TOKENS:
                raise ValueError(f"unknown theme size key {key!r}; expected {SIZE_TOKENS}")
            try:
                sizes[key] = int(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"theme size {key!r} must be a number") from exc
        if value.get("font"):
            theme_font = str(value["font"])
    else:
        raise ValueError("theme must be a string name or an object")

    chosen_font = font or (theme_font if theme_font and theme_font != "auto" else None)
    resolved_font = pick_font(chosen_font)
    return Theme(
        name=name,
        font=resolved_font,
        colors=colors,
        sizes=sizes,
        extra={"fps_note": "transparent clips are meant as silent loops"},
    )
