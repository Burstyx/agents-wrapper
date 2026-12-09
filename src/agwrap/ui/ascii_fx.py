"""Generative state-reactive ASCII atmosphere widget with smooth dissolution."""

from __future__ import annotations

import math

from rich.text import Text
from textual.timer import Timer
from textual.widgets import Static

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


def _dither_noise(x: int, y: int, tick: int) -> float:
    val = ((x * 73856093) ^ (y * 19349663) ^ (tick * 83492791)) & 0xFFFF
    return val / 65535.0


def _badge_for_state(state: AgentState, detail: str) -> tuple[str, str]:
    suffix = f" · {detail}" if detail else ""
    if state == AgentState.THINKING:
        return f" ◈ RÉFLEXION{suffix} ", "bold #c4b5fd on #262c3a"
    if state == AgentState.RESPONDING:
        return f" ≈ RÉPONSE EN COURS{suffix} ", "bold #5eead4 on #262c3a"
    if state == AgentState.WRITING:
        return f" ⚙ ÉCRITURE{suffix} ", "bold #6ee7b7 on #262c3a"
    if state == AgentState.PERMISSION:
        return f" ⏳ APPROBATION REQUISE{suffix} ", "bold #fcd34d on #2b2938"
    return "", ""


def render_ascii_frame(
    state: AgentState,
    width: int,
    height: int = 5,
    tick: int = 0,
    dissolve: float = 0.0,
    detail: str = "",
) -> Text:
    """Render one generative ASCII frame tailored to the agent's current activity."""
    w = max(24, width)
    h = max(3, height)
    if dissolve >= 1.0 or state not in ACTIVE_STATES:
        return Text("")

    badge_text, badge_style = _badge_for_state(state, detail)
    mid_y = h // 2
    mid_x = w / 2.0
    badge_start = max(1, int(mid_x - len(badge_text) / 2))
    badge_end = badge_start + len(badge_text)

    out = Text(no_wrap=True)
    for y in range(h):
        ny = (y - mid_y) / max(1.0, h / 2.0)
        for x in range(w):
            # Overlay centered badge while not mostly dissolved
            if y == mid_y and badge_start <= x < badge_end and dissolve < 0.45:
                ch = badge_text[x - badge_start]
                out.append(ch, style=badge_style)
                continue

            nx = (x - mid_x) / max(1.0, mid_x)
            dist = math.hypot(nx, ny * 1.4)

            if state == AgentState.THINKING:
                # Neural constellation: 2D interference ripples + floating nodes
                wave = (
                    math.sin(x * 0.24 - tick * 0.35 + math.cos(y * 1.3))
                    + math.cos(y * 1.4 + tick * 0.22 - x * 0.08)
                ) * 0.5
                if wave > 0.72:
                    ch, style = "◈", "bold #c4b5fd"
                elif wave > 0.48:
                    ch, style = "◎", "#a78bfa"
                elif wave > 0.22:
                    ch, style = "○", "#7dd3fc"
                elif wave > -0.05:
                    ch, style = "∘", "#5eead4"
                elif wave > -0.35:
                    ch, style = "·", "#4c566a"
                else:
                    ch, style = " ", ""
            elif state == AgentState.RESPONDING:
                # Aurora wave: fluid multi-harmonic ribbons flowing left->right
                ridge1 = math.sin(x * 0.16 - tick * 0.42) * (h * 0.36) + mid_y
                ridge2 = math.cos(x * 0.11 - tick * 0.27 + 1.4) * (h * 0.30) + mid_y
                d1 = abs(y - ridge1)
                d2 = abs(y - ridge2)
                if d1 < 0.42:
                    ch, style = "═", "bold #5eead4"
                elif d1 < 0.85:
                    ch, style = "≈", "#7dd3fc"
                elif d2 < 0.55:
                    ch, style = "∼", "#a5f3fc"
                elif d2 < 1.1:
                    ch, style = "~", "#64748b"
                elif ((x + tick) % 7 == 0) and abs(y - mid_y) <= 1:
                    ch, style = "·", "#475569"
                else:
                    ch, style = " ", ""
            elif state == AgentState.WRITING:
                # Quantum code scanner: sweeping bright beam + technical matrix glyphs
                beam_x = (tick * 3) % w
                dx = min(abs(x - beam_x), w - abs(x - beam_x))
                glyphs = "░▒▓▎▌▪⟨⟩"
                cell_seed = (x * 13 + y * 29 + (tick // 2) * 7) % len(glyphs)
                if dx <= 1:
                    ch, style = "▓", "bold #6ee7b7"
                elif dx <= 4:
                    ch, style = "▒", "#5eead4"
                elif dx <= 9:
                    ch, style = glyphs[cell_seed], "#6ee7b7" if dx <= 6 else "#94a3b8"
                elif (x + y * 3 + tick) % 9 == 0:
                    ch, style = "·", "#475569"
                else:
                    ch, style = " ", ""
            else:
                # PERMISSION: concentric soft amber radar pulse
                pulse = math.sin(dist * 7.5 - tick * 0.55)
                if pulse > 0.72:
                    ch, style = "◆", "bold #fcd34d"
                elif pulse > 0.35:
                    ch, style = "◇", "#fbbf24"
                elif pulse > 0.0:
                    ch, style = "┆", "#d97706"
                elif pulse > -0.35:
                    ch, style = "·", "#64748b"
                else:
                    ch, style = " ", ""

            if dissolve > 0.0 and ch != " ":
                # Edge-first radial + stochastic dissolution
                edge_bias = (1.0 - min(1.0, dist / 1.35)) * 0.35
                threshold = dissolve * 1.18 - edge_bias + _dither_noise(x, y, tick) * 0.25
                if threshold > 0.85:
                    ch, style = " ", ""
                elif threshold > 0.50:
                    ch = _DISSOLVE_DOWNGRADE.get(ch, "·")
                    style = "#4c566a"
                elif threshold > 0.30:
                    ch = _DISSOLVE_DOWNGRADE.get(ch, ch)

            out.append(ch, style=style)

        if y < h - 1:
            out.append("\n")

    return out


class AsciiAtmosphere(Static):
    """Reactive generative ASCII canvas that animates while working and dissolves on completion."""

    def __init__(self, **kwargs) -> None:
        super().__init__("", markup=False, **kwargs)
        self._state: AgentState = AgentState.IDLE
        self._last_active_state: AgentState = AgentState.THINKING
        self._detail: str = ""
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
            self._timer = self.set_interval(0.07, self._advance_frame)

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
        self._state = state
        self._detail = detail

        if state in ACTIVE_STATES:
            self._last_active_state = state
            self._dissolving = False
            self._dissolve_progress = 0.0
            self.add_class("visible")
            self._ensure_timer()
            self._render_current()
            return

        # Idle / Stopped / Exited
        if instant or not self.has_class("visible"):
            self._dissolving = False
            self._dissolve_progress = 0.0
            self._stop_timer()
            self.remove_class("visible")
            self.update("")
            return

        if not self._dissolving:
            self._dissolving = True
            self._dissolve_progress = 0.10
            self._ensure_timer()
            self._render_current()

    def _advance_frame(self) -> None:
        self._tick += 1
        if self._dissolving:
            self._dissolve_progress += 0.12
            if self._dissolve_progress >= 1.0:
                self._dissolving = False
                self._dissolve_progress = 0.0
                self._stop_timer()
                self.remove_class("visible")
                self.update("")
                return
        self._render_current()

    def _render_current(self) -> None:
        width = self.size.width if self.size.width > 10 else 72
        render_state = self._last_active_state if self._dissolving else self._state
        frame = render_ascii_frame(
            state=render_state,
            width=width,
            height=5,
            tick=self._tick,
            dissolve=self._dissolve_progress if self._dissolving else 0.0,
            detail=self._detail,
        )
        self.update(frame)
