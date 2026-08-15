"""Public interface for mmrag-ingest."""

from .config import SiteConfig
from .engine import IngestionEngine
from .models import (
    DiscoveryReport,
    EventRecord,
    FaceObservation,
    IdentityLink,
    PersonRecord,
    RunReport,
    SearchHit,
    SiteStatus,
)

__all__ = [
    "DiscoveryReport",
    "EventRecord",
    "FaceObservation",
    "IdentityLink",
    "IngestionEngine",
    "PersonRecord",
    "RunReport",
    "SearchHit",
    "SiteConfig",
    "SiteStatus",
]

__version__ = "0.2.0"
