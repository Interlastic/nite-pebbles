"""Customizable XP curve calculations and HTML-to-PNG graph preview rendering.

Supports 8 curve presets (quadratic, flat, linear, exponential, logarithmic,
power, stepped, s_curve) with tunable parameters and optional max-level cap.
All curve functions remain backward-compatible when `curve_config` is None.
"""

from __future__ import annotations

import copy
import html as html_lib
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CURVE_TYPES: Tuple[str, ...] = (
    "quadratic",
    "flat",
    "linear",
    "exponential",
    "logarithmic",
    "power",
    "stepped",
    "s_curve",
)

DEFAULT_CURVE_CONFIG: Dict[str, Any] = {
    "type": "quadratic",
    "base": 100,
    "step": 50,
    "quad_a": 5.0,
    "factor": 1.15,
    "scale": 100.0,
    "exponent": 1.5,
    "tier_size": 5,
    "max_xp": 5000,
    "midpoint": 25.0,
    "steepness": 0.18,
    "max_level": 0,
}

# Hard safety cap to prevent integer/float explosion on extreme exponential curves
MAX_XP_PER_LEVEL = 100_000_000
MAX_SIMULATED_LEVEL = 10_000

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def normalize_curve_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalize and clamp a guild's XP curve configuration dict."""
    cfg = copy.deepcopy(DEFAULT_CURVE_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    ctype = str(raw.get("type", cfg["type"])).strip().lower()
    if ctype in CURVE_TYPES:
        cfg["type"] = ctype

    def _clamp_int(key: str, lo: int, hi: int) -> None:
        try:
            cfg[key] = max(lo, min(hi, int(raw.get(key, cfg[key]))))
        except (TypeError, ValueError):
            pass

    def _clamp_float(key: str, lo: float, hi: float, ndigits: int = 3) -> None:
        try:
            val = float(raw.get(key, cfg[key]))
            if math.isfinite(val):
                cfg[key] = round(max(lo, min(hi, val)), ndigits)
        except (TypeError, ValueError):
            pass

    _clamp_int("base", 10, 1_000_000)
    _clamp_int("step", 0, 1_000_000)
    _clamp_float("quad_a", 0.0, 10_000.0, 2)
    _clamp_float("factor", 1.01, 3.0, 3)
    _clamp_float("scale", 1.0, 1_000_000.0, 2)
    _clamp_float("exponent", 0.2, 4.0, 2)
    _clamp_int("tier_size", 1, 100)
    _clamp_int("max_xp", 50, 10_000_000)
    _clamp_float("midpoint", 1.0, 500.0, 1)
    _clamp_float("steepness", 0.02, 2.0, 3)
    _clamp_int("max_level", 0, 1000)

    if cfg["max_xp"] < cfg["base"]:
        cfg["max_xp"] = cfg["base"]

    return cfg


def xp_for_level(level: int, curve_config: Optional[Dict[str, Any]] = None) -> int:
    """XP required to advance from `level` to `level + 1`."""
    if level < 0:
        return 0
    if curve_config is None:
        return 5 * (level ** 2) + 50 * level + 100

    cfg = normalize_curve_config(curve_config)
    ctype = cfg["type"]
    base = int(cfg["base"])
    lvl = int(level)

    if ctype == "flat":
        val = float(base)
    elif ctype == "linear":
        val = base + int(cfg["step"]) * lvl
    elif ctype == "quadratic":
        val = float(cfg["quad_a"]) * (lvl ** 2) + int(cfg["step"]) * lvl + base
    elif ctype == "exponential":
        factor = float(cfg["factor"])
        # Guard against math overflow on huge exponents
        try:
            exp_val = math.pow(factor, min(lvl, 500))
            val = base * exp_val
        except OverflowError:
            val = float(MAX_XP_PER_LEVEL)
    elif ctype == "logarithmic":
        val = base + float(cfg["scale"]) * math.log2(lvl + 1)
    elif ctype == "power":
        val = base + float(cfg["scale"]) * math.pow(lvl, float(cfg["exponent"]))
    elif ctype == "stepped":
        tier = lvl // max(1, int(cfg["tier_size"]))
        val = base + int(cfg["step"]) * tier
    elif ctype == "s_curve":
        max_xp = int(cfg["max_xp"])
        midpoint = float(cfg["midpoint"])
        steepness = float(cfg["steepness"])
        z = max(-60.0, min(60.0, -steepness * (lvl - midpoint)))
        val = base + (max_xp - base) / (1.0 + math.exp(z))
    else:
        val = 5 * (lvl ** 2) + 50 * lvl + 100

    if not math.isfinite(val):
        return MAX_XP_PER_LEVEL
    return max(1, min(MAX_XP_PER_LEVEL, int(round(val))))


def total_xp_for_level(level: int, curve_config: Optional[Dict[str, Any]] = None) -> int:
    """Total cumulative XP required to reach `level` from level 0."""
    if level <= 0:
        return 0
    capped = min(int(level), MAX_SIMULATED_LEVEL)
    if curve_config is not None:
        cfg = normalize_curve_config(curve_config)
        return sum(xp_for_level(lvl, cfg) for lvl in range(capped))
    return sum(xp_for_level(lvl) for lvl in range(capped))


def level_from_xp(
    total_xp: int,
    curve_config: Optional[Dict[str, Any]] = None,
) -> Tuple[int, int, int]:
    """Return `(level, current_level_xp, needed_for_next_level)` for `total_xp`."""
    remaining = max(0, int(total_xp))
    cfg = normalize_curve_config(curve_config) if curve_config is not None else None
    max_level = int(cfg["max_level"]) if cfg is not None else 0

    level = 0
    while level < MAX_SIMULATED_LEVEL:
        if max_level > 0 and level >= max_level:
            needed = xp_for_level(max_level - 1, cfg) if max_level > 0 else 0
            return max_level, needed, needed
        needed = xp_for_level(level, cfg)
        if remaining < needed:
            return level, remaining, needed
        remaining -= needed
        level += 1
    needed = xp_for_level(level, cfg)
    return level, remaining, needed


def format_curve_formula(curve_config: Optional[Dict[str, Any]]) -> str:
    """Return a concise human-readable mathematical formula for the curve."""
    cfg = normalize_curve_config(curve_config)
    ctype = cfg["type"]
    if ctype == "flat":
        return f"XP(L) = {cfg['base']}"
    if ctype == "linear":
        return f"XP(L) = {cfg['base']} + {cfg['step']} × L"
    if ctype == "quadratic":
        return f"XP(L) = {cfg['quad_a']:g}·L² + {cfg['step']}·L + {cfg['base']}"
    if ctype == "exponential":
        return f"XP(L) = {cfg['base']} × {cfg['factor']:g}^L"
    if ctype == "logarithmic":
        return f"XP(L) = {cfg['base']} + {cfg['scale']:g} × log₂(L + 1)"
    if ctype == "power":
        return f"XP(L) = {cfg['base']} + {cfg['scale']:g} × L^{cfg['exponent']:g}"
    if ctype == "stepped":
        return f"XP(L) = {cfg['base']} + {cfg['step']} × ⌊L / {cfg['tier_size']}⌋"
    if ctype == "s_curve":
        return (
            f"XP(L) = {cfg['base']} + ({cfg['max_xp']}-{cfg['base']}) / "
            f"(1 + e^(-{cfg['steepness']:g}·(L-{cfg['midpoint']:g})))"
        )
    return "XP(L) = 5·L² + 50·L + 100"


def _fmt_compact(val: int) -> str:
    if val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.1f}B"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f}M"
    if val >= 10_000:
        return f"{val / 1_000:.1f}K"
    return f"{val:,}"


def _build_svg_chart(
    values: List[int],
    *,
    width: int = 390,
    height: int = 210,
    stroke_color: str = "#5865F2",
    grad_id: str = "grad1",
) -> str:
    """Build a crisp inline SVG line+area chart for the given level series."""
    pad_l, pad_r, pad_t, pad_b = 54, 14, 16, 28
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    n = max(1, len(values))
    max_val = max(values) if values else 1
    if max_val <= 0:
        max_val = 1

    # Horizontal gridlines (4 divisions)
    grid_lines: List[str] = []
    for i in range(5):
        frac = i / 4.0
        y = pad_t + plot_h * (1.0 - frac)
        tick_val = int(round(max_val * frac))
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            f'stroke="rgba(255,255,255,0.08)" stroke-width="1"/>'
        )
        grid_lines.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" fill="#949BA4" font-size="10" '
            f'text-anchor="end" font-family="Inter,system-ui,sans-serif">{_fmt_compact(tick_val)}</text>'
        )

    # X-axis ticks
    x_ticks: List[str] = []
    step_idx = max(1, (n - 1) // 5)
    tick_indices = list(range(0, n, step_idx))
    if (n - 1) not in tick_indices:
        tick_indices.append(n - 1)
    for idx in tick_indices:
        x = pad_l + (plot_w * idx / max(1, n - 1))
        x_ticks.append(
            f'<text x="{x:.1f}" y="{height - 8}" fill="#949BA4" font-size="10" '
            f'text-anchor="middle" font-family="Inter,system-ui,sans-serif">L{idx + 1}</text>'
        )

    # Polyline + filled area
    points: List[Tuple[float, float]] = []
    for idx, val in enumerate(values):
        x = pad_l + (plot_w * idx / max(1, n - 1))
        y = pad_t + plot_h * (1.0 - (val / max_val))
        points.append((x, y))

    line_d = " ".join(
        f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(points)
    )
    baseline_y = pad_t + plot_h
    area_d = f"{line_d} L{points[-1][0]:.1f},{baseline_y:.1f} L{points[0][0]:.1f},{baseline_y:.1f} Z"

    # Highlight milestone dots (L5, L10, L25, L50 if in range)
    dots: List[str] = []
    for m_lvl in (5, 10, 25, 50):
        idx = m_lvl - 1
        if 0 <= idx < len(points):
            px, py = points[idx]
            dots.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="{stroke_color}" '
                f'stroke="#1E1F22" stroke-width="1.5"/>'
            )

    return (
        f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" xmlns="http://www.w3.org/2000/svg">'
        f"<defs>"
        f'<linearGradient id="{grad_id}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="{stroke_color}" stop-opacity="0.38"/>'
        f'<stop offset="100%" stop-color="{stroke_color}" stop-opacity="0.02"/>'
        f"</linearGradient>"
        f"</defs>"
        f"{''.join(grid_lines)}"
        f"{''.join(x_ticks)}"
        f'<path d="{area_d}" fill="url(#{grad_id})"/>'
        f'<path d="{line_d}" fill="none" stroke="{stroke_color}" stroke-width="2.5" '
        f'stroke-linecap="round" stroke-linejoin="round"/>'
        f"{''.join(dots)}"
        f"</svg>"
    )


def build_curve_preview_html(
    curve_config: Optional[Dict[str, Any]],
    *,
    title: str = "XP Curve Preview",
    curve_label: str = "Quadratic",
    per_level_label: str = "XP per Level",
    cumulative_label: str = "Total Cumulative XP",
    milestones_label: str = "Milestones",
    max_level_label: str = "No Cap",
    accent_color: str = "#5865F2",
    preview_levels: int = 50,
) -> str:
    """Render the HTML document for the XP curve preview card."""
    cfg = normalize_curve_config(curve_config)
    max_lvl = int(cfg["max_level"])
    levels_to_plot = min(preview_levels, max_lvl) if max_lvl > 0 else preview_levels
    levels_to_plot = max(5, min(100, levels_to_plot))

    per_level_vals = [xp_for_level(lvl, cfg) for lvl in range(levels_to_plot)]
    cumulative_vals: List[int] = []
    running = 0
    for v in per_level_vals:
        running += v
        cumulative_vals.append(running)

    svg_per_level = _build_svg_chart(
        per_level_vals, stroke_color=accent_color, grad_id="perLevelGrad"
    )
    svg_cumulative = _build_svg_chart(
        cumulative_vals, stroke_color="#57F287", grad_id="cumGrad"
    )

    milestone_levels = [1, 5, 10, 25, 50]
    if max_lvl > 0:
        milestone_levels = [m for m in milestone_levels if m <= max_lvl]
        if max_lvl not in milestone_levels:
            milestone_levels.append(max_lvl)
        milestone_levels = sorted(set(milestone_levels))[:5]

    milestones = [
        {
            "level": m,
            "step_xp": _fmt_compact(xp_for_level(m - 1, cfg)),
            "total_xp": _fmt_compact(total_xp_for_level(m, cfg)),
        }
        for m in milestone_levels
    ]

    formula_str = format_curve_formula(cfg)

    try:
        from jinja2 import Environment, FileSystemLoader

        env = Environment(loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=True)
        tpl = env.get_template("leveling_curve_preview.html")
        return tpl.render(
            title=title,
            curve_label=curve_label,
            formula=formula_str,
            per_level_label=per_level_label,
            cumulative_label=cumulative_label,
            milestones_label=milestones_label,
            max_level_label=max_level_label,
            accent_color=accent_color,
            svg_per_level=svg_per_level,
            svg_cumulative=svg_cumulative,
            milestones=milestones,
        )
    except Exception:
        # Pure-Python fallback HTML if Jinja2 isn't installed in offline tests
        m_html = "".join(
            f"<div class='ms'><span class='ml'>Lvl {m['level']}</span>"
            f"<span class='mv'>{m['total_xp']} XP</span></div>"
            for m in milestones
        )
        return (
            f"<!doctype html><html><body style='background:#1e1f22;color:#f2f3f5;font-family:sans-serif;'>"
            f"<div class='curve-card'><h1>{html_lib.escape(title)} ({html_lib.escape(curve_label)})</h1>"
            f"<p>{html_lib.escape(formula_str)}</p>"
            f"<div>{svg_per_level}{svg_cumulative}</div><div>{m_html}</div></div></body></html>"
        )


async def render_curve_preview_png(
    curve_config: Optional[Dict[str, Any]],
    *,
    title: str = "XP Curve Preview",
    curve_label: str = "Quadratic",
    per_level_label: str = "XP per Level",
    cumulative_label: str = "Total Cumulative XP",
    milestones_label: str = "Milestones",
    max_level_label: str = "No Cap",
    accent_color: str = "#5865F2",
    preview_levels: int = 50,
) -> bytes:
    """Render the XP curve preview card to PNG bytes using `image_renderer.html_to_png`."""
    from image_renderer import html_to_png

    html_doc = build_curve_preview_html(
        curve_config,
        title=title,
        curve_label=curve_label,
        per_level_label=per_level_label,
        cumulative_label=cumulative_label,
        milestones_label=milestones_label,
        max_level_label=max_level_label,
        accent_color=accent_color,
        preview_levels=preview_levels,
    )
    return await html_to_png(
        html_doc,
        width=900,
        height=540,
        wait_for="load",
        selector=".curve-card",
        scale=2.0,
    )
