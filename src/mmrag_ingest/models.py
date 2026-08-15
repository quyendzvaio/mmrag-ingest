from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PageState(str, Enum):
    NEW = "new"
    UNCHANGED = "unchanged"
    UPDATED = "updated"
    MOVED = "moved"
    MISSING = "missing"
    TOMBSTONED = "tombstoned"
    SKIPPED = "skipped"
    FAILED = "failed"


class AuthorizationStatus(str, Enum):
    PENDING = "pending"
    AUTHORIZED = "authorized"
    REVOKED = "revoked"


class IdentityLinkStatus(str, Enum):
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


@dataclass(slots=True)
class DiscoveredPage:
    url: str
    parent_url: str | None = None
    depth: int = 0
    source: str = "link"
    title_hint: str | None = None


@dataclass(slots=True)
class TreeAssignment:
    primary_tree_id: str
    cross_tree_ids: tuple[str, ...] = ()
    subtree_path: str = ""
    reason: str = "fallback"


@dataclass(slots=True)
class ImageReference:
    url: str
    alt: str = ""
    context: str = ""
    width: int | None = None
    height: int | None = None


@dataclass(slots=True)
class FetchedPage:
    url: str
    status_code: int
    raw_html: str = ""
    markdown: str = ""
    title: str = ""
    published_at: datetime | None = None
    links: tuple[str, ...] = ()
    images: tuple[ImageReference, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)
    pdf_bytes: bytes | None = None
    error: str | None = None
    soft_404: bool = False


@dataclass(slots=True)
class ContentBlock:
    block_id: str
    page_id: str
    page_version: str
    tree_id: str
    block_type: str
    text: str
    order: int
    source_url: str
    heading_path: tuple[str, ...] = ()
    page_number: int | None = None
    asset_id: str | None = None
    modality: str = "text"
    published_at: str | None = None
    subtree_path: str = ""
    cross_tree_ids: tuple[str, ...] = ()
    pii_labels: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class VisionResult:
    image_type: str = "other"
    visible_text: str = ""
    summary: str = ""
    dates: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    confidence: float = 0.0
    processor_id: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ProcessedAsset:
    asset_id: str
    url: str
    sha256: str
    mime_type: str
    object_path: Path
    modality: str
    text: str = ""
    image_vector: list[float] | None = None
    vision: VisionResult | None = None
    skipped_reason: str | None = None
    etag: str | None = None
    last_modified: str | None = None


@dataclass(slots=True)
class DiscoveryReport:
    site_id: str
    discovered: int
    by_tree: dict[str, int]
    external_links: int = 0
    rejected: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RunReport:
    run_id: str
    site_id: str
    started_at: datetime
    finished_at: datetime | None = None
    discovered: int = 0
    new: int = 0
    unchanged: int = 0
    updated: int = 0
    moved: int = 0
    missing: int = 0
    tombstoned: int = 0
    skipped: int = 0
    failed: int = 0
    parsed: int = 0
    indexed: int = 0
    assets: int = 0
    ocr_calls: int = 0
    vlm_calls: int = 0
    cache_hits: int = 0
    estimated_cost_usd: float = 0.0
    errors: list[str] = field(default_factory=list)

    def finish(self) -> None:
        self.finished_at = utcnow()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["started_at"] = self.started_at.isoformat()
        data["finished_at"] = self.finished_at.isoformat() if self.finished_at else None
        return data


@dataclass(slots=True)
class SiteStatus:
    site_id: str
    total_pages: int
    active_pages: int
    by_state: dict[str, int]
    by_tree: dict[str, int]
    latest_run: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SearchHit:
    score: float
    text: str
    source_url: str
    tree_id: str
    page_id: str
    block_id: str
    modality: str = "text"
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PersonRecord:
    person_id: str
    display_name: str
    source_profile_url: str
    public_role: str = ""
    authorization_status: AuthorizationStatus = AuthorizationStatus.PENDING
    authorization_scope: str = ""
    authorization_evidence: str = ""
    approved_by: str | None = None
    approved_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(slots=True)
class EventRecord:
    event_id: str
    title: str
    source_url: str
    tree_id: str
    page_id: str
    page_version: str
    occurred_at: datetime | None = None
    location: str = ""
    image_asset_ids: tuple[str, ...] = ()
    active: bool = True


@dataclass(slots=True)
class FaceObservation:
    observation_id: str
    asset_id: str
    source_url: str
    page_id: str
    page_version: str
    event_id: str | None
    bbox: tuple[int, int, int, int]
    anonymous_cluster_id: str | None = None
    quality: float = 0.0
    template_ref: str | None = None
    active: bool = True


@dataclass(slots=True)
class IdentityLink:
    link_id: str
    observation_id: str
    person_id: str
    evidence_source: str
    status: IdentityLinkStatus = IdentityLinkStatus.CANDIDATE
    confidence: float | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    active: bool = True
