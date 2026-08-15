from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import SiteConfig
from .crawler import PageCrawler, make_crawler
from .discovery import DiscoveryEngine, DiscoveryResult
from .documents import DocumentPipeline
from .exporting import TreeExporter
from .images import ImagePipeline, ImageQueryEncoder, SecureTemplateVault
from .indexing import LocalVectorIndex
from .models import (
    ContentBlock,
    EventRecord,
    IdentityLink,
    IdentityLinkStatus,
    PageState,
    PersonRecord,
    RunReport,
    SiteStatus,
    utcnow,
)
from .native import NativeCoreBridge, NativeCoreUnavailable
from .parsing import chunk_markdown, normalized_content_hash
from .state import StateStore
from .storage import ArtifactStore
from .tree import TreeAssigner
from .urltools import page_id_for_url


def _run(coroutine):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    raise RuntimeError(
        "Synchronous IngestionEngine methods cannot run inside an active event loop; use the *_async method"
    )


class IngestionEngine:
    """Deep public module coordinating discovery, incremental sync, identity safety and export."""

    def __init__(self, config: SiteConfig, crawler: PageCrawler | None = None):
        self.config = config
        self.artifacts = ArtifactStore(config.site_dir)
        self.state = StateStore(config.site_dir / "state.sqlite3")
        self._owns_crawler = crawler is None
        self.crawler = crawler or make_crawler(config)
        self.assigner = TreeAssigner(config)
        self.discovery_engine = DiscoveryEngine(config, self.state, self.crawler)
        self.index = LocalVectorIndex(config, self.state)
        self.documents = DocumentPipeline(config, self.artifacts)
        self._last_discovery: DiscoveryResult | None = None
        self._native: NativeCoreBridge | None = None
        self._config_path: Path | None = None

    @classmethod
    def from_config(cls, path: str | Path, crawler: PageCrawler | None = None) -> IngestionEngine:
        engine = cls(SiteConfig.load(path), crawler=crawler)
        engine._config_path = Path(path).resolve()
        if crawler is None and engine.config.runtime.core in {"auto", "rust"}:
            try:
                engine._native = NativeCoreBridge(engine._config_path)
            except NativeCoreUnavailable:
                if engine.config.runtime.core == "rust":
                    raise
        return engine

    def discover(self) -> dict[str, Any]:
        if self._native:
            return self._native.call("discover")
        return _run(self._discover_command())

    async def _discover_command(self) -> dict[str, Any]:
        try:
            return await self.discover_async()
        finally:
            await self._close_owned_crawler()

    async def discover_async(self) -> dict[str, Any]:
        if self._native:
            return await asyncio.to_thread(self._native.call, "discover")
        self._last_discovery = await self.discovery_engine.run()
        now = datetime.now(timezone.utc).isoformat()
        for page in self._last_discovery.pages:
            assignment = self.assigner.assign(page.url)
            existing = self.state.page_by_url(page.url)
            fetched = self._last_discovery.fetched.get(page.url)
            self.state.upsert_page(
                page_id=page_id_for_url(page.url),
                url=page.url,
                title=(fetched.title if fetched else "") or (existing or {}).get("title", ""),
                primary_tree_id=assignment.primary_tree_id,
                cross_tree_ids=assignment.cross_tree_ids,
                subtree_path=assignment.subtree_path,
                content_hash=(existing or {}).get("content_hash"),
                published_at=(existing or {}).get("published_at"),
                state=(existing or {}).get("state", PageState.NEW.value),
                active=True,
                first_seen=(existing or {}).get("first_seen", now),
                parent_url=page.parent_url,
                depth=page.depth,
                artifact_dir=(existing or {}).get("artifact_dir"),
            )
        return self.discovery_engine.report(self._last_discovery).to_dict()

    def sync(self) -> dict[str, Any]:
        if self._native:
            return self._native.call("sync")
        return _run(self.sync_async())

    async def sync_async(self) -> dict[str, Any]:
        if self._native:
            return await asyncio.to_thread(self._native.call, "sync")
        report = RunReport(uuid.uuid4().hex, self.config.site_id, utcnow())
        try:
            result = await self.discovery_engine.run()
            self._last_discovery = result
            report.discovered = len(result.pages)
            image_pipeline = ImagePipeline(self.config, self.state, self.artifacts)
            seen: set[str] = set()
            for discovered in result.pages:
                fetched = result.fetched[discovered.url]
                seen.add(discovered.url)
                try:
                    await self._sync_page(discovered, fetched, image_pipeline, report)
                except Exception as exc:  # noqa: BLE001 - isolate a failed page from the sync run
                    report.failed += 1
                    report.errors.append(f"{discovered.url}: {exc}")
            report.missing, report.tombstoned = self.state.mark_missing_except(
                seen, self.config.sync.tombstone_after_misses
            )
            for reference in self.state.expire_observations(
                self.config.identity.observation_retention_days
            ):
                if image_pipeline.vault:
                    image_pipeline.vault.delete(reference)
            report.ocr_calls += image_pipeline.stats.ocr_calls
            report.vlm_calls += image_pipeline.stats.vlm_calls
            report.cache_hits += image_pipeline.stats.cache_hits
            report.estimated_cost_usd = (
                report.vlm_calls * self.config.images.vlm_estimated_cost_per_call_usd
            )
            self.artifacts.write_tree_manifests(
                self.state.pages(active_only=True), utcnow().isoformat()
            )
        finally:
            report.finish()
            report_data = report.to_dict()
            self.state.save_run(report_data)
            self.artifacts.write_run_manifest(report_data)
            await self._close_owned_crawler()
        return report.to_dict()

    async def _sync_page(
        self, discovered, fetched, image_pipeline: ImagePipeline, report: RunReport
    ) -> None:
        url = discovered.url
        page_id = page_id_for_url(url)
        existing = self.state.page_by_url(url)
        assignment = self.assigner.assign(url)
        if fetched.error or fetched.soft_404 or fetched.status_code >= 400:
            report.failed += 1
            return
        if (
            self.config.bootstrap_since
            and fetched.published_at
            and fetched.published_at.date() < self.config.bootstrap_since
            and not (existing or {}).get("content_hash")
        ):
            report.skipped += 1
            return
        content_hash = normalized_content_hash(fetched.markdown, fetched.title)
        fingerprints = await image_pipeline.fingerprints(
            fetched.images, self.state.asset_fingerprints_for_page(page_id)
        )
        version = hashlib.sha256(
            f"{content_hash}\n{json.dumps(fingerprints, sort_keys=True)}".encode()
        ).hexdigest()
        previous_hash = (existing or {}).get("content_hash")
        moved = bool(existing and existing["primary_tree_id"] != assignment.primary_tree_id)
        if previous_hash == version and not moved:
            report.unchanged += 1
            self.state.upsert_page(
                page_id=page_id,
                url=url,
                title=fetched.title,
                primary_tree_id=assignment.primary_tree_id,
                cross_tree_ids=assignment.cross_tree_ids,
                subtree_path=assignment.subtree_path,
                content_hash=version,
                published_at=fetched.published_at.isoformat() if fetched.published_at else None,
                state=PageState.UNCHANGED.value,
                active=True,
                first_seen=existing["first_seen"],
                parent_url=discovered.parent_url,
                depth=discovered.depth,
                artifact_dir=existing["artifact_dir"],
            )
            report.cache_hits += 1
            return

        state = PageState.MOVED if moved else PageState.UPDATED if previous_hash else PageState.NEW
        if state is PageState.NEW:
            report.new += 1
        elif state is PageState.MOVED:
            report.moved += 1
        else:
            report.updated += 1
        if previous_hash:
            self.state.invalidate_page_identities(page_id)
        manifest = {
            "site_id": self.config.site_id,
            "page_id": page_id,
            "source_url": url,
            "content_hash": version,
            "title": fetched.title,
            "published_at": fetched.published_at.isoformat() if fetched.published_at else None,
            "primary_tree_id": assignment.primary_tree_id,
            "cross_tree_ids": list(assignment.cross_tree_ids),
            "subtree_path": assignment.subtree_path,
            "links": list(fetched.links),
            "images": [
                {
                    "url": item.url,
                    "alt": item.alt,
                    "context": item.context,
                    "sha256": fingerprints.get(item.url),
                }
                for item in fetched.images
            ],
            "fetched_at": utcnow().isoformat(),
        }
        artifact_dir = self.artifacts.write_page_version(
            page_id,
            version,
            raw_html=fetched.raw_html,
            clean_markdown=fetched.markdown,
            manifest=manifest,
            visual_pdf=fetched.pdf_bytes,
        )
        self.state.upsert_page(
            page_id=page_id,
            url=url,
            title=fetched.title,
            primary_tree_id=assignment.primary_tree_id,
            cross_tree_ids=assignment.cross_tree_ids,
            subtree_path=assignment.subtree_path,
            content_hash=version,
            published_at=fetched.published_at.isoformat() if fetched.published_at else None,
            state=state.value,
            active=True,
            first_seen=(existing or {}).get("first_seen", utcnow().isoformat()),
            parent_url=discovered.parent_url,
            depth=discovered.depth,
            artifact_dir=str(artifact_dir),
        )

        event_id = f"event-{page_id}"
        blocks = chunk_markdown(
            fetched.markdown,
            page_id=page_id,
            version=version,
            url=url,
            assignment=assignment,
            config=self.config.processing,
            published_at=fetched.published_at,
        )
        image_vectors: dict[str, list[float]] = {}
        asset_ids: list[str] = []
        for image_ref in fetched.images:
            asset, observations = await image_pipeline.process(
                image_ref, page_id=page_id, version=version, event_id=event_id
            )
            if not asset:
                continue
            asset_ids.append(asset.asset_id)
            report.assets += 1
            self.state.upsert_asset(
                asset.asset_id,
                asset.url,
                asset.sha256,
                str(asset.object_path),
                asset.mime_type,
                page_id,
                version,
                event_id,
                asset.etag,
                asset.last_modified,
            )
            image_vectors[asset.asset_id] = asset.image_vector or []
            asset_text = "\n".join(
                filter(
                    None,
                    (
                        image_ref.alt,
                        image_ref.context,
                        asset.text,
                        asset.vision.summary if asset.vision else "",
                    ),
                )
            )
            asset_text = asset_text or f"Image from: {fetched.title}"
            block_id = hashlib.sha256(f"{page_id}:{version}:{asset.asset_id}".encode()).hexdigest()[
                :24
            ]
            blocks.append(
                ContentBlock(
                    block_id,
                    page_id,
                    version,
                    assignment.primary_tree_id,
                    "image",
                    asset_text,
                    len(blocks),
                    url,
                    asset_id=asset.asset_id,
                    modality="image",
                    published_at=fetched.published_at.isoformat() if fetched.published_at else None,
                    subtree_path=assignment.subtree_path,
                    cross_tree_ids=assignment.cross_tree_ids,
                )
            )
            for observation in observations:
                self.state.add_face_observation(observation)
        if asset_ids:
            self.state.upsert_event(
                EventRecord(
                    event_id,
                    fetched.title,
                    url,
                    assignment.primary_tree_id,
                    page_id,
                    version,
                    fetched.published_at,
                    "",
                    tuple(asset_ids),
                )
            )

        for link in fetched.links:
            document = await self.documents.process(link)
            if not document or not document[1]:
                continue
            digest, markdown, _ = document
            document_blocks = chunk_markdown(
                markdown,
                page_id=page_id,
                version=version,
                url=link,
                assignment=assignment,
                config=self.config.processing,
                published_at=fetched.published_at,
            )
            for block in document_blocks:
                block.asset_id = f"document-{digest[:20]}"
                block.modality = "document"
                block.block_id = hashlib.sha256(f"{block.block_id}:{digest}".encode()).hexdigest()[
                    :24
                ]
            blocks.extend(document_blocks)
        report.parsed += 1
        report.indexed += self.index.replace_page(blocks, image_vectors, page_id=page_id)

    def export_tree(self, tree_id: str, format: str = "pdf") -> Path:
        if format.lower() != "pdf":
            raise ValueError("Only PDF export is supported")
        if self._native:
            return Path(self._native.call("export-tree", tree_id)["path"])
        return _run(self.export_tree_async(tree_id))

    async def export_tree_async(self, tree_id: str) -> Path:
        if self._native:
            result = await asyncio.to_thread(self._native.call, "export-tree", tree_id)
            return Path(result["path"])
        try:
            return await TreeExporter(self.state, self.artifacts, self.crawler).export_pdf(tree_id)
        finally:
            await self._close_owned_crawler()

    async def _close_owned_crawler(self) -> None:
        if not self._owns_crawler:
            return
        await self.crawler.close()
        self.crawler = make_crawler(self.config)
        self.discovery_engine.crawler = self.crawler

    async def aclose(self) -> None:
        """Close an injected or framework-owned crawler when using the async interface."""
        await self.crawler.close()

    def status(self) -> dict[str, Any]:
        if self._native:
            return self._native.call("status")
        pages = self.state.pages()
        status = SiteStatus(
            self.config.site_id,
            len(pages),
            sum(int(row["active"]) for row in pages),
            dict(Counter(row["state"] for row in pages)),
            dict(Counter(row["primary_tree_id"] for row in pages if row["active"])),
            self.state.latest_run(),
        )
        return status.to_dict()

    def search(self, query: str, *, tree_ids: tuple[str, ...], limit: int = 10):
        if self._native:
            return self._native.search(query, tree_ids, limit)
        return self.index.search(query, tree_ids=tree_ids, limit=limit)

    def search_image(
        self, image: bytes | str | Path, *, tree_ids: tuple[str, ...], limit: int = 10
    ):
        data = Path(image).read_bytes() if isinstance(image, (str, Path)) else image
        vector, ocr_text = ImageQueryEncoder(self.config).encode(data)
        return self.index.search_image(vector, ocr_text=ocr_text, tree_ids=tree_ids, limit=limit)

    def register_person(self, person: PersonRecord, actor: str) -> None:
        self.state.register_person(person, actor)

    def create_identity_candidate(self, link: IdentityLink, actor: str) -> None:
        self.state.create_identity_candidate(link, actor)

    def review_identity(self, link_id: str, status: IdentityLinkStatus, reviewer: str) -> None:
        self.state.review_identity(link_id, status, reviewer)

    def event_identities(self, event_id: str, actor: str = "public") -> list[dict[str, Any]]:
        return self.state.public_identities_for_event(event_id, actor)

    def event_images(self, event_id_or_title: str) -> list[dict[str, Any]]:
        return self.state.event_images(event_id_or_title)

    def person_images(self, person_id: str, actor: str = "public") -> list[dict[str, Any]]:
        return self.state.confirmed_images_for_person(person_id, actor)

    def identity_review_queue(self, actor: str) -> list[dict[str, Any]]:
        return self.state.identity_review_queue(actor)

    def revoke_person(self, person_id: str, actor: str) -> None:
        references = self.state.revoke_person(person_id, actor)
        if references:
            if not self.config.identity.enabled:
                raise RuntimeError("Identity storage is disabled")
            vault = SecureTemplateVault(
                self.config.site_dir / "biometric-vault", self.config.identity.encryption_key_env
            )
            for reference in references:
                vault.delete(reference)

    def validate(self, *, pull_models: bool = False) -> list[str]:
        if self._native:
            return list(self._native.call("validate", pull_models=pull_models)["issues"])
        issues = []
        tree_ids = [tree.tree_id for tree in self.config.trees]
        if len(tree_ids) != len(set(tree_ids)):
            issues.append("tree_id values must be unique")
        if self.config.identity.public_identity_search:
            issues.append("public_identity_search must remain disabled for the public demo")
        if self.config.identity.allow_upload_identification:
            issues.append("allow_upload_identification is prohibited")
        if self.config.identity.enabled and not self.config.identity.require_authorization:
            issues.append("identity processing requires authorization gating")
        if self.config.identity.enabled and not self.config.identity.require_admin_confirmation:
            issues.append("identity publication requires admin confirmation")
        if (
            self.config.identity.enabled
            and self.config.identity.face_detector != "none"
            and not self.config.identity.corpus_authorization_evidence
        ):
            issues.append("face processing requires corpus_authorization_evidence")
        if (
            self.config.identity.enabled
            and self.config.identity.face_detector != "none"
            and not self.config.identity.encrypted_store
        ):
            issues.append("face processing requires encrypted_store")
        if self.config.crawl.provider not in {"auto", "http", "crawl4ai", "rust"}:
            issues.append(f"unsupported crawl provider: {self.config.crawl.provider}")
        if self.config.index.provider not in {"sqlite", "qdrant"}:
            issues.append(f"unsupported index provider: {self.config.index.provider}")
        if self.config.index.text_embedding_provider not in {
            "hash",
            "sentence_transformers",
            "fastembed",
        }:
            issues.append(
                f"unsupported text embedding provider: {self.config.index.text_embedding_provider}"
            )
        if self.config.images.embedding_provider not in {"histogram", "clip", "fastembed"}:
            issues.append(
                f"unsupported image embedding provider: {self.config.images.embedding_provider}"
            )
        if self.config.images.ocr_provider not in {"none", "auto", "paddle", "rapidocr_onnx"}:
            issues.append(f"unsupported OCR provider: {self.config.images.ocr_provider}")
        if self.config.images.vlm_enabled and self.config.images.vlm_provider != "openai":
            issues.append(f"unsupported VLM provider: {self.config.images.vlm_provider}")
        if self.config.identity.face_detector not in {"none", "opencv"}:
            issues.append(f"unsupported face detector: {self.config.identity.face_detector}")
        return issues
