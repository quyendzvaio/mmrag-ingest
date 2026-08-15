from __future__ import annotations

import asyncio
import fnmatch
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import httpx
from lxml import etree

from .config import SiteConfig
from .crawler import PageCrawler
from .models import DiscoveredPage, DiscoveryReport, FetchedPage
from .state import StateStore
from .tree import TreeAssigner
from .urltools import canonicalize_url, extension_for_url, is_allowed_url


@dataclass(slots=True)
class DiscoveryResult:
    pages: list[DiscoveredPage]
    fetched: dict[str, FetchedPage] = field(default_factory=dict)
    external_links: set[str] = field(default_factory=set)
    rejected: set[str] = field(default_factory=set)


class DiscoveryEngine:
    def __init__(self, config: SiteConfig, state: StateStore, crawler: PageCrawler):
        self.config = config
        self.state = state
        self.crawler = crawler
        self.assigner = TreeAssigner(config)

    def _accepted(self, url: str) -> bool:
        asset_extensions = (
            self.config.processing.document_extensions
            + self.config.processing.archive_extensions
            + (
                ".jpg",
                ".jpeg",
                ".png",
                ".gif",
                ".webp",
                ".svg",
                ".ico",
                ".mp4",
                ".mp3",
            )
        )
        return (
            extension_for_url(url) not in asset_extensions
            and is_allowed_url(url, self.config)
            and not any(
                fnmatch.fnmatch(url, pattern) for pattern in self.config.excluded_url_patterns
            )
        )

    async def _sitemap_urls(self) -> list[str]:
        found: list[str] = []
        candidates = []
        for root in self.config.root_urls:
            origin = f"{urlparse(root).scheme}://{urlparse(root).netloc}"
            candidates.extend(urljoin(origin, path) for path in self.config.discovery.sitemap_paths)
        async with httpx.AsyncClient(
            timeout=self.config.crawl.timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": self.config.crawl.user_agent},
        ) as client:
            for candidate in dict.fromkeys(candidates):
                try:
                    response = await client.get(candidate)
                    if response.status_code != 200 or b"<loc" not in response.content:
                        continue
                    document = etree.fromstring(response.content)
                    locations = [
                        text.strip() for text in document.xpath("//*[local-name()='loc']/text()")
                    ]
                    if document.tag.endswith("sitemapindex"):
                        for nested in locations:
                            if not is_allowed_url(nested, self.config):
                                continue
                            nested_response = await client.get(nested)
                            if nested_response.status_code == 200:
                                nested_doc = etree.fromstring(nested_response.content)
                                found.extend(
                                    text.strip()
                                    for text in nested_doc.xpath("//*[local-name()='loc']/text()")
                                )
                    else:
                        found.extend(locations)
                except (httpx.HTTPError, etree.XMLSyntaxError):
                    continue
        return found

    async def run(self) -> DiscoveryResult:
        seeds: list[DiscoveredPage] = []
        if self.config.discovery.prefer_sitemap:
            for url in await self._sitemap_urls():
                try:
                    canonical = canonicalize_url(url)
                except ValueError:
                    continue
                if self._accepted(canonical):
                    seeds.append(DiscoveredPage(canonical, source="sitemap"))
        # Root/menu traversal complements sitemaps because many institutional sitemaps are partial.
        seeds.extend(
            DiscoveredPage(canonicalize_url(url), source="root") for url in self.config.root_urls
        )

        for row in self.state.pending_frontier(self.config.discovery.max_pages):
            seeds.append(DiscoveredPage(row["url"], row["parent_url"], row["depth"], row["source"]))

        seeds = list({seed.url: seed for seed in seeds}.values())
        queue = deque(seeds)
        for seed in seeds:
            self.state.frontier_upsert(
                seed.url, seed.parent_url, seed.depth, seed.source, "pending"
            )
        visited: set[str] = set()
        result = DiscoveryResult(pages=[])
        while queue and len(visited) < self.config.discovery.max_pages:
            batch: list[DiscoveredPage] = []
            while (
                queue
                and len(batch) < self.config.crawl.concurrency
                and len(visited) < self.config.discovery.max_pages
            ):
                item = queue.popleft()
                if item.url in visited or item.depth > self.config.discovery.max_depth:
                    continue
                visited.add(item.url)
                batch.append(item)
            if not batch:
                continue
            fetched_batch = await asyncio.gather(*(self.crawler.fetch(item.url) for item in batch))
            for item, fetched in zip(batch, fetched_batch):
                result.fetched[item.url] = fetched
                if fetched.error or fetched.soft_404 or fetched.status_code >= 400:
                    result.rejected.add(item.url)
                    self.state.frontier_upsert(
                        item.url, item.parent_url, item.depth, item.source, "rejected"
                    )
                    continue
                result.pages.append(item)
                self.state.frontier_upsert(
                    item.url, item.parent_url, item.depth, item.source, "fetched"
                )
                for link in fetched.links:
                    try:
                        canonical = canonicalize_url(link)
                    except ValueError:
                        continue
                    if not is_allowed_url(canonical, self.config):
                        result.external_links.add(canonical)
                        continue
                    if not self._accepted(canonical):
                        result.rejected.add(canonical)
                        continue
                    self.state.record_edge(item.url, canonical)
                    if canonical not in visited:
                        child = DiscoveredPage(canonical, item.url, item.depth + 1, "link")
                        self.state.frontier_upsert(
                            child.url, child.parent_url, child.depth, child.source, "pending"
                        )
                        queue.append(child)
        return result

    def report(self, result: DiscoveryResult) -> DiscoveryReport:
        by_tree: dict[str, int] = {}
        for page in result.pages:
            tree_id = self.assigner.assign(page.url).primary_tree_id
            by_tree[tree_id] = by_tree.get(tree_id, 0) + 1
        return DiscoveryReport(
            self.config.site_id,
            len(result.pages),
            by_tree,
            len(result.external_links),
            len(result.rejected),
        )
