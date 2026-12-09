"""Subtle full-canvas background ASCII atmosphere composited behind RichLog content."""

from __future__ import annotations

import math

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.strip import Strip
from textual.timer import Timer
from textual.widgets import RichLog

from agwrap.session import ACTIVE_STATES, AgentState

_DISSOLVE_DOWNGRADE = {
    "█": "▓",
    "▓": "▒",
    "▒": "░",
    "░": "·",
    "═": "─",
    "─": "~",
    "≈": "~",
    "∼": "·",
    "~": "·",
    "◈": "◎",
    "◎": "○",
    "○": "∘",
    "∘": "·",
    "✦": "·",
    "◆": "◇",
    "◇": "·",
    "│": "┆",
    "┆": "·",
    "▌": "▎",
    "▎": "·",
    "⟨": "·",
    "⟩": "·",
    "▪": "·",
}

# Cached discreet low-contrast styles on #09090b
_ST_THINK_0 = Style(color="#1f1f24")
_ST_THINK_1 = Style(color="#2c2c33")
_ST_THINK_2 = Style(color="#3a3a44")
_ST_THINK_3 = Style(color="#4e4e5c")

_ST_RESP_0 = Style(color="#1d1d22")
_ST_RESP_1 = Style(color="#27272e")
_ST_RESP_2 = Style(color="#34343d")
_ST_RESP_3 = Style(color="#474752")

_ST_WRITE_DIM = Style(color="#232329")
_ST_WRITE_MID = Style(color="#32323a")
_ST_WRITE_BEAM = Style(color="#2c6646")
_ST_WRITE_HALO = Style(color="#1f4731")

_ST_PERM_0 = Style(color="#2a2a30")
_ST_PERM_1 = Style(color="#3b2e16")
_ST_PERM_2 = Style(color="#664c1d")

_ST_FADE = Style(color="#1a1a1f")


def _dither_noise(x: int, y: int, tick: int) -> float:
    val = ((x * 73856093) ^ (y * 19349663) ^ (tick * 83492791)) & 0xFFFF
    return val / 65535.0


def _dissolve_cell(
    ch: str,
    style: Style | None,
    x: int,
    y: int,
    tick: int,
    dist: float,
    dissolve: float,
) -> tuple[str, Style | None]:
    if dissolve <= 0.0 or ch == " ":
        return ch, style
    edge_bias = (1.0 - min(1.0, dist / 1.45)) * 0.35
    threshold = dissolve * 1.18 - edge_bias + _dither_noise(x, y, tick) * 0.25
    if threshold > 0.84:
        return " ", None
    if threshold > 0.48:
        return _DISSOLVE_DOWNGRADE.get(ch, "·"), _ST_FADE
    if threshold > 0.28:
        return _DISSOLVE_DOWNGRADE.get(ch, ch), style
    return ch, style


def render_ascii_cells(
    state: AgentState,
    y: int,
    width: int,
    height: int,
    tick: int,
    dissolve: float = 0.0,
) -> list[tuple[str, Style | None]]:
    """Compute discreet ambient ASCII cells for one viewport row."""
    w = max(1, width)
    h = max(3, height)
    if dissolve >= 1.0 or state not in ACTIVE_STATES:
        return [(" ", None)] * w

    mid_y = h / 2.0
    mid_x = w / 2.0
    ny = (y - mid_y) / max(1.0, mid_y)
    row: list[tuple[str, Style | None]] = []

    if state == AgentState.THINKING:
        # Sparse drifting neural constellation
        for x in range(w):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            wave = (
                math.sin(x * 0.21 - tick * 0.26 + math.cos(y * 1.1))
                + math.cos(y * 0.85 + tick * 0.18 - x * 0.07)
            ) * 0.5
            if wave > 0.80:
                ch, st = "◎", _ST_THINK_3
            elif wave > 0.58:
                ch, st = "○", _ST_THINK_2
            elif wave > 0.34:
                ch, st = "∘", _ST_THINK_1
            elif wave > 0.06 and ((x + y) % 2 == 0):
                ch, st = "·", _ST_THINK_0
            else:
                ch, st = " ", None
            row.append(_dissolve_cell(ch, st, x, y, tick, dist, dissolve))
        return row

    if state == AgentState.RESPONDING:
        # Gentle flowing horizontal silk ribbons
        amp1 = max(1.2, h * 0.22)
        amp2 = max(1.0, h * 0.18)
        band1_y = h * 0.42
        band2_y = h * 0.68
        for x in range(w):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            r1 = math.sin(x * 0.13 - tick * 0.34) * amp1 + band1_y
            r2 = math.cos(x * 0.09 - tick * 0.22 + 1.4) * amp2 + band2_y
            d1 = abs(y - r1)
            d2 = abs(y - r2)
            if d1 < 0.42:
                ch, st = "≈", _ST_RESP_3
            elif d1 < 0.90:
                ch, st = "∼", _ST_RESP_2
            elif d2 < 0.55:
                ch, st = "~", _ST_RESP_1
            elif ((x + tick) % 9 == 0) and abs(y - mid_y) <= h * 0.35:
                ch, st = "·", _ST_RESP_0
            else:
                ch, st = " ", None
            row.append(_dissolve_cell(ch, st, x, y, tick, dist, dissolve))
        return row

    if state == AgentState.WRITING:
        # Subtle sweeping scanner beam across faint code glyphs
        beam_x = (tick * 3) % w
        glyphs = "░▒·▪░▒·▪"
        for x in range(w):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            dx = min(abs(x - beam_x), w - abs(x - beam_x))
            if dx <= 1 and (x + y) % 2 == 0:
                ch, st = "▒", _ST_WRITE_BEAM
            elif dx <= 3:
                ch, st = "░", _ST_WRITE_HALO
            elif dx <= 8 and ((x + y) % 2 == 0):
                seed = (x * 13 + y * 29 + (tick // 2) * 7) % len(glyphs)
                ch, st = glyphs[seed], _ST_WRITE_MID
            elif (x + y * 3 + tick) % 13 == 0:
                ch, st = "·", _ST_WRITE_DIM
            else:
                ch, st = " ", None
            row.append(_dissolve_cell(ch, st, x, y, tick, dist, dissolve))
        return row

    # PERMISSION: gentle concentric muted amber pulse
    for x in range(w):
        nx = (x - mid_x) / max(1.0, mid_x)
        dist = math.hypot(nx, ny * 1.35)
        pulse = math.sin(dist * 7.5 - tick * 0.45)
        if pulse > 0.78 and (x % 2 == 0):
            ch, st = "◇", _ST_PERM_2
        elif pulse > 0.44 and ((x + y) % 2 == 0):
            ch, st = "┆", _ST_PERM_1
        elif pulse > 0.08 and ((x + y) % 3 == 0):
            ch, st = "·", _ST_PERM_0
        else:
            ch, st = " ", None
        row.append(_dissolve_cell(ch, st, x, y, tick, dist, dissolve))
    return row


def render_ascii_frame(
    state: AgentState,
    width: int,
    height: int = 8,
    tick: int = 0,
    dissolve: float = 0.0,
) -> Text:
    """Render a multi-row ambient ASCII frame (for tests and previews)."""
    w = max(1, width)
    h = max(3, height)
    if dissolve >= 1.0 or state not in ACTIVE_STATES:
        return Text("")

    out = Text(no_wrap=True)
    for y in range(h):
        cells = render_ascii_cells(state, y=y, width=w, height=h, tick=tick, dissolve=dissolve)
        for ch, style in cells:
            if style is not None:
                out.append(ch, style=style)
            else:
                out.append(ch)
        if y < h - 1:
            out.append("\n")
    return out


class AtmosphericRichLog(RichLog):
    """RichLog rendering discreet animated ASCII art behind open background regions."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._bg_state: AgentState = AgentState.IDLE
        self._last_active_state: AgentState = AgentState.THINKING
        self._tick: int = 0
        self._dissolving: bool = False
        self._dissolve_progress: float = 0.0
        self._timer: Timer | None = None

    @property
    def is_animating(self) -> bool:
        return self._timer is not None

    @property
    def is_dissolving(self) -> bool:
        return self._dissolving

    def on_unmount(self) -> None:
        self._stop_timer()

    def _ensure_timer(self) -> None:
        if self._timer is None:
            self._timer = self.set_interval(0.08, self._advance_frame)

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def set_agent_state(
        self,
        state: AgentState,
        detail: str = "",
        instant: bool = False,
    ) -> None:
        del detail  # StatusBanner already displays text state cleanly; canvas stays unobtrusive.
        self._bg_state = state

        if state in ACTIVE_STATES:
            self._last_active_state = state
            self._dissolving = False
            self._dissolve_progress = 0.0
            self._ensure_timer()
            self.refresh()
            return

        if instant or (not self._dissolving and not self.is_animating):
            self._dissolving = False
            self._dissolve_progress = 0.0
            self._stop_timer()
            self.refresh()
            return

        if not self._dissolving:
            self._dissolving = True
            self._dissolve_progress = 0.10
            self._ensure_timer()
            self.refresh()

    def _advance_frame(self) -> None:
        self._tick += 1
        if self._dissolving:
            self._dissolve_progress += 0.11
            if self._dissolve_progress >= 1.0:
                self._dissolving = False
                self._dissolve_progress = 0.0
                self._stop_timer()
        self.refresh()

    def render_line(self, y: int) -> Strip:
        if self._bg_state not in ACTIVE_STATES and not self._dissolving:
            return super().render_line(y)

        scroll_x, scroll_y = self.scroll_offset
        region = self.scrollable_content_region
        width = region.width
        height = max(5, region.height)
        if width <= 0:
            return super().render_line(y)

        fg = self._render_line(scroll_y + y, scroll_x, width).adjust_cell_length(width)
        base_bg = self.rich_style.bgcolor

        fg_cells: list[tuple[int, str, Style | None, int]] = []
        col = 0
        first_fg: int | None = None
        last_fg: int | None = None

        for seg in fg:
            seg_style = seg.style
            has_custom_bg = (
                seg_style is not None
                and seg_style.bgcolor is not None
                and seg_style.bgcolor != base_bg
            )
            for ch in seg.text:
                cw = cell_len(ch)
                fg_cells.append((col, ch, seg_style, cw))
                if ch != " " or has_custom_bg:
                    if first_fg is None:
                        first_fg = col
                    last_fg = col + max(1, cw) - 1
                col += cw

        if first_fg is not None and last_fg is not None:
            quiet_start = max(0, first_fg - 2)
            quiet_end = min(width - 1, last_fg + 2)
        else:
            quiet_start = width
            quiet_end = -1

        render_state = self._last_active_state if self._dissolving else self._bg_state
        bg_cells = render_ascii_cells(
            state=render_state,
            y=y,
            width=width,
            height=height,
            tick=self._tick,
            dissolve=self._dissolve_progress if self._dissolving else 0.0,
        )

        out: list[Segment] = []
        for c_idx, ch, seg_style, cw in fg_cells:
            if ch == " " and cw == 1 and (c_idx < quiet_start or c_idx > quiet_end):
                bg_ch, bg_style = bg_cells[c_idx]
                if bg_ch != " ":
                    out.append(Segment(bg_ch, bg_style))
                else:
                    out.append(Segment(" ", seg_style))
            else:
                out.append(Segment(ch, seg_style))

        return Strip(out, width).simplify().apply_style(self.rich_style)
