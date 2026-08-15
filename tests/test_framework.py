from __future__ import annotations

import io
from datetime import date, datetime, timezone

import pytest
from PIL import Image

from mmrag_ingest.config import (
    CrawlConfig,
    DiscoveryConfig,
    IdentityConfig,
    ImageConfig,
    SiteConfig,
    TreeRule,
)
from mmrag_ingest.engine import IngestionEngine
from mmrag_ingest.images import ImagePipeline
from mmrag_ingest.indexing import LocalVectorIndex
from mmrag_ingest.models import (
    AuthorizationStatus,
    ContentBlock,
    FaceObservation,
    FetchedPage,
    IdentityLink,
    IdentityLinkStatus,
    ImageReference,
    PersonRecord,
    VisionResult,
)
from mmrag_ingest.state import StateStore
from mmrag_ingest.storage import ArtifactStore
from mmrag_ingest.tree import TreeAssigner


class FakeCrawler:
    def __init__(self, pages: dict[str, FetchedPage]):
        self.pages = pages
        self.calls: list[tuple[str, bool]] = []

    async def fetch(self, url: str, *, capture_pdf: bool = False) -> FetchedPage:
        self.calls.append((url, capture_pdf))
        return self.pages.get(url, FetchedPage(url, 404, soft_404=True))

    async def close(self) -> None:
        return None


def config(tmp_path, *, identity: bool = False) -> SiteConfig:
    return SiteConfig(
        site_id="fixture",
        root_urls=("https://fixture.test/vn",),
        allowed_domains=("fixture.test",),
        data_dir=tmp_path,
        bootstrap_since=date(2022, 1, 1),
        trees=(
            TreeRule(
                "tuyen_sinh",
                "Tuyển sinh",
                roots=("/vn/tuyen-sinh",),
                cross_include=("*hoc-phi*",),
                priority=20,
            ),
            TreeRule(
                "tin_tuc",
                "Tin tức",
                roots=("/vn/tin-tuc",),
                cross_include=("*hoc-phi*",),
                priority=10,
            ),
        ),
        discovery=DiscoveryConfig(prefer_sitemap=False, max_depth=8, max_pages=50),
        crawl=CrawlConfig(provider="http", requests_per_second=0, retries=0),
        images=ImageConfig(enabled=False, ocr_provider="none", vlm_enabled=False),
        identity=IdentityConfig(enabled=identity, face_detector="none"),
    )


def page(url: str, text: str, *, links=(), published=None, soft=False) -> FetchedPage:
    return FetchedPage(
        url,
        200,
        raw_html=f"<html><title>{text}</title><p>{text}</p></html>",
        markdown=text,
        title=text,
        published_at=published,
        links=tuple(links),
        soft_404=soft,
    )


def test_tree_assignment_has_one_primary_and_cross_links(tmp_path):
    assigned = TreeAssigner(config(tmp_path)).assign("https://fixture.test/vn/tuyen-sinh/hoc-phi")
    assert assigned.primary_tree_id == "tuyen_sinh"
    assert assigned.cross_tree_ids == ("tin_tuc",)


def test_document_parser_environment_override(tmp_path, monkeypatch):
    config_path = tmp_path / "site.yaml"
    config_path.write_text(
        "site_id: fixture\nroot_urls: [https://fixture.test]\n"
        "allowed_domains: [fixture.test]\nprocessing:\n  document_parser: lite\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MMRAG_DOCUMENT_PARSER", "docling")

    loaded = SiteConfig.load(config_path)

    assert loaded.processing.document_parser == "docling"


def test_document_parser_rejects_unknown_backend(tmp_path):
    config_path = tmp_path / "site.yaml"
    config_path.write_text(
        "site_id: fixture\nroot_urls: [https://fixture.test]\n"
        "allowed_domains: [fixture.test]\nprocessing:\n  document_parser: unknown\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="document_parser"):
        SiteConfig.load(config_path)


def test_incremental_sync_bootstrap_is_lower_bound_and_cache_hit(tmp_path):
    root = "https://fixture.test/vn"
    admissions = "https://fixture.test/vn/tuyen-sinh/hoc-phi"
    old = "https://fixture.test/vn/tin-tuc/old"
    future = "https://fixture.test/vn/tin-tuc/new"
    crawler = FakeCrawler(
        {
            root: page(root, "Root", links=(admissions, old)),
            admissions: page(
                admissions, "Học phí 2026", published=datetime(2026, 1, 2, tzinfo=timezone.utc)
            ),
            old: page(old, "Old", published=datetime(2021, 1, 1, tzinfo=timezone.utc)),
        }
    )
    engine = IngestionEngine(config(tmp_path), crawler)
    first = engine.sync()
    assert first["new"] == 2
    assert first["skipped"] == 1
    assert first["parsed"] == 2
    assert (tmp_path / "fixture" / "trees" / "tuyen_sinh" / "manifest.json").exists()

    second = engine.sync()
    assert second["unchanged"] == 2
    assert second["parsed"] == 0
    assert second["ocr_calls"] == second["vlm_calls"] == 0

    crawler.pages[root] = page(root, "Root updated", links=(admissions, old, future))
    crawler.pages[future] = page(
        future, "A newly published page", published=datetime(2027, 5, 1, tzinfo=timezone.utc)
    )
    third = engine.sync()
    assert third["new"] == 1
    assert engine.state.page_by_url(future)["active"] == 1


def test_missing_requires_three_syncs_before_tombstone(tmp_path):
    root = "https://fixture.test/vn"
    child = "https://fixture.test/vn/tin-tuc/item"
    crawler = FakeCrawler(
        {
            root: page(root, "root", links=(child,)),
            child: page(child, "item", published=datetime(2024, 1, 1, tzinfo=timezone.utc)),
        }
    )
    engine = IngestionEngine(config(tmp_path), crawler)
    engine.sync()
    crawler.pages[root] = page(root, "root without child")
    one = engine.sync()
    two = engine.sync()
    three = engine.sync()
    assert one["missing"] == 1
    assert two["missing"] == 1
    assert three["tombstoned"] == 1
    assert engine.state.page_by_url(child)["active"] == 0


def test_soft_404_never_enters_discovery(tmp_path):
    root = "https://fixture.test/vn"
    bad = "https://fixture.test/vn/tin-tuc/missing"
    crawler = FakeCrawler(
        {root: page(root, "root", links=(bad,)), bad: page(bad, "errUpdating", soft=True)}
    )
    engine = IngestionEngine(config(tmp_path), crawler)
    report = engine.discover()
    assert report["discovered"] == 1
    assert report["rejected"] == 1


def test_public_identity_requires_authorization_and_confirmation_and_revocation(tmp_path):
    engine = IngestionEngine(config(tmp_path), FakeCrawler({}))
    observation = FaceObservation(
        "obs",
        "asset",
        "https://fixture.test/a.jpg",
        "page",
        "v1",
        "event",
        (1, 2, 3, 4),
        "anon",
        0.9,
    )
    engine.state.add_face_observation(observation)
    pending = PersonRecord("p1", "Nguyễn A", "https://fixture.test/profile/a")
    engine.register_person(pending, "admin")
    link = IdentityLink("link", "obs", "p1", "profile+event")
    with pytest.raises(PermissionError):
        engine.create_identity_candidate(link, "machine")

    approved = PersonRecord(
        "p1",
        "Nguyễn A",
        "https://fixture.test/profile/a",
        authorization_status=AuthorizationStatus.AUTHORIZED,
        authorization_scope="site event photos",
        authorization_evidence="consent://record/1",
        approved_by="admin",
        approved_at=datetime.now(timezone.utc),
    )
    engine.register_person(approved, "admin")
    engine.create_identity_candidate(link, "machine")
    assert engine.event_identities("event") == []
    engine.review_identity("link", IdentityLinkStatus.CONFIRMED, "reviewer")
    assert engine.event_identities("event")[0]["display_name"] == "Nguyễn A"
    engine.revoke_person("p1", "privacy-admin")
    assert engine.event_identities("event") == []


def test_retrieval_requires_tree_filter_and_does_not_cross_tree(tmp_path):
    cfg = config(tmp_path)
    state = StateStore(cfg.site_dir / "index.sqlite3")
    index = LocalVectorIndex(cfg, state)
    block = ContentBlock(
        "b", "p", "v", "tuyen_sinh", "section", "Học phí ngành CNTT", 0, "https://fixture.test/a"
    )
    index.replace_page([block])
    with pytest.raises(ValueError):
        index.search("học phí", tree_ids=())
    assert index.search("học phí", tree_ids=("tin_tuc",)) == []
    assert index.search("học phí", tree_ids=("tuyen_sinh",))[0].page_id == "p"


def test_validation_rejects_public_face_identification_flags(tmp_path):
    cfg = config(tmp_path)
    cfg.identity.public_identity_search = True
    cfg.identity.allow_upload_identification = True
    issues = IngestionEngine(cfg, FakeCrawler({})).validate()
    assert any("public_identity_search" in issue for issue in issues)
    assert any("allow_upload_identification" in issue for issue in issues)


def test_page_change_moves_identity_to_recheck_and_stale_observation_cannot_confirm(tmp_path):
    engine = IngestionEngine(config(tmp_path), FakeCrawler({}))
    person = PersonRecord(
        "p1",
        "Nguyễn A",
        "https://fixture.test/profile/a",
        authorization_status=AuthorizationStatus.AUTHORIZED,
        authorization_evidence="consent://record/1",
    )
    engine.register_person(person, "admin")
    engine.state.add_face_observation(
        FaceObservation(
            "obs", "asset", "https://fixture.test/a.jpg", "page", "v1", "event", (1, 2, 3, 4)
        )
    )
    engine.create_identity_candidate(IdentityLink("link", "obs", "p1", "context"), "machine")
    engine.review_identity("link", IdentityLinkStatus.CONFIRMED, "reviewer")
    engine.state.invalidate_page_identities("page")
    queue = engine.identity_review_queue("reviewer")
    assert queue[0]["link_id"] == "link"
    assert engine.event_identities("event") == []
    with pytest.raises(PermissionError):
        engine.review_identity("link", IdentityLinkStatus.CONFIRMED, "reviewer")


def test_media_fingerprint_change_versions_page_without_markdown_change(tmp_path, monkeypatch):
    root = "https://fixture.test/vn"
    image = ImageReference("https://fixture.test/media/poster.jpg", alt="poster")
    fetched = page(root, "same text")
    fetched.images = (image,)
    crawler = FakeCrawler({root: fetched})
    engine = IngestionEngine(config(tmp_path), crawler)
    fingerprints = iter(
        (
            {image.url: "a" * 64},
            {image.url: "b" * 64},
        )
    )

    async def fake_fingerprints(self, references, known):
        return next(fingerprints)

    async def skip_processing(self, reference, *, page_id, version, event_id):
        return None, []

    monkeypatch.setattr(ImagePipeline, "fingerprints", fake_fingerprints)
    monkeypatch.setattr(ImagePipeline, "process", skip_processing)
    first = engine.sync()
    first_version = engine.state.page_by_url(root)["content_hash"]
    second = engine.sync()
    second_version = engine.state.page_by_url(root)["content_hash"]
    assert first["new"] == 1
    assert second["updated"] == 1
    assert first_version != second_version


def test_external_links_are_metadata_only_and_never_fetched(tmp_path):
    root = "https://fixture.test/vn"
    external = "https://outside.test/profile"
    crawler = FakeCrawler({root: page(root, "root", links=(external,))})
    report = IngestionEngine(config(tmp_path), crawler).discover()
    assert report["external_links"] == 1
    assert [call[0] for call in crawler.calls] == [root]


@pytest.mark.asyncio
async def test_poster_ocr_vlm_fallback_and_processor_cache(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    cfg.images.enabled = True
    cfg.images.min_width = cfg.images.min_height = 1
    state = StateStore(cfg.site_dir / "images.sqlite3")
    pipeline = ImagePipeline(cfg, state, ArtifactStore(cfg.site_dir))

    class FakeOCR:
        processor_id = "fake-ocr:v1"

        def read(self, image):
            return "Lịch thi", 0.4

    class FakeVision:
        processor_id = "fake-vision"

        def analyze(self, image, context):
            return VisionResult("schedule", "Lịch thi", "Lịch thi học kỳ", confidence=0.9)

    buffer = io.BytesIO()
    Image.new("RGB", (200, 200), "white").save(buffer, format="PNG")

    async def fake_download(url):
        return buffer.getvalue(), {"etag": '"v1"'}

    pipeline.ocr = FakeOCR()
    pipeline.vision = FakeVision()
    monkeypatch.setattr(pipeline, "_download", fake_download)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    reference = ImageReference("https://fixture.test/media/poster.png", alt="poster lịch thi")
    first, _ = await pipeline.process(reference, page_id="p", version="v", event_id="e")
    second, _ = await pipeline.process(reference, page_id="p", version="v", event_id="e")
    assert first and first.text == "Lịch thi" and first.vision
    assert second and second.vision
    assert pipeline.stats.ocr_calls == 1
    assert pipeline.stats.vlm_calls == 1
    assert pipeline.stats.cache_hits >= 3


@pytest.mark.asyncio
async def test_decorative_logo_is_removed_before_download(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    cfg.images.enabled = True
    pipeline = ImagePipeline(
        cfg, StateStore(cfg.site_dir / "logo.sqlite3"), ArtifactStore(cfg.site_dir)
    )

    async def should_not_download(url):
        raise AssertionError("decorative asset should be filtered before download")

    monkeypatch.setattr(pipeline, "_download", should_not_download)
    asset, observations = await pipeline.process(
        ImageReference("https://fixture.test/assets/site-logo.png"),
        page_id="p",
        version="v",
        event_id=None,
    )
    assert asset is None and observations == []
