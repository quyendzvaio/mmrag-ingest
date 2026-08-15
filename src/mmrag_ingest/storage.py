from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


class ArtifactStore:
    """Content-addressed objects and immutable page-version artifacts."""

    def __init__(self, site_dir: Path):
        self.site_dir = site_dir
        self.objects_dir = site_dir / "objects"
        self.pages_dir = site_dir / "pages"
        self.exports_dir = site_dir / "exports"
        self.trees_dir = site_dir / "trees"
        self.runs_dir = site_dir / "runs"
        for directory in (
            self.objects_dir,
            self.pages_dir,
            self.exports_dir,
            self.trees_dir,
            self.runs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def put_object(self, data: bytes, suffix: str = "") -> tuple[str, Path]:
        digest = sha256_bytes(data)
        safe_suffix = suffix if suffix.startswith(".") else f".{suffix}" if suffix else ""
        path = self.objects_dir / digest[:2] / f"{digest}{safe_suffix.lower()}"
        if not path.exists():
            self._atomic_write(path, data)
        return digest, path

    def page_version_dir(self, page_id: str, content_hash: str) -> Path:
        path = self.pages_dir / page_id / content_hash
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_page_version(
        self,
        page_id: str,
        content_hash: str,
        *,
        raw_html: str,
        clean_markdown: str,
        manifest: dict[str, Any],
        visual_pdf: bytes | None = None,
    ) -> Path:
        directory = self.page_version_dir(page_id, content_hash)
        self._atomic_write(directory / "raw.html", raw_html.encode("utf-8"))
        self._atomic_write(directory / "clean.md", clean_markdown.encode("utf-8"))
        self._atomic_write(
            directory / "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
        )
        if visual_pdf is not None:
            self._atomic_write(directory / "visual.pdf", visual_pdf)
        (directory / "assets").mkdir(exist_ok=True)
        return directory

    def link_asset(self, page_id: str, version: str, object_path: Path, name: str) -> Path:
        target = self.page_version_dir(page_id, version) / "assets" / name
        if target.exists():
            return target
        try:
            target.symlink_to(object_path)
        except OSError:
            self._atomic_write(target, object_path.read_bytes())
        return target

    def write_tree_manifests(self, pages: list[dict[str, Any]], generated_at: str) -> None:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for page in pages:
            grouped.setdefault(page["primary_tree_id"], []).append(
                {
                    "page_id": page["page_id"],
                    "source_url": page["url"],
                    "content_hash": page["content_hash"],
                    "published_at": page["published_at"],
                    "subtree_path": page["subtree_path"],
                    "active": bool(page["active"]),
                }
            )
        for tree_id, members in grouped.items():
            payload = {
                "tree_id": tree_id,
                "generated_at": generated_at,
                "pages": sorted(members, key=lambda item: item["source_url"]),
            }
            self._atomic_write(
                self.trees_dir / tree_id / "manifest.json",
                json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            )

    def write_run_manifest(self, report: dict[str, Any]) -> Path:
        path = self.runs_dir / f"{report['run_id']}.json"
        self._atomic_write(
            path,
            json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        return path
