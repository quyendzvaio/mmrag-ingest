from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable

from .config import SiteConfig
from .models import ContentBlock, SearchHit
from .state import StateStore

_TOKEN = re.compile(r"\w+", re.UNICODE)


class HashTextEmbedder:
    """Zero-download baseline; replace through the index seam for production embeddings."""

    def __init__(self, dimensions: int):
        self.dimensions = dimensions

    def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        del is_query
        vector = [0.0] * self.dimensions
        for token in _TOKEN.findall(text.casefold()):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            slot = int.from_bytes(digest[:4], "big") % self.dimensions
            vector[slot] += 1 if digest[4] & 1 else -1
        norm = math.sqrt(sum(item * item for item in vector)) or 1.0
        return [item / norm for item in vector]


class SentenceTransformerTextEmbedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self._model = None

    def _ensure(self):
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise RuntimeError(
                    "Install mmrag-ingest[embeddings] for semantic embeddings"
                ) from exc
            self._model = SentenceTransformer(self.model_name)
        return self._model

    def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        prefix = "query: " if is_query else "passage: "
        vector = self._ensure().encode(prefix + text, normalize_embeddings=True)
        return vector.astype(float).tolist()


class FastEmbedTextEmbedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self._model = None

    def _ensure(self):
        if self._model is None:
            try:
                from fastembed import TextEmbedding
            except ImportError as exc:
                raise RuntimeError("Install mmrag-ingest[embeddings] for FastEmbed") from exc
            self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    def embed(self, text: str, *, is_query: bool = False) -> list[float]:
        prefix = "query: " if is_query else "passage: "
        return next(iter(self._ensure().embed([prefix + text]))).astype(float).tolist()


class LocalVectorIndex:
    """SQLite-backed logical collection with mandatory site/tree/active payload filters."""

    def __init__(self, config: SiteConfig, state: StateStore):
        self.config, self.state = config, state
        if config.index.text_embedding_provider == "sentence_transformers":
            self.embedder = SentenceTransformerTextEmbedder(config.index.text_embedding_model)
        elif config.index.text_embedding_provider == "fastembed":
            self.embedder = FastEmbedTextEmbedder(config.index.text_embedding_model)
        else:
            self.embedder = HashTextEmbedder(config.index.text_dimensions)

    def replace_page(
        self,
        blocks: Iterable[ContentBlock],
        image_vectors: dict[str, list[float]] | None = None,
        page_id: str | None = None,
    ) -> int:
        rows = []
        for block in blocks:
            payload = block.to_dict()
            payload.update({"site_id": self.config.site_id, "active": True})
            rows.append(
                {
                    "block_id": block.block_id,
                    "page_version": block.page_version,
                    "tree_id": block.tree_id,
                    "modality": block.modality,
                    "text": block.text,
                    "payload": payload,
                    "text_vector": self.embedder.embed(block.text, is_query=False),
                    "image_vector": (image_vectors or {}).get(block.asset_id or ""),
                }
            )
        resolved_page_id = rows[0]["payload"]["page_id"] if rows else page_id
        if resolved_page_id:
            self.state.replace_chunks(resolved_page_id, rows)
        return len(rows)

    def search(self, query: str, *, tree_ids: tuple[str, ...], limit: int = 10) -> list[SearchHit]:
        if not tree_ids:
            raise ValueError("Tree routing is mandatory: provide one or more tree_ids")
        query_vector = self.embedder.embed(query, is_query=True)
        hits = []
        for row in self.state.searchable_chunks(tree_ids):
            payload = json.loads(row["payload_json"])
            if payload.get("site_id") != self.config.site_id or not payload.get("active"):
                continue
            vector = json.loads(row["text_vector"] or "[]")
            score = sum(a * b for a, b in zip(query_vector, vector))
            hits.append(
                SearchHit(
                    score,
                    row["text"],
                    payload["source_url"],
                    row["tree_id"],
                    row["page_id"],
                    row["block_id"],
                    row["modality"],
                    payload,
                )
            )
        return sorted(hits, key=lambda hit: hit.score, reverse=True)[:limit]

    def search_image(
        self, vector: list[float], *, ocr_text: str, tree_ids: tuple[str, ...], limit: int = 10
    ) -> list[SearchHit]:
        if not tree_ids:
            raise ValueError("Tree routing is mandatory: provide one or more tree_ids")
        rows = self.state.searchable_chunks(tree_ids)
        visual_ranked: list[tuple[str, float, dict]] = []
        for row in rows:
            candidate = json.loads(row["image_vector"] or "[]")
            if not candidate:
                continue
            score = sum(a * b for a, b in zip(vector, candidate))
            visual_ranked.append((row["block_id"], score, row))
        visual_ranked.sort(key=lambda item: item[1], reverse=True)
        text_hits = (
            self.search(ocr_text, tree_ids=tree_ids, limit=max(limit * 3, 20))
            if ocr_text.strip()
            else []
        )
        rrf: dict[str, float] = {}
        by_id: dict[str, dict] = {}
        for rank, (block_id, _, row) in enumerate(visual_ranked, 1):
            rrf[block_id] = rrf.get(block_id, 0) + 1 / (60 + rank)
            by_id[block_id] = row
        for rank, hit in enumerate(text_hits, 1):
            rrf[hit.block_id] = rrf.get(hit.block_id, 0) + 1 / (60 + rank)
            by_id.setdefault(
                hit.block_id, next(row for row in rows if row["block_id"] == hit.block_id)
            )
        output = []
        for block_id, score in sorted(rrf.items(), key=lambda item: item[1], reverse=True)[:limit]:
            row = by_id[block_id]
            payload = json.loads(row["payload_json"])
            output.append(
                SearchHit(
                    score,
                    row["text"],
                    payload["source_url"],
                    row["tree_id"],
                    row["page_id"],
                    block_id,
                    row["modality"],
                    payload,
                )
            )
        return output
