"""Full-screen generative violet ASCII screensaver scenes (terminal-transparent)."""

from __future__ import annotations

import math
from datetime import datetime

from rich.style import Style
from rich.text import Text

SCREENSAVER_SCENES: tuple[str, ...] = (
    "orbit",
    "aurora",
    "constellation",
    "rain",
    "helix",
    "pulse",
    "horizon",
    "vortex",
)
SCENE_LABELS: dict[str, str] = {
    "orbit": "Singularity Orbit",
    "aurora": "Violet Aurora",
    "constellation": "Neural Constellation",
    "rain": "Quantum Rain",
    "helix": "Double Helix",
    "pulse": "Sonar Pulse",
    "horizon": "Synth Horizon",
    "vortex": "Spiral Galaxy",
}

# Pure foreground styles — zero opaque bgcolor so terminal background shines through
_ST_V0 = Style(color="#4c3f78", dim=True)
_ST_V1 = Style(color="#6d56b0", dim=True)
_ST_V2 = Style(color="#7c3aed")
_ST_V3 = Style(color="#a78bfa")
_ST_V4 = Style(color="#c4b5fd", bold=True)
_ST_V5 = Style(color="#f5f3ff", bold=True)
_ST_EMERALD_WHISPER = Style(color="#4ade80", dim=True)
_ST_STAR_DIM = Style(color="#3f3f46", dim=True)
_ST_STAR_MID = Style(color="#6d56b0", dim=True)

_ST_HUD_ICON = Style(color="#a78bfa", bold=True)
_ST_HUD_TITLE = Style(color="#f4f4f5", bold=True)
_ST_HUD_SEP = Style(color="#52525b")
_ST_HUD_CLOCK = Style(color="#e4e4e7")
_ST_HUD_SCENE = Style(color="#a1a1aa")
_ST_HUD_HINT = Style(color="#71717a", dim=True)


def _hash01(a: int, b: int, seed: int = 0) -> float:
    n = ((a * 73856093) ^ (b * 19349663) ^ (seed * 83492791)) & 0xFFFF
    return n / 65535.0


def _put_cell(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    x: int,
    y: int,
    ch: str,
    st: Style | None,
) -> None:
    if 0 <= x < w and 0 <= y < h:
        grid[y][x] = (ch, st)


def _render_orbit(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    # Twinkling sparse deep-space stars
    for y in range(h):
        for x in range(0, w, 3):
            if _hash01(x, y, 17) > 0.968:
                tw = math.sin(tick * 0.22 + x * 0.4 + y * 0.7)
                if tw > 0.45:
                    _put_cell(grid, w, h, x, y, "·" if tw < 0.8 else "⋅", _ST_STAR_MID if tw > 0.75 else _ST_STAR_DIM)

    # 3D-projected rotating orbital torus knot
    zbuf = [[-999.0] * w for _ in range(h)]
    cx = w / 2.0
    cy = h / 2.0
    scale_y = max(4.0, h * 0.36)
    scale_x = scale_y * 2.15  # Terminal characters are roughly 2:1 tall

    ax = tick * 0.045
    ay = tick * 0.072
    az = tick * 0.025
    cos_x, sin_x = math.cos(ax), math.sin(ax)
    cos_y, sin_y = math.cos(ay), math.sin(ay)
    cos_z, sin_z = math.cos(az), math.sin(az)

    major_r = 1.65
    minor_r = 0.56
    u_steps = 88
    v_steps = 22
    for ui in range(u_steps):
        u = (ui / u_steps) * math.tau
        cu, su = math.cos(u), math.sin(u)
        twist = u * 2.0 + tick * 0.06
        for vi in range(v_steps):
            v = (vi / v_steps) * math.tau
            cv, sv = math.cos(v + twist), math.sin(v + twist)
            ring = major_r + minor_r * cv
            x0 = ring * cu
            y0 = ring * su
            z0 = minor_r * sv

            # Rotate X, Y, Z
            y1 = y0 * cos_x - z0 * sin_x
            z1 = y0 * sin_x + z0 * cos_x
            x2 = x0 * cos_y + z1 * sin_y
            z2 = -x0 * sin_y + z1 * cos_y
            x3 = x2 * cos_z - y1 * sin_z
            y3 = x2 * sin_z + y1 * cos_z

            depth = 4.2 + z2
            if depth <= 0.3:
                continue
            ooz = 1.0 / depth
            px = int(round(cx + x3 * scale_x * ooz * 2.0))
            py = int(round(cy + y3 * scale_y * ooz * 2.0))
            if 0 <= px < w and 0 <= py < h and ooz > zbuf[py][px]:
                zbuf[py][px] = ooz
                lum = (ooz - 0.16) / 0.24
                if lum > 0.86:
                    ch, st = "◈", _ST_V5
                elif lum > 0.70:
                    ch, st = "✦", _ST_V4
                elif lum > 0.55:
                    ch, st = "✧", _ST_V3
                elif lum > 0.40:
                    ch, st = "◎", _ST_V3
                elif lum > 0.26:
                    ch, st = "○", _ST_V2
                elif lum > 0.12:
                    ch, st = "∘", _ST_V1
                else:
                    ch, st = "·", _ST_V0
                grid[py][px] = (ch, st)


def _render_aurora(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    t = tick * 0.16
    mid_y = h * 0.46
    for y in range(h):
        for x in range(w):
            nx = x / max(1.0, w - 1)
            # Four layered silk ribbons with interference crests
            w1 = mid_y + math.sin(nx * 5.2 + t * 0.9) * (h * 0.18) + math.cos(nx * 2.4 - t * 0.5) * (h * 0.09)
            w2 = mid_y - h * 0.10 + math.cos(nx * 6.8 - t * 0.75) * (h * 0.14)
            w3 = mid_y + h * 0.12 + math.sin(nx * 4.1 + t * 1.1 + 1.3) * (h * 0.13)
            d = min(abs(y - w1), abs(y - w2) * 1.15, abs(y - w3) * 1.2)

            if d < 0.48:
                shimmer = math.sin(nx * 14.0 - t * 2.1 + y * 0.5)
                if shimmer > 0.80 and x % 3 == 0:
                    _put_cell(grid, w, h, x, y, "✦", _ST_V5)
                elif shimmer > 0.35:
                    _put_cell(grid, w, h, x, y, "∿", _ST_V4)
                else:
                    _put_cell(grid, w, h, x, y, "~", _ST_V3)
            elif d < 1.35:
                crest = math.cos(nx * 9.5 + t * 1.4)
                if d < 0.9 and crest > 0.86 and x % 4 == 0:
                    _put_cell(grid, w, h, x, y, "─", _ST_EMERALD_WHISPER)
                else:
                    _put_cell(grid, w, h, x, y, "─" if x % 2 == 0 else "∙", _ST_V2 if d < 0.95 else _ST_V1)
            elif d < 2.6 and (x + y) % 2 == 0:
                _put_cell(grid, w, h, x, y, "·", _ST_V0)


def _draw_bresenham(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    st: Style,
) -> None:
    dx = abs(x1 - x0)
    dy = abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx - dy
    if dx > dy * 2.2:
        glyph = "─"
    elif dy > dx * 1.6:
        glyph = "│"
    elif (sx > 0 and sy > 0) or (sx < 0 and sy < 0):
        glyph = "\\"
    else:
        glyph = "/"

    x, y = x0, y0
    steps = 0
    max_steps = dx + dy + 2
    while steps < max_steps:
        if 0 <= x < w and 0 <= y < h and (x, y) not in ((x0, y0), (x1, y1)):
            if steps % 2 == 0:
                grid[y][x] = (glyph if steps % 4 == 0 else "·", st)
        if x == x1 and y == y1:
            break
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            x += sx
        if e2 < dx:
            err += dx
            y += sy
        steps += 1


def _render_constellation(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    # Subtle static backdrop dust
    for y in range(h):
        for x in range(0, w, 4):
            if _hash01(x, y, 42) > 0.965:
                _put_cell(grid, w, h, x, y, "⋅", _ST_STAR_DIM)

    t = tick * 0.042
    node_count = 14
    nodes: list[tuple[int, int, float, float]] = []
    for i in range(node_count):
        fx = 1.0 + (i % 4) * 0.31
        fy = 1.1 + (i % 3) * 0.37
        px = 0.5 + 0.42 * math.sin(t * fx + i * 1.7)
        py = 0.48 + 0.38 * math.cos(t * fy + i * 2.3)
        nx = max(2, min(w - 3, int(round(px * (w - 1)))))
        ny = max(1, min(h - 4 if h >= 8 else h - 1, int(round(py * (h - 1)))))
        nodes.append((nx, ny, px, py))

    # Connect nearby nodes with hairline Bresenham rays
    for i in range(node_count):
        x0, y0, px0, py0 = nodes[i]
        for j in range(i + 1, node_count):
            x1, y1, px1, py1 = nodes[j]
            dist = math.hypot(px1 - px0, (py1 - py0) * 1.15)
            if dist < 0.36:
                _draw_bresenham(grid, w, h, x0, y0, x1, y1, _ST_V1 if dist < 0.24 else _ST_V0)

    # Render glowing nodes cleanly over connecting rays
    for idx, (nx, ny, _, _) in enumerate(nodes):
        pulse = math.sin(tick * 0.25 + idx)
        if idx % 4 == 0 or pulse > 0.7:
            _put_cell(grid, w, h, nx, ny, "◈", _ST_V5)
        elif pulse > 0.0:
            _put_cell(grid, w, h, nx, ny, "✦", _ST_V4)
        else:
            _put_cell(grid, w, h, nx, ny, "○", _ST_V3)


def _render_rain(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    span = h + 14
    for x in range(1, w, 3):
        speed = 0.55 + _hash01(x, 1, 91) * 0.95
        offset = _hash01(x, 2, 91) * span
        trail_len = 6 + int(_hash01(x, 3, 91) * 7)
        head_y = int((tick * speed + offset) % span)
        for y in range(h):
            dist = head_y - y
            if dist == 0:
                ch = "◈" if x % 6 == 1 else "✦"
                _put_cell(grid, w, h, x, y, ch, _ST_V5)
            elif 1 <= dist <= trail_len:
                frac = dist / trail_len
                if frac < 0.25:
                    _put_cell(grid, w, h, x, y, "│", _ST_V4)
                elif frac < 0.52:
                    _put_cell(grid, w, h, x, y, "┆", _ST_V3)
                elif frac < 0.78:
                    _put_cell(grid, w, h, x, y, "╵", _ST_V1)
                else:
                    _put_cell(grid, w, h, x, y, "·", _ST_V0)


def _render_helix(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    mid_y = h / 2.0
    amp = max(2.5, h * 0.30)
    t = tick * 0.16
    for x in range(w):
        phase = x * 0.20 - t
        s = math.sin(phase)
        c = math.cos(phase)
        y_a = int(round(mid_y + s * amp))
        y_b = int(round(mid_y - s * amp))

        # Connecting base-pair rungs every 4 columns
        if x % 4 == 0 and y_a != y_b:
            lo, hi = min(y_a, y_b), max(y_a, y_b)
            rung_st = _ST_V2 if abs(c) < 0.45 else _ST_V0
            for y in range(lo + 1, hi):
                _put_cell(grid, w, h, x, y, "│" if y % 2 == 0 else "┆", rung_st)

        # Strand A (front when c >= 0)
        if c > 0.55:
            ch_a, st_a = "◈", _ST_V5
        elif c > 0.0:
            ch_a, st_a = "✦", _ST_V4
        elif c > -0.55:
            ch_a, st_a = "○", _ST_V2
        else:
            ch_a, st_a = "·", _ST_V0

        # Strand B (opposite phase)
        if -c > 0.55:
            ch_b, st_b = "◈", _ST_V5
        elif -c > 0.0:
            ch_b, st_b = "✦", _ST_V4
        elif -c > -0.55:
            ch_b, st_b = "○", _ST_V2
        else:
            ch_b, st_b = "·", _ST_V0

        if c >= 0:
            _put_cell(grid, w, h, x, y_b, ch_b, st_b)
            _put_cell(grid, w, h, x, y_a, ch_a, st_a)
        else:
            _put_cell(grid, w, h, x, y_a, ch_a, st_a)
            _put_cell(grid, w, h, x, y_b, ch_b, st_b)


def _render_pulse(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    cx = w / 2.0
    cy = h / 2.0
    aspect = 2.1
    max_r = math.hypot(cx / aspect, cy) + 4.0
    sweep = (tick * 0.14) % math.tau
    ring_count = 4
    t = tick * 0.42

    for y in range(h):
        dy = y - cy
        for x in range(w):
            dx = (x - cx) / aspect
            dist = math.hypot(dx, dy)
            if dist < 0.7:
                _put_cell(grid, w, h, x, y, "◈", _ST_V5)
                continue

            ang = math.atan2(dy, dx)
            delta_ang = (ang - sweep) % math.tau
            in_sweep = delta_ang < 0.24

            best_d = 99.0
            for k in range(ring_count):
                r = (t + k * (max_r / ring_count)) % max_r
                diff = abs(dist - r)
                if diff < best_d:
                    best_d = diff

            if best_d < 0.48:
                if in_sweep:
                    _put_cell(grid, w, h, x, y, "◈", _ST_V5)
                else:
                    _put_cell(grid, w, h, x, y, "◎" if (x + y) % 2 == 0 else "◌", _ST_V4)
            elif best_d < 1.05:
                _put_cell(grid, w, h, x, y, "∘" if in_sweep else "·", _ST_V3 if in_sweep else _ST_V1)
            elif in_sweep and dist < max_r * 0.78 and (x + y) % 2 == 0:
                _put_cell(grid, w, h, x, y, "·", _ST_V2 if delta_ang < 0.09 else _ST_V0)


def _render_horizon(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    horizon_y = max(3, int(h * 0.38))
    # Starry upper sky with twin orbiting moons/nodes
    for y in range(horizon_y):
        for x in range(0, w, 3):
            if _hash01(x, y, 73) > 0.962:
                tw = math.sin(tick * 0.19 + x * 0.3 + y)
                if tw > 0.35:
                    _put_cell(grid, w, h, x, y, "✦" if tw > 0.85 else "·", _ST_V3 if tw > 0.85 else _ST_STAR_DIM)

    cx = w / 2.0
    # Horizon glow seam
    for x in range(w):
        if x % 6 == 0:
            _put_cell(grid, w, h, x, horizon_y, "✦", _ST_V4)
        else:
            _put_cell(grid, w, h, x, horizon_y, "─", _ST_V3)

    # Scrolling perspective wireframe floor
    scroll = (tick * 0.11) % 1.0
    span_y = max(2, h - horizon_y - 1)
    row_phases = [((i + scroll) / 7.0) ** 1.85 for i in range(7)]
    grid_ys = {
        horizon_y + 1 + int(round(p * (span_y - 1)))
        for p in row_phases
        if horizon_y + 1 + int(round(p * (span_y - 1))) < h
    }

    for y in range(horizon_y + 1, h):
        depth = (y - horizon_y) / float(span_y)
        st = _ST_V4 if depth > 0.72 else (_ST_V3 if depth > 0.42 else (_ST_V2 if depth > 0.2 else _ST_V1))
        if y in grid_ys:
            for x in range(w):
                _put_cell(grid, w, h, x, y, "─", st)
        # Converging perspective meridians
        for k in range(-6, 7):
            mx = int(round(cx + k * (w * 0.045) * (0.18 + depth * 1.85)))
            if 0 <= mx < w:
                if k == 0:
                    ch = "│"
                elif k < 0:
                    ch = "/"
                else:
                    ch = "\\"
                _put_cell(grid, w, h, mx, y, "+" if y in grid_ys else ch, _ST_V5 if y in grid_ys and depth > 0.65 else st)


def _render_vortex(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    tick: float,
) -> None:
    cx = w / 2.0
    cy = h / 2.0
    aspect = 2.15
    arms = 3
    rot = tick * 0.085
    steps = 76
    for y in range(h):
        for x in range(0, w, 4):
            if _hash01(x, y, 53) > 0.972:
                _put_cell(grid, w, h, x, y, "⋅", _ST_STAR_DIM)

    max_rad = min(cx / aspect, cy) * 0.95
    for arm in range(arms):
        base_ang = (arm / arms) * math.tau + rot
        for s in range(1, steps):
            frac = s / float(steps)
            rad = frac * max_rad
            ang = base_ang + frac * 3.8
            px = int(round(cx + math.cos(ang) * rad * aspect))
            py = int(round(cy + math.sin(ang) * rad))
            if s < 5:
                ch, st = "◈", _ST_V5
            elif frac < 0.35:
                ch, st = "✦" if s % 2 == 0 else "✧", _ST_V4
            elif frac < 0.7:
                ch, st = "∘" if s % 2 == 0 else "·", _ST_V3
            else:
                ch, st = "·", _ST_V1 if s % 2 == 0 else _ST_V0
            _put_cell(grid, w, h, px, py, ch, st)
    _put_cell(grid, w, h, int(round(cx)), int(round(cy)), "◈", _ST_V5)


def _overlay_centered_segments(
    grid: list[list[tuple[str, Style | None]]],
    w: int,
    h: int,
    y: int,
    parts: list[tuple[str, Style | None]],
) -> None:
    if not (0 <= y < h) or w < 10:
        return
    plain = "".join(txt for txt, _ in parts)
    if len(plain) > w - 4:
        clipped = plain[: max(1, w - 5)] + "…"
        parts = [(clipped, parts[-1][1] if parts else _ST_HUD_HINT)]
        total_len = len(clipped)
    else:
        total_len = len(plain)

    start_x = max(0, (w - total_len) // 2)
    # Clear 2 padding cells around the floating text for razor-sharp legibility
    for px in range(max(0, start_x - 2), min(w, start_x + total_len + 2)):
        grid[y][px] = (" ", None)

    cx = start_x
    for txt, st in parts:
        for ch in txt:
            if cx >= w:
                break
            grid[y][cx] = (ch, st)
            cx += 1


def render_screensaver_frame(
    scene: str,
    width: int,
    height: int,
    tick: float,
    *,
    clock_str: str = "",
) -> Text:
    """Render a full-viewport generative ASCII screensaver frame with zero opaque backgrounds."""
    w = max(16, int(width))
    h = max(6, int(height))
    chosen = scene if scene in SCREENSAVER_SCENES else SCREENSAVER_SCENES[0]
    grid: list[list[tuple[str, Style | None]]] = [[(" ", None)] * w for _ in range(h)]

    if chosen == "aurora":
        _render_aurora(grid, w, h, tick)
    elif chosen == "constellation":
        _render_constellation(grid, w, h, tick)
    elif chosen == "rain":
        _render_rain(grid, w, h, tick)
    elif chosen == "helix":
        _render_helix(grid, w, h, tick)
    elif chosen == "pulse":
        _render_pulse(grid, w, h, tick)
    elif chosen == "horizon":
        _render_horizon(grid, w, h, tick)
    elif chosen == "vortex":
        _render_vortex(grid, w, h, tick)
    else:
        _render_orbit(grid, w, h, tick)

    if h >= 8:
        clock = clock_str or datetime.now().strftime("%H:%M")
        scene_idx = SCREENSAVER_SCENES.index(chosen) + 1
        label = f"{SCENE_LABELS.get(chosen, chosen)} ({scene_idx}/{len(SCREENSAVER_SCENES)})"
        _overlay_centered_segments(
            grid,
            w,
            h,
            h - 3,
            [
                ("◈ ", _ST_HUD_ICON),
                ("agwrap", _ST_HUD_TITLE),
                ("  ·  ", _ST_HUD_SEP),
                (clock, _ST_HUD_CLOCK),
                ("  ·  ", _ST_HUD_SEP),
                (label, _ST_HUD_SCENE),
            ],
        )
        _overlay_centered_segments(
            grid,
            w,
            h,
            h - 2,
            [("Espace scène · d désactiver · touche pour reprendre", _ST_HUD_HINT)],
        )

    out = Text(no_wrap=True)
    for y in range(h):
        for ch, st in grid[y]:
            if st is not None:
                out.append(ch, style=st)
            else:
                out.append(ch)
        if y < h - 1:
            out.append("\n")
    return out
