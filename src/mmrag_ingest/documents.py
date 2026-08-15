from __future__ import annotations

from pathlib import Path

import httpx

from .config import SiteConfig
from .storage import ArtifactStore
from .urltools import extension_for_url, is_allowed_url


class DocumentPipeline:
    def __init__(self, config: SiteConfig, artifacts: ArtifactStore):
        self.config, self.artifacts = config, artifacts

    def supports(self, url: str) -> bool:
        return (
            self.config.processing.download_documents
            and extension_for_url(url) in self.config.processing.document_extensions
        )

    async def process(self, url: str) -> tuple[str, str, Path] | None:
        if not self.supports(url) or not is_allowed_url(url, self.config):
            return None
        async with httpx.AsyncClient(
            timeout=self.config.crawl.timeout_seconds, follow_redirects=True
        ) as client:
            response = await client.get(url, headers={"User-Agent": self.config.crawl.user_agent})
        if (
            response.status_code != 200
            or len(response.content) > self.config.processing.max_asset_bytes
        ):
            return None
        suffix = extension_for_url(url)
        digest, object_path = self.artifacts.put_object(response.content, suffix)
        if not self.config.processing.docling_enabled:
            return digest, "", object_path
        try:
            from docling.document_converter import DocumentConverter
        except ImportError as exc:
            raise RuntimeError("Install mmrag-ingest[documents] for Docling parsing") from exc
        result = DocumentConverter().convert(str(object_path))
        markdown = result.document.export_to_markdown()
        return digest, markdown, object_path
