"""Obsidian monochrome Markdown renderer for assistant messages in agwrap."""

from __future__ import annotations

from typing import ClassVar

from rich.console import Console, ConsoleOptions, JustifyMethod, RenderResult
from rich.markdown import CodeBlock, Heading, Markdown
from rich.syntax import Syntax
from rich.text import Text
from rich.theme import Theme as RichTheme


class _ObsidianHeading(Heading):
    """Left-aligned matte obsidian heading."""

    LEVEL_ALIGN: ClassVar[dict[str, JustifyMethod]] = {
        "h1": "left",
        "h2": "left",
        "h3": "left",
        "h4": "left",
        "h5": "left",
        "h6": "left",
    }

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        text = self.text.copy()
        text.justify = "left"
        style = "bold #fafafa" if self.tag in ("h1", "h2") else "bold #e4e4e7"
        text.stylize(style)
        yield text


from rich.padding import Padding


class _ObsidianCodeBlock(CodeBlock):
    """Dark syntax-highlighted code block with subtle language tag and hairline frame."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        code = str(self.text).rstrip()
        lang = (self.lexer_name or "code").strip() or "code"
        if lang == "text":
            lang = "code"
        bar_len = max(12, min(48, options.max_width - len(lang) - 6))
        top = Text()
        top.append("┌ ", style="#3f3f46")
        top.append(lang, style="bold #a1a1aa")
        top.append(" " + "─" * bar_len, style="#27272a")
        yield top

        syntax = Syntax(
            code,
            self.lexer_name or "text",
            theme="monokai",
            background_color="default",
            word_wrap=True,
            padding=(0, 1),
        )
        yield syntax

        bottom = Text()
        bottom.append("└" + "─" * (bar_len + len(lang) + 2), style="#27272a")
        yield bottom


_INLINE_CODE_THEME = RichTheme({"markdown.code": "bold #c4b5fd"})


class ObsidianMarkdown(Markdown):
    """Markdown subclass styled cleanly to inherit the terminal's native background."""

    elements = {
        **Markdown.elements,
        "heading_open": _ObsidianHeading,
        "fence": _ObsidianCodeBlock,
        "code_block": _ObsidianCodeBlock,
    }

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        with console.use_theme(_INLINE_CODE_THEME, inherit=True):
            yield from super().__rich_console__(console, options)


def render_assistant_markdown(text: str) -> Padding:
    """Format an assistant Markdown string with left indentation for turn hierarchy."""
    cleaned = text.strip("\n")
    md = ObsidianMarkdown(
        cleaned,
        code_theme="monokai",
        style="#e4e4e7",
    )
    return Padding(md, (0, 0, 0, 2))
