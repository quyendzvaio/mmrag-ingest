from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

from lxml import html

from .config import ProcessingConfig
from .models import ContentBlock, ImageReference, TreeAssignment
from .urltools import canonicalize_url

_SPACE = re.compile(r"[ \t]+")
_BLANKS = re.compile(r"\n{3,}")
_DATE_PATTERNS = (
    re.compile(r"(?P<d>\d{1,2})[/-](?P<m>\d{1,2})[/-](?P<y>20\d{2})"),
    re.compile(r"(?P<y>20\d{2})-(?P<m>\d{1,2})-(?P<d>\d{1,2})"),
)


def normalized_content_hash(markdown: str, title: str = "") -> str:
    normalized = _SPACE.sub(" ", f"{title}\n{markdown}").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _published_at(document: html.HtmlElement) -> datetime | None:
    values = document.xpath(
        "//meta[@property='article:published_time']/@content | //time/@datetime"
    )
    text = " ".join(values or document.xpath("//body//text()")[:80])
    for pattern in _DATE_PATTERNS:
        match = pattern.search(text)
        if match:
            try:
                return datetime(
                    int(match["y"]), int(match["m"]), int(match["d"]), tzinfo=timezone.utc
                )
            except ValueError:
                pass
    return None


def parse_html(
    raw_html: str, url: str, content_selector: str | None = None
) -> tuple[str, str, datetime | None, tuple[str, ...], tuple[ImageReference, ...]]:
    document = html.fromstring(raw_html or "<html></html>", base_url=url)
    title_values = document.xpath(
        "//meta[@property='og:title']/@content | //h1[1]//text() | //title[1]/text()"
    )
    title = _SPACE.sub(" ", " ".join(title_values[:1])).strip()
    for bad in document.xpath("//script|//style|//noscript|//nav|//footer|//form"):
        bad.getparent().remove(bad)
    roots = document.cssselect(content_selector) if content_selector else []
    root = (
        roots[0]
        if roots
        else (
            document.xpath("//main|//article")[0]
            if document.xpath("//main|//article")
            else document
        )
    )
    lines: list[str] = []
    for element in root.xpath(".//h1|.//h2|.//h3|.//h4|.//p|.//li|.//tr|.//figcaption"):
        text = _SPACE.sub(" ", " ".join(element.itertext())).strip()
        if not text:
            continue
        if element.tag in {"h1", "h2", "h3", "h4"}:
            text = f"{'#' * int(element.tag[1])} {text}"
        lines.append(text)
    markdown = _BLANKS.sub("\n\n", "\n\n".join(lines)).strip()
    links: list[str] = []
    for href in document.xpath("//a[@href]/@href"):
        try:
            links.append(canonicalize_url(urljoin(url, href)))
        except ValueError:
            continue
    images: list[ImageReference] = []
    for image in document.xpath("//img[@src or @data-src]"):
        source = image.get("data-src") or image.get("src")
        if not source:
            continue
        parent_text = (
            " ".join(image.getparent().itertext()) if image.getparent() is not None else ""
        )
        images.append(
            ImageReference(
                url=urljoin(url, source),
                alt=image.get("alt", ""),
                context=_SPACE.sub(" ", parent_text).strip()[:500],
                width=_int_or_none(image.get("width")),
                height=_int_or_none(image.get("height")),
            )
        )
    return title, markdown, _published_at(document), tuple(dict.fromkeys(links)), tuple(images)


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def chunk_markdown(
    markdown: str,
    *,
    page_id: str,
    version: str,
    url: str,
    assignment: TreeAssignment,
    config: ProcessingConfig,
    published_at: datetime | None,
) -> list[ContentBlock]:
    paragraphs = [item.strip() for item in markdown.split("\n\n") if item.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        candidate = f"{current}\n\n{paragraph}".strip()
        if current and len(candidate) > config.chunk_size:
            chunks.append(current)
            current = (
                current[-config.chunk_overlap :] + "\n\n" + paragraph
                if config.chunk_overlap
                else paragraph
            )
        else:
            current = candidate
    if current:
        chunks.append(current)
    output = []
    for order, text in enumerate(chunks):
        block_id = hashlib.sha256(f"{page_id}:{version}:{order}".encode()).hexdigest()[:24]
        output.append(
            ContentBlock(
                block_id=block_id,
                page_id=page_id,
                page_version=version,
                tree_id=assignment.primary_tree_id,
                block_type="section",
                text=text,
                order=order,
                source_url=url,
                modality="text",
                published_at=published_at.isoformat() if published_at else None,
                subtree_path=assignment.subtree_path,
                cross_tree_ids=assignment.cross_tree_ids,
                pii_labels=_pii_labels(text),
            )
        )
    return output


def _pii_labels(text: str) -> tuple[str, ...]:
    labels = []
    if re.search(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", text):
        labels.append("email")
    if re.search(r"(?<!\d)(?:\+?84|0)\d{9,10}(?!\d)", text.replace(" ", "")):
        labels.append("phone")
    return tuple(labels)
