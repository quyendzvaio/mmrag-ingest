from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml


def _tuple(value: Any) -> tuple:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        return (value,)
    return tuple(value)


@dataclass(slots=True)
class TreeRule:
    tree_id: str
    label: str = ""
    roots: tuple[str, ...] = ()
    include: tuple[str, ...] = ()
    cross_include: tuple[str, ...] = ()
    priority: int = 0
    subtrees: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TreeRule:
        return cls(
            tree_id=data["tree_id"],
            label=data.get("label", data["tree_id"]),
            roots=_tuple(data.get("roots")),
            include=_tuple(data.get("include")),
            cross_include=_tuple(data.get("cross_include")),
            priority=int(data.get("priority", 0)),
            subtrees={key: _tuple(value) for key, value in data.get("subtrees", {}).items()},
        )


@dataclass(slots=True)
class DiscoveryConfig:
    sitemap_paths: tuple[str, ...] = ("/sitemap.xml", "/sitemap_index.xml")
    max_depth: int = 128
    max_pages: int = 5000
    prefer_sitemap: bool = True
    follow_pagination: bool = True


@dataclass(slots=True)
class CrawlConfig:
    provider: str = "auto"
    requests_per_second: float = 0.75
    concurrency: int = 2
    timeout_seconds: float = 30.0
    retries: int = 3
    user_agent: str = "mmrag-ingest/0.1 (+https://example.invalid/contact)"
    check_robots: bool = True
    scan_full_page: bool = True
    wait_for_images: bool = True
    content_selector: str | None = None
    excluded_selector: str | None = None
    soft_404_patterns: tuple[str, ...] = (
        "errUpdating",
        "Dữ liệu đang được cập nhật",
        "404 - File or directory not found",
    )
    strategy: str = "http_first"


@dataclass(slots=True)
class BrowserConfig:
    backend: str = "obscura_cdp"
    cdp_url: str = "http://obscura:9222"
    socket: Path = Path("/tmp/mmrag-workers/browser.sock")


@dataclass(slots=True)
class WorkerConfig:
    enabled: bool = True
    autostart: bool = True
    python: str = "python3"
    socket_dir: Path = Path("/tmp/mmrag-workers")
    lease_seconds: int = 300
    max_attempts: int = 3


@dataclass(slots=True)
class RuntimeConfig:
    core: str = "auto"
    shadow_compare: bool = False


@dataclass(slots=True)
class ImageConfig:
    enabled: bool = True
    min_width: int = 160
    min_height: int = 120
    max_inference_edge: int = 1600
    ocr_provider: str = "auto"
    ocr_confidence_threshold: float = 0.80
    embedding_provider: str = "histogram"
    clip_model: str = "sentence-transformers/clip-ViT-B-32"
    vlm_provider: str = "openai"
    vlm_model: str = "gpt-4.1"
    vlm_enabled: bool = False
    vlm_prompt_version: str = "vision-v1"
    vlm_estimated_cost_per_call_usd: float = 0.0
    exclude_patterns: tuple[str, ...] = (
        "*/dnn/*",
        "*logo*",
        "*favicon*",
        "*icon*",
        "*/assets/*",
    )


@dataclass(slots=True)
class ProcessingConfig:
    docling_enabled: bool = True
    document_parser: str = "lite"
    render_visual_pages: bool = False
    chunk_size: int = 1600
    chunk_overlap: int = 200
    download_documents: bool = True
    max_asset_bytes: int = 50_000_000
    document_extensions: tuple[str, ...] = (
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
    )
    archive_extensions: tuple[str, ...] = (".rar", ".zip", ".7z")


@dataclass(slots=True)
class SyncConfig:
    tombstone_after_misses: int = 3
    daily_trees: tuple[str, ...] = ("tin_tuc", "thong_bao_ke_hoach", "tuyen_sinh")
    weekly_trees: tuple[str, ...] = ("dao_tao", "khoa", "gioi_thieu")
    deep_reconciliation_days: int = 30


@dataclass(slots=True)
class IndexConfig:
    provider: str = "sqlite"
    qdrant_url: str = "http://qdrant:6334"
    text_embedding_provider: str = "hash"
    text_embedding_model: str = "intfloat/multilingual-e5-small"
    text_dimensions: int = 384
    image_dimensions: int = 192
    collection: str = "mmrag"


@dataclass(slots=True)
class IdentityConfig:
    enabled: bool = False
    face_detector: str = "none"
    require_authorization: bool = True
    require_admin_confirmation: bool = True
    encrypted_store: bool = True
    encryption_key_env: str = "MMRAG_BIOMETRIC_KEY"
    observation_retention_days: int = 90
    clustering_distance_threshold: float = 0.32
    public_identity_search: bool = False
    allow_upload_identification: bool = False
    corpus_authorization_evidence: str = ""


@dataclass(slots=True)
class SiteConfig:
    site_id: str
    root_urls: tuple[str, ...]
    allowed_domains: tuple[str, ...]
    trees: tuple[TreeRule, ...] = ()
    excluded_url_patterns: tuple[str, ...] = (
        "*/tags*",
        "*/search*",
        "*/content/*",
        "*/dnn/*",
        "mailto:*",
        "javascript:*",
    )
    bootstrap_since: date | None = None
    language: str = "vi"
    data_dir: Path = Path("data")
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    crawl: CrawlConfig = field(default_factory=CrawlConfig)
    images: ImageConfig = field(default_factory=ImageConfig)
    processing: ProcessingConfig = field(default_factory=ProcessingConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    index: IndexConfig = field(default_factory=IndexConfig)
    identity: IdentityConfig = field(default_factory=IdentityConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    workers: WorkerConfig = field(default_factory=WorkerConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)

    def __post_init__(self) -> None:
        if not self.site_id or not self.site_id.replace("-", "_").isalnum():
            raise ValueError("site_id must contain only letters, numbers, '-' or '_'")
        if not self.root_urls:
            raise ValueError("root_urls cannot be empty")
        if not self.allowed_domains:
            raise ValueError("allowed_domains cannot be empty")
        if self.processing.document_parser not in {"lite", "docling"}:
            raise ValueError("processing.document_parser must be 'lite' or 'docling'")

    @property
    def site_dir(self) -> Path:
        return self.data_dir / self.site_id

    @classmethod
    def from_dict(cls, data: dict[str, Any], base_dir: Path | None = None) -> SiteConfig:
        bootstrap = data.get("bootstrap_since")
        if isinstance(bootstrap, str):
            bootstrap = date.fromisoformat(bootstrap)
        data_dir = Path(data.get("data_dir", "data"))
        if base_dir and not data_dir.is_absolute():
            data_dir = (base_dir / data_dir).resolve()
        discovery_data = dict(data.get("discovery", {}))
        if "sitemap_paths" in discovery_data:
            discovery_data["sitemap_paths"] = _tuple(discovery_data["sitemap_paths"])
        crawl_data = dict(data.get("crawl", {}))
        if "soft_404_patterns" in crawl_data:
            crawl_data["soft_404_patterns"] = _tuple(crawl_data["soft_404_patterns"])
        image_data = dict(data.get("images", {}))
        if "exclude_patterns" in image_data:
            image_data["exclude_patterns"] = _tuple(image_data["exclude_patterns"])
        processing_data = dict(data.get("processing", {}))
        for key in ("document_extensions", "archive_extensions"):
            if key in processing_data:
                processing_data[key] = _tuple(processing_data[key])
        sync_data = dict(data.get("sync", {}))
        for key in ("daily_trees", "weekly_trees"):
            if key in sync_data:
                sync_data[key] = _tuple(sync_data[key])
        browser_data = dict(data.get("browser", {}))
        if "socket" in browser_data:
            browser_data["socket"] = Path(browser_data["socket"])
        worker_data = dict(data.get("workers", {}))
        if "socket_dir" in worker_data:
            worker_data["socket_dir"] = Path(worker_data["socket_dir"])
        return cls(
            site_id=data["site_id"],
            root_urls=_tuple(data["root_urls"]),
            allowed_domains=_tuple(data.get("allowed_domains"))
            or tuple({urlparse(url).hostname or "" for url in data["root_urls"]}),
            trees=tuple(TreeRule.from_dict(item) for item in data.get("trees", [])),
            excluded_url_patterns=_tuple(data.get("excluded_url_patterns"))
            or cls.__dataclass_fields__["excluded_url_patterns"].default,
            bootstrap_since=bootstrap,
            language=data.get("language", "vi"),
            data_dir=data_dir,
            discovery=DiscoveryConfig(**discovery_data),
            crawl=CrawlConfig(**crawl_data),
            images=ImageConfig(**image_data),
            processing=ProcessingConfig(**processing_data),
            sync=SyncConfig(**sync_data),
            index=IndexConfig(**data.get("index", {})),
            identity=IdentityConfig(**data.get("identity", {})),
            browser=BrowserConfig(**browser_data),
            workers=WorkerConfig(**worker_data),
            runtime=RuntimeConfig(**data.get("runtime", {})),
        )

    @classmethod
    def load(cls, path: str | Path) -> SiteConfig:
        config_path = Path(path).resolve()
        with config_path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        parser = os.getenv("MMRAG_DOCUMENT_PARSER", "").strip().lower()
        if parser:
            data.setdefault("processing", {})["document_parser"] = parser
        return cls.from_dict(data, base_dir=config_path.parent)

    def to_dict(self) -> dict[str, Any]:
        def convert(value: Any) -> Any:
            if dataclasses.is_dataclass(value):
                return {
                    field.name: convert(getattr(value, field.name))
                    for field in dataclasses.fields(value)
                }
            if isinstance(value, tuple):
                return [convert(item) for item in value]
            if isinstance(value, Path):
                return str(value)
            if isinstance(value, date):
                return value.isoformat()
            if isinstance(value, dict):
                return {key: convert(item) for key, item in value.items()}
            return value

        return convert(self)

    def dump(self, path: str | Path) -> Path:
        output = Path(path)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as handle:
            yaml.safe_dump(self.to_dict(), handle, allow_unicode=True, sort_keys=False)
        return output

    @classmethod
    def propose(cls, root_url: str, data_dir: str | Path = "data") -> SiteConfig:
        parsed = urlparse(root_url)
        host = parsed.hostname
        if not host:
            raise ValueError(f"Invalid root URL: {root_url}")
        site_id = host.split(".")[0].replace("-", "_") or "site"
        return cls(
            site_id=site_id,
            root_urls=(root_url,),
            allowed_domains=(host,),
            data_dir=Path(data_dir),
            trees=(),
        )
