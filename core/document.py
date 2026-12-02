from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TypeAlias

from .data import ImageContent


@dataclass(slots=True)
class TextInline:
    text: str


@dataclass(slots=True)
class StrongInline:
    children: list[Inline] = field(default_factory=list)


@dataclass(slots=True)
class EmphasisInline:
    children: list[Inline] = field(default_factory=list)


@dataclass(slots=True)
class StrikeInline:
    children: list[Inline] = field(default_factory=list)


@dataclass(slots=True)
class LinkInline:
    display_text: str
    safe_url: str | None = None


Inline: TypeAlias = TextInline | StrongInline | EmphasisInline | StrikeInline | LinkInline


class DocumentBlock:
    pass


@dataclass(slots=True)
class HeadingBlock(DocumentBlock):
    level: int
    inlines: list[Inline] = field(default_factory=list)


@dataclass(slots=True)
class ParagraphBlock(DocumentBlock):
    inlines: list[Inline] = field(default_factory=list)
    align: str | None = None


@dataclass(slots=True)
class ImageBlock(DocumentBlock):
    source: ImageContent
    alt: str | None = None
    caption: str | None = None


@dataclass(slots=True)
class QuoteBlock(DocumentBlock):
    blocks: list[DocumentBlock] = field(default_factory=list)


@dataclass(slots=True)
class ListBlock(DocumentBlock):
    ordered: bool
    items: list[list[DocumentBlock]] = field(default_factory=list)


@dataclass(slots=True)
class DividerBlock(DocumentBlock):
    pass


@dataclass(slots=True)
class UnsupportedBlock(DocumentBlock):
    label: str
    source_url: str | None = None


@dataclass(slots=True)
class RichDocument:
    blocks: list[DocumentBlock] = field(default_factory=list)
    source_url: str | None = None
    title: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    source_kind: str | None = None


def inline_text(inlines: list[Inline]) -> str:
    parts: list[str] = []
    for node in inlines:
        if isinstance(node, TextInline):
            parts.append(node.text)
        elif isinstance(node, LinkInline):
            parts.append(node.display_text)
        else:
            parts.append(inline_text(node.children))
    return "".join(parts)


def iter_delivery_blocks(blocks: list[DocumentBlock]):
    """卡片与全文使用相同的深度优先序列，保留引用/列表内媒体。"""
    for block in blocks:
        if isinstance(block, QuoteBlock):
            yield ParagraphBlock([TextInline("引用：")])
            yield from iter_delivery_blocks(block.blocks)
        elif isinstance(block, ListBlock):
            for index, item in enumerate(block.items, 1):
                marker = TextInline(f"{index}. " if block.ordered else "• ")
                # 列表符号和条目首段放在同一行。
                if item and isinstance(item[0], ParagraphBlock):
                    yield ParagraphBlock([marker, *item[0].inlines], item[0].align)
                    yield from iter_delivery_blocks(item[1:])
                else:
                    yield ParagraphBlock([marker])
                    yield from iter_delivery_blocks(item)
        else:
            yield block


def block_text(block: DocumentBlock) -> str:
    if isinstance(block, (HeadingBlock, ParagraphBlock)):
        return inline_text(block.inlines)
    if isinstance(block, QuoteBlock):
        return "\n".join(block_text(child) for child in block.blocks)
    if isinstance(block, ListBlock):
        lines = []
        for index, item in enumerate(block.items, 1):
            prefix = f"{index}. " if block.ordered else "• "
            lines.append(prefix + " ".join(block_text(child) for child in item))
        return "\n".join(lines)
    if isinstance(block, UnsupportedBlock):
        return block.label + (f"：{block.source_url}" if block.source_url else "")
    return ""
