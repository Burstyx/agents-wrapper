"""Subtle full-canvas background ASCII atmosphere composited behind RichLog content."""

from __future__ import annotations

import math
import re
from functools import lru_cache

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.message import Message
from textual.selection import Selection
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
    "─": "╶",
    "╶": "·",
    "╴": "·",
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
    "┼": "╵",
    "╵": "·",
    "╷": "·",
    "›": "·",
    "»": "›",
    "∙": "·",
    "⋅": "·",
    "▌": "▎",
    "▎": "·",
    "⟨": "·",
    "⟩": "·",
    "▪": "·",
}

# Discreet terminal-adaptive ambient styles (legible on any user background)
_ST_THINK_0 = Style(color="#4c3f78", dim=True)
_ST_THINK_1 = Style(color="#6d56b0", dim=True)
_ST_THINK_2 = Style(color="#7c3aed", dim=True)
_ST_THINK_3 = Style(color="#a78bfa", dim=True)

_ST_RESP_0 = Style(color="#52525b", dim=True)
_ST_RESP_1 = Style(color="#6d56b0", dim=True)
_ST_RESP_2 = Style(color="#7c6ca8", dim=True)
_ST_RESP_3 = Style(color="#a78bfa", dim=True)

_ST_WRITE_DIM = Style(color="#52525b", dim=True)
_ST_WRITE_MID = Style(color="#2c6646", dim=True)
_ST_WRITE_BEAM = Style(color="#4ade80", dim=True)
_ST_WRITE_HALO = Style(color="#4ade80")

_ST_EXEC_0 = Style(color="#52525b", dim=True)
_ST_EXEC_1 = Style(color="#7c6ca8", dim=True)
_ST_EXEC_2 = Style(color="#c4b5fd", dim=True)

_ST_PERM_0 = Style(color="#52525b", dim=True)
_ST_PERM_1 = Style(color="#664c1d")
_ST_PERM_2 = Style(color="#fbbf24", dim=True)

_ST_FADE = Style(color="#52525b", dim=True)


def _smoothstep(t: float) -> float:
    clamped = max(0.0, min(1.0, t))
    return clamped * clamped * (3.0 - 2.0 * clamped)


@lru_cache(maxsize=256)
def _dim_style(style: Style | None, level: int) -> Style | None:
    if style is None or level <= 0:
        return None
    if level <= 5:
        return Style(color=style.color, dim=True)
    return style


def _dither_noise(x: int, y: int, tick: float | int) -> float:
    t = int(tick)
    val = ((x * 73856093) ^ (y * 19349663) ^ (t * 83492791)) & 0xFFFF
    return val / 65535.0


def _dissolve_cell(
    ch: str,
    style: Style | None,
    x: int,
    y: int,
    tick: float | int,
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


def _apply_intensity(
    ch: str,
    style: Style | None,
    x: int,
    y: int,
    dist: float,
    intensity: float,
) -> tuple[str, Style | None]:
    if ch == " " or intensity <= 0.0:
        return " ", None
    if intensity >= 0.999:
        return ch, style
    e = _smoothstep(intensity)
    edge_bias = (1.0 - min(1.0, dist / 1.45)) * 0.22
    noise = _dither_noise(x, y, 0) * 0.26
    local_alpha = max(0.0, min(1.0, e * 1.30 + edge_bias - noise))
    if local_alpha <= 0.05:
        return " ", None
    level = max(1, min(10, int(round(local_alpha * 10))))
    out_ch = _DISSOLVE_DOWNGRADE.get(ch, "·") if local_alpha < 0.45 else ch
    return out_ch, _dim_style(style, level)


def render_ascii_cells(
    state: AgentState,
    y: int,
    width: int,
    height: int,
    tick: float,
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
    itick = int(tick)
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
            row.append(_dissolve_cell(ch, st, x, y, itick, dist, dissolve))
        return row

    if state == AgentState.RESPONDING:
        # Sleek sparse horizontal micro-streams (hairlines & luminous dots)
        is_lane = (y % 3) == 1
        lane_speed = 1.65 + (y % 2) * 0.55
        lane_offset = y * 7.3
        for x in range(w):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            if is_lane:
                phase = math.sin(x * 0.14 - tick * 0.28 + lane_offset)
                drift = (x - tick * lane_speed + lane_offset) % 18.0
                if phase > 0.72 and drift < 2.2:
                    ch, st = "─", _ST_RESP_3
                elif phase > 0.42 and drift < 4.5:
                    ch, st = "╶" if drift < 2.0 else "╴", _ST_RESP_2
                elif phase > 0.15 and ((x + y) % 2 == 0):
                    ch, st = "∙", _ST_RESP_1
                elif (x + y * 5) % 17 == 0:
                    ch, st = "·", _ST_RESP_0
                else:
                    ch, st = " ", None
            elif ((x + itick // 2) % 19 == 0) and ((x + y) % 3 == 0):
                ch, st = "·", _ST_RESP_0
            else:
                ch, st = " ", None
            row.append(_dissolve_cell(ch, st, x, y, itick, dist, dissolve))
        return row

    if state == AgentState.WRITING:
        # Precision architectural drafting lattice (zero heavy blocks)
        diag = tick * 1.9
        for x in range(w):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            shimmer = math.sin((x * 0.19 + y * 0.45) - diag * 0.22)
            node = (x % 6 == 0) and (y % 3 == 1)
            if node and shimmer > 0.78:
                ch, st = "✦", _ST_WRITE_HALO
            elif node and shimmer > 0.30:
                ch, st = "┼", _ST_WRITE_BEAM
            elif shimmer > 0.84 and ((x + y) % 2 == 0):
                ch, st = "╵" if (x % 2 == 0) else "╷", _ST_WRITE_MID
            elif ((x % 3 == 0) and (y % 2 == 0)) and shimmer > 0.48:
                ch, st = "·", _ST_WRITE_DIM
            else:
                ch, st = " ", None
            row.append(_dissolve_cell(ch, st, x, y, itick, dist, dissolve))
        return row

    if state == AgentState.EXECUTING:
        # Kinetic sparse command chevrons drifting diagonally
        flow = tick * 2.1
        for x in range(w):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            lane = (x - y * 3 - flow) % 20.0
            pulse = math.cos(x * 0.12 - tick * 0.24 + y * 0.5)
            if (y % 2 == 0) and lane < 1.3 and pulse > 0.35:
                ch, st = "»" if pulse > 0.75 else "›", _ST_EXEC_2
            elif (y % 2 == 0) and lane < 3.5 and pulse > 0.05:
                ch, st = "›", _ST_EXEC_1
            elif ((x + y * 4) % 14 == 0) and pulse > 0.15:
                ch, st = "⋅", _ST_EXEC_0
            else:
                ch, st = " ", None
            row.append(_dissolve_cell(ch, st, x, y, itick, dist, dissolve))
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
        row.append(_dissolve_cell(ch, st, x, y, itick, dist, dissolve))
    return row


def render_blended_cells(
    from_state: AgentState,
    to_state: AgentState,
    y: int,
    width: int,
    height: int,
    tick: float,
    blend: float = 1.0,
    intensity: float = 1.0,
) -> list[tuple[str, Style | None]]:
    """Render one row with smooth intensity easing and spatial cross-fade morphing."""
    w = max(1, width)
    h = max(3, height)
    if intensity <= 0.0 or (from_state not in ACTIVE_STATES and to_state not in ACTIVE_STATES):
        return [(" ", None)] * w

    mid_y = h / 2.0
    mid_x = w / 2.0
    ny = (y - mid_y) / max(1.0, mid_y)

    # Fast paths when no state morph is needed
    if from_state == to_state or blend >= 0.999 or from_state not in ACTIVE_STATES:
        target = to_state if to_state in ACTIVE_STATES else from_state
        cells = render_ascii_cells(target, y=y, width=w, height=h, tick=tick, dissolve=0.0)
        if intensity >= 0.999:
            return cells
        out: list[tuple[str, Style | None]] = []
        for x, (ch, st) in enumerate(cells):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            out.append(_apply_intensity(ch, st, x, y, dist, intensity))
        return out

    if blend <= 0.001 or to_state not in ACTIVE_STATES:
        cells = render_ascii_cells(from_state, y=y, width=w, height=h, tick=tick, dissolve=0.0)
        if intensity >= 0.999:
            return cells
        out = []
        for x, (ch, st) in enumerate(cells):
            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.35)
            out.append(_apply_intensity(ch, st, x, y, dist, intensity))
        return out

    from_row = render_ascii_cells(from_state, y=y, width=w, height=h, tick=tick, dissolve=0.0)
    to_row = render_ascii_cells(to_state, y=y, width=w, height=h, tick=tick, dissolve=0.0)

    p = _smoothstep(blend)
    half_band = 0.16
    out = []
    for x in range(w):
        nx = (x - mid_x) / max(1.0, mid_x)
        dist = math.hypot(nx, ny * 1.35)
        field = 0.5 + 0.28 * nx + 0.14 * ny + (_dither_noise(x, y, 0) - 0.5) * 0.42
        switch_at = 0.14 + 0.72 * max(0.0, min(1.0, field))
        delta = p - switch_at
        f_ch, f_st = from_row[x]
        t_ch, t_st = to_row[x]

        if delta < 0.0:
            morph_alpha = min(1.0, (-delta) / half_band)
            if f_ch != " ":
                out.append(_apply_intensity(f_ch, f_st, x, y, dist, intensity * morph_alpha))
            elif t_ch != " " and (-delta) < half_band:
                out.append(
                    _apply_intensity(t_ch, t_st, x, y, dist, intensity * (1.0 - morph_alpha) * 0.45)
                )
            else:
                out.append((" ", None))
        else:
            morph_alpha = min(1.0, delta / half_band)
            if t_ch != " ":
                out.append(_apply_intensity(t_ch, t_st, x, y, dist, intensity * morph_alpha))
            elif f_ch != " " and delta < half_band:
                out.append(
                    _apply_intensity(f_ch, f_st, x, y, dist, intensity * (1.0 - morph_alpha) * 0.45)
                )
            else:
                out.append((" ", None))

    return out


def render_ascii_frame(
    state: AgentState,
    width: int,
    height: int = 8,
    tick: float = 0,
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
        self._from_state: AgentState = AgentState.THINKING
        self._to_state: AgentState = AgentState.THINKING
        self._blend: float = 1.0
        self._intensity: float = 0.0
        self._target_intensity: float = 0.0
        self._phase: float = 0.0
        self._timer: Timer | None = None

    @property
    def is_animating(self) -> bool:
        return self._timer is not None

    @property
    def is_dissolving(self) -> bool:
        return self._target_intensity <= 0.0 and self._intensity > 0.0

    @property
    def is_transitioning(self) -> bool:
        return self._blend < 0.999 or abs(self._intensity - self._target_intensity) > 1e-6

    @property
    def intensity(self) -> float:
        return self._intensity

    @property
    def blend(self) -> float:
        return self._blend

    def on_unmount(self) -> None:
        self._stop_timer()

    def _ensure_timer(self) -> None:
        if self._timer is None:
            self._timer = self.set_interval(0.10, self._advance_frame)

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
        del detail
        self._bg_state = state

        if state in ACTIVE_STATES:
            self._target_intensity = 1.0
            if instant:
                self._from_state = state
                self._to_state = state
                self._blend = 1.0
                self._intensity = 1.0
            elif self._intensity <= 0.001:
                self._from_state = state
                self._to_state = state
                self._blend = 1.0
                self._intensity = 0.28
            elif state != self._to_state:
                if self._blend >= 0.5:
                    self._from_state = self._to_state
                self._to_state = state
                self._blend = 0.0
            self._ensure_timer()
            self.refresh()
            return

        self._target_intensity = 0.0
        if instant or self._intensity <= 0.001:
            self._intensity = 0.0
            self._blend = 1.0
            self._stop_timer()
            self.refresh()
            return

        self._ensure_timer()
        self.refresh()

    def _advance_frame(self) -> None:
        self._phase += 0.70
        if self._blend < 1.0:
            self._blend = min(1.0, self._blend + 0.10)
        if self._intensity < self._target_intensity:
            self._intensity = min(self._target_intensity, self._intensity + 0.09)
        elif self._intensity > self._target_intensity:
            self._intensity = max(self._target_intensity, self._intensity - 0.085)

        if self._target_intensity <= 0.0 and self._intensity <= 0.001:
            self._intensity = 0.0
            self._blend = 1.0
            self._stop_timer()
        self.refresh()

    def render_line(self, y: int) -> Strip:
        strip = self._render_line_base(y)
        selection = self.text_selection
        if selection is None:
            return strip
        try:
            line_idx = self.scroll_offset.y + y
            span = selection.get_span(line_idx)
            if span is None:
                return strip
            start, end = span
            scroll_x = self.scroll_offset.x
            width = strip.cell_length
            start = max(0, start - scroll_x)
            end = width if end == -1 else max(0, min(width, end - scroll_x))
            if end <= start:
                return strip
            sel_style = self.screen.get_component_rich_style("screen--selection")
            before, middle, after = strip.divide([start, end, width])
            return Strip.join([before, middle.apply_style(sel_style), after])
        except Exception:
            return strip

    def _render_line_base(self, y: int) -> Strip:
        if self._intensity <= 0.001:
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

        bg_cells = render_blended_cells(
            from_state=self._from_state,
            to_state=self._to_state,
            y=y,
            width=width,
            height=height,
            tick=self._phase,
            blend=self._blend,
            intensity=self._intensity,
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

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        if not self.lines:
            return None
        full_text = "\n".join(strip.text for strip in self.lines)
        return selection.extract(full_text), "\n"

    class FilePathClicked(Message):
        """Posted when the user Ctrl+Clicks on a file path inside the stream."""

        def __init__(self, raw_path: str, line_number: int | None = None) -> None:
            self.raw_path = raw_path
            self.line_number = line_number
            super().__init__()

    class CopyCodeBlockClicked(Message):
        """Posted when the user clicks the [copy] button on a code block."""

        def __init__(self, code_id: int) -> None:
            self.code_id = code_id
            super().__init__()

    def on_click(self, event: events.Click) -> None:
        offset = event.get_content_offset(self)
        if offset is None:
            return
        line_idx = int(offset.y + self.scroll_offset.y)
        col = int(offset.x + self.scroll_offset.x)
        if not (0 <= line_idx < len(self.lines)):
            return

        if not event.ctrl:
            strip = self.lines[line_idx]
            cur_col = 0
            for seg in strip:
                seg_w = cell_len(seg.text)
                if cur_col <= col < cur_col + max(1, seg_w):
                    meta = seg.style.meta if seg.style else None
                    if isinstance(meta, dict) and "copy_code_id" in meta:
                        event.stop()
                        self.post_message(self.CopyCodeBlockClicked(int(meta["copy_code_id"])))
                        return
                cur_col += seg_w
            return

        line_text = self.lines[line_idx].text
        hit = extract_file_path_at(line_text, col)
        if hit is not None:
            raw_path, line_num = hit
            event.stop()
            self.post_message(self.FilePathClicked(raw_path, line_num))


_PATH_TOKEN_RE = re.compile(
    r"(?:[A-Za-z]:)?(?:~|\.{1,2}|/)?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.[A-Za-z0-9_+-]{1,12}(?::\d+(?:[-:]\d+)?)?(?:#L\d+(?:-L?\d+)?)?"
)


def extract_file_path_at(line_text: str, col: int) -> tuple[str, int | None] | None:
    """Extract (file_path, optional_line_number) around column `col` in a rendered line."""
    if not line_text:
        return None
    matches: list[tuple[int, int, str, int | None]] = []
    for m in _PATH_TOKEN_RE.finditer(line_text):
        raw = m.group(0).strip("`'\"()[]<>.,;")
        if not raw or raw.startswith(("http://", "https://", "mailto:")):
            continue
        # Skip version numbers like 1.2.3 or decimals
        if re.fullmatch(r"\d+(?:\.\d+)+", raw):
            continue
        line_num: int | None = None
        hash_m = re.search(r"#L(\d+)(?:-L?\d+)?$", raw)
        if hash_m:
            line_num = int(hash_m.group(1))
            raw = raw[: hash_m.start()]
        else:
            colon_m = re.search(r":(\d+)(?:[-:]\d+)?$", raw)
            if colon_m:
                line_num = int(colon_m.group(1))
                raw = raw[: colon_m.start()]
        if raw:
            matches.append((m.start(), m.end(), raw, line_num))

    if not matches:
        return None
    for start, end, raw, line_num in matches:
        if start - 1 <= col <= end + 1:
            return raw, line_num
    if len(matches) == 1:
        _, _, raw, line_num = matches[0]
        return raw, line_num
    # Pick closest match
    best = min(matches, key=lambda item: min(abs(col - item[0]), abs(col - item[1])))
    return best[2], best[3]
