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


class _ObsidianCodeBlock(CodeBlock):
    """Dark syntax-highlighted code block with subtle language tag."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        code = str(self.text).rstrip()
        if self.lexer_name and self.lexer_name != "text":
            tag = Text(f"  {self.lexer_name}", style="#71717a")
            yield tag
        syntax = Syntax(
            code,
            self.lexer_name or "text",
            theme="monokai",
            background_color="default",
            word_wrap=True,
            padding=(0, 1),
        )
        yield syntax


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


def render_assistant_markdown(text: str) -> ObsidianMarkdown:
    """Format an assistant Markdown string for RichLog rendering."""
    cleaned = text.strip("\n")
    return ObsidianMarkdown(
        cleaned,
        code_theme="monokai",
        style="#e4e4e7",
    )
