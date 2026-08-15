from __future__ import annotations

import asyncio
from typing import Protocol
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .config import SiteConfig
from .models import FetchedPage
from .parsing import parse_html


class PageCrawler(Protocol):
    async def fetch(self, url: str, *, capture_pdf: bool = False) -> FetchedPage: ...

    async def close(self) -> None: ...


def _soft_404(title: str, markdown: str, status: int, patterns: tuple[str, ...]) -> bool:
    if status in (404, 410):
        return True
    sample = f"{title}\n{markdown[:2000]}".casefold()
    return any(pattern.casefold() in sample for pattern in patterns) or (
        status == 200 and len(markdown.strip()) < 20
    )


class HttpCrawler:
    """Lightweight fallback and deterministic test seam; browser rendering uses Crawl4AI."""

    def __init__(self, config: SiteConfig):
        self.config = config
        self.client = httpx.AsyncClient(
            timeout=config.crawl.timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": config.crawl.user_agent},
        )
        self._gate = asyncio.Semaphore(config.crawl.concurrency)
        self._last_request = 0.0
        self._rate_lock = asyncio.Lock()
        self._robots: dict[str, RobotFileParser | None] = {}

    async def _pace(self) -> None:
        if self.config.crawl.requests_per_second <= 0:
            return
        interval = 1 / self.config.crawl.requests_per_second
        async with self._rate_lock:
            loop = asyncio.get_running_loop()
            delay = interval - (loop.time() - self._last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_request = loop.time()

    async def fetch(self, url: str, *, capture_pdf: bool = False) -> FetchedPage:
        del capture_pdf
        if self.config.crawl.check_robots and not await self._robots_allowed(url):
            return FetchedPage(url=url, status_code=403, error="Blocked by robots.txt")
        async with self._gate:
            await self._pace()
            last_error: Exception | None = None
            for attempt in range(self.config.crawl.retries + 1):
                try:
                    response = await self.client.get(url)
                    content_type = response.headers.get("content-type", "")
                    if "html" not in content_type and not response.text.lstrip().startswith("<"):
                        return FetchedPage(
                            url=str(response.url),
                            status_code=response.status_code,
                            headers=dict(response.headers),
                        )
                    title, markdown, published, links, images = parse_html(
                        response.text, str(response.url), self.config.crawl.content_selector
                    )
                    return FetchedPage(
                        url=str(response.url),
                        status_code=response.status_code,
                        raw_html=response.text,
                        markdown=markdown,
                        title=title,
                        published_at=published,
                        links=links,
                        images=images,
                        headers=dict(response.headers),
                        soft_404=_soft_404(
                            title,
                            markdown,
                            response.status_code,
                            self.config.crawl.soft_404_patterns,
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - adapter boundary returns failures as page state
                    last_error = exc
                    if attempt < self.config.crawl.retries:
                        await asyncio.sleep(min(2**attempt, 8))
            return FetchedPage(url=url, status_code=0, error=str(last_error))

    async def _robots_allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            parser = RobotFileParser()
            parser.set_url(f"{origin}/robots.txt")
            try:
                response = await self.client.get(parser.url)
                if response.status_code < 400:
                    parser.parse(response.text.splitlines())
                    self._robots[origin] = parser
                else:
                    self._robots[origin] = None
            except httpx.HTTPError:
                self._robots[origin] = None
        parser = self._robots[origin]
        return True if parser is None else parser.can_fetch(self.config.crawl.user_agent, url)

    async def close(self) -> None:
        await self.client.aclose()


class Crawl4AICrawler:
    def __init__(self, config: SiteConfig):
        self.config = config
        self._crawler = None
        self._gate = asyncio.Semaphore(config.crawl.concurrency)
        self._rate_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._last_request = 0.0

    async def _pace(self) -> None:
        if self.config.crawl.requests_per_second <= 0:
            return
        interval = 1 / self.config.crawl.requests_per_second
        async with self._rate_lock:
            loop = asyncio.get_running_loop()
            delay = interval - (loop.time() - self._last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_request = loop.time()

    async def _ensure(self):
        async with self._start_lock:
            if self._crawler is None:
                try:
                    from crawl4ai import AsyncWebCrawler, BrowserConfig
                except ImportError as exc:
                    raise RuntimeError("Install mmrag-ingest[crawl] to use Crawl4AI") from exc
                if self.config.browser.backend != "obscura_cdp":
                    raise RuntimeError(
                        f"Unsupported browser backend: {self.config.browser.backend}"
                    )
                browser = BrowserConfig(
                    browser_mode="cdp",
                    cdp_url=self.config.browser.cdp_url,
                    create_isolated_context=True,
                    user_agent=self.config.crawl.user_agent,
                )
                self._crawler = AsyncWebCrawler(config=browser)
                await self._crawler.start()
        return self._crawler

    async def fetch(self, url: str, *, capture_pdf: bool = False) -> FetchedPage:
        try:
            from crawl4ai import CacheMode, CrawlerRunConfig
        except ImportError as exc:
            raise RuntimeError("Install mmrag-ingest[crawl] to use Crawl4AI") from exc
        async with self._gate:
            await self._pace()
            crawler = await self._ensure()
            run_config = CrawlerRunConfig(
                cache_mode=CacheMode.BYPASS,
                check_robots_txt=self.config.crawl.check_robots,
                scan_full_page=self.config.crawl.scan_full_page,
                wait_for_images=self.config.crawl.wait_for_images,
                css_selector=self.config.crawl.content_selector,
                excluded_selector=self.config.crawl.excluded_selector,
                pdf=capture_pdf,
                page_timeout=int(self.config.crawl.timeout_seconds * 1000),
            )
            try:
                result = await crawler.arun(url=url, config=run_config)
            except Exception as exc:  # noqa: BLE001 - third-party browser errors are normalized
                return FetchedPage(url=url, status_code=0, error=str(exc))
        try:
            raw = result.html or ""
            markdown = (
                result.markdown.raw_markdown
                if hasattr(result.markdown, "raw_markdown")
                else str(result.markdown or "")
            )
            title, parsed_markdown, published, links, images = parse_html(
                raw, result.url or url, self.config.crawl.content_selector
            )
            markdown = markdown or parsed_markdown
            status = result.status_code or (200 if result.success else 0)
            return FetchedPage(
                url=result.url or url,
                status_code=status,
                raw_html=raw,
                markdown=markdown,
                title=title,
                published_at=published,
                links=links,
                images=images,
                pdf_bytes=getattr(result, "pdf", None),
                error=None if result.success else str(result.error_message),
                soft_404=_soft_404(title, markdown, status, self.config.crawl.soft_404_patterns),
            )
        except Exception as exc:  # noqa: BLE001 - third-party result shapes are normalized
            return FetchedPage(url=url, status_code=0, error=str(exc))

    async def close(self) -> None:
        if self._crawler is not None:
            await self._crawler.close()
            self._crawler = None


def make_crawler(config: SiteConfig) -> PageCrawler:
    if config.crawl.provider in {"http", "rust", "auto"}:
        return HttpCrawler(config)
    if config.crawl.provider == "crawl4ai":
        import crawl4ai  # noqa: F401

        return Crawl4AICrawler(config)
    return HttpCrawler(config)
