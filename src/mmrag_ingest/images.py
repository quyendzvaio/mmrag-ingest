from __future__ import annotations

import base64
import fnmatch
import importlib.util
import io
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
import numpy as np
from PIL import Image, UnidentifiedImageError

from .config import SiteConfig
from .models import FaceObservation, ImageReference, ProcessedAsset, VisionResult
from .state import StateStore
from .storage import ArtifactStore, sha256_bytes
from .urltools import extension_for_url, is_allowed_url


class OCRAdapter(Protocol):
    processor_id: str

    def read(self, image: Image.Image) -> tuple[str, float]: ...


class NullOCR:
    processor_id = "none"

    def read(self, image: Image.Image) -> tuple[str, float]:
        del image
        return "", 0.0


class PaddleOCRAdapter:
    processor_id = "paddleocr"

    def __init__(self, language: str = "vi"):
        self.language = language
        self._ocr = None

    def _ensure(self):
        if self._ocr is None:
            try:
                from paddleocr import PaddleOCR
            except ImportError as exc:
                raise RuntimeError("Install mmrag-ingest[images] for PaddleOCR") from exc
            self._ocr = PaddleOCR(
                lang=self.language,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
            )
        return self._ocr

    def read(self, image: Image.Image) -> tuple[str, float]:
        result = self._ensure().predict(np.asarray(image.convert("RGB")))
        texts, scores = [], []
        for page in result:
            payload = page.json.get("res", page.json) if hasattr(page, "json") else {}
            texts.extend(payload.get("rec_texts", []))
            scores.extend(float(item) for item in payload.get("rec_scores", []))
        return "\n".join(texts), sum(scores) / len(scores) if scores else 0.0


class RapidOCRAdapter:
    processor_id = "rapidocr-onnx:v1"

    def __init__(self):
        self._ocr = None

    def _ensure(self):
        if self._ocr is None:
            try:
                from rapidocr import RapidOCR
            except ImportError as exc:
                raise RuntimeError("Install mmrag-ingest[documents] for RapidOCR ONNX") from exc
            self._ocr = RapidOCR()
        return self._ocr

    def read(self, image: Image.Image) -> tuple[str, float]:
        result = self._ensure()(np.asarray(image.convert("RGB")))
        texts = list(getattr(result, "txts", None) or [])
        scores = [float(value) for value in (getattr(result, "scores", None) or [])]
        if not texts and isinstance(result, tuple) and result and result[0]:
            texts = [str(row[1]) for row in result[0] if len(row) >= 3]
            scores = [float(row[2]) for row in result[0] if len(row) >= 3]
        return "\n".join(texts), sum(scores) / len(scores) if scores else 0.0


class OpenAIVisionAdapter:
    processor_id = "openai-vision"

    def __init__(self, model: str, prompt_version: str):
        self.model = model
        self.prompt_version = prompt_version

    def analyze(self, image: Image.Image, context: str) -> VisionResult:
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise RuntimeError("Install mmrag-ingest[vision] for the OpenAI adapter") from exc
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=85, optimize=True)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        prompt = (
            "Analyze this public institutional image. Never infer identity or sensitive traits. "
            "Return strict JSON with image_type, visible_text, summary, dates, entities, confidence. "
            f"Nearby page context: {context[:1200]}"
        )
        response = OpenAI().responses.create(
            model=self.model,
            store=False,
            input=[
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": prompt},
                        {"type": "input_image", "image_url": f"data:image/jpeg;base64,{encoded}"},
                    ],
                }
            ],
            text={
                "format": {
                    "type": "json_schema",
                    "name": "institutional_image_analysis",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "image_type": {
                                "type": "string",
                                "enum": ["poster", "schedule", "chart", "photo", "other"],
                            },
                            "visible_text": {"type": "string"},
                            "summary": {"type": "string"},
                            "dates": {"type": "array", "items": {"type": "string"}},
                            "entities": {"type": "array", "items": {"type": "string"}},
                            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        },
                        "required": [
                            "image_type",
                            "visible_text",
                            "summary",
                            "dates",
                            "entities",
                            "confidence",
                        ],
                        "additionalProperties": False,
                    },
                }
            },
        )
        payload = json.loads(response.output_text)
        return VisionResult(
            image_type=str(payload.get("image_type", "other")),
            visible_text=str(payload.get("visible_text", "")),
            summary=str(payload.get("summary", "")),
            dates=tuple(payload.get("dates", [])),
            entities=tuple(payload.get("entities", [])),
            confidence=float(payload.get("confidence", 0.0)),
            processor_id=f"{self.processor_id}:{self.model}",
        )


class SecureTemplateVault:
    """Separate encrypted biometric store. It never exposes bulk export operations."""

    def __init__(self, directory: Path, key_env: str):
        try:
            from cryptography.fernet import Fernet
        except ImportError as exc:
            raise RuntimeError("Install mmrag-ingest[faces] for encrypted face storage") from exc
        key = os.getenv(key_env)
        if not key:
            raise RuntimeError(
                f"{key_env} must contain a Fernet key when face processing is enabled"
            )
        self._fernet = Fernet(key.encode("ascii"))
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)

    def put(self, vector: np.ndarray) -> str:
        reference = uuid.uuid4().hex
        payload = json.dumps(vector.astype(float).tolist()).encode("utf-8")
        (self.directory / f"{reference}.enc").write_bytes(self._fernet.encrypt(payload))
        return reference

    def get(self, reference: str) -> np.ndarray:
        payload = self._fernet.decrypt((self.directory / f"{reference}.enc").read_bytes())
        return np.asarray(json.loads(payload), dtype=np.float32)

    def delete(self, reference: str) -> None:
        path = self.directory / f"{reference}.enc"
        if path.exists():
            path.unlink()


class OpenCVFaceDetector:
    """Detects faces and derives anonymous clustering features, never person names."""

    def __init__(self):
        try:
            import cv2
        except ImportError as exc:
            raise RuntimeError("Install mmrag-ingest[faces] for face detection") from exc
        self.cv2 = cv2
        cascade = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        self.detector = cv2.CascadeClassifier(str(cascade))

    def detect(
        self, image: Image.Image
    ) -> list[tuple[tuple[int, int, int, int], float, np.ndarray]]:
        gray = np.asarray(image.convert("L"))
        boxes = self.detector.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5, minSize=(40, 40)
        )
        output = []
        for x, y, width, height in boxes:
            crop = Image.fromarray(gray[y : y + height, x : x + width]).resize((32, 32))
            vector = np.asarray(crop, dtype=np.float32).reshape(-1) / 255.0
            vector = vector / max(float(np.linalg.norm(vector)), 1e-9)
            quality = min(1.0, (width * height) / (160 * 160))
            output.append(((int(x), int(y), int(width), int(height)), quality, vector))
        return output


@dataclass(slots=True)
class ImageRunStats:
    ocr_calls: int = 0
    vlm_calls: int = 0
    cache_hits: int = 0


class ImageEmbedder(Protocol):
    processor_id: str

    def embed(self, image: Image.Image) -> list[float]: ...


class HistogramImageEmbedder:
    processor_id = "histogram-rgb-v1"

    def embed(self, image: Image.Image) -> list[float]:
        return ImagePipeline._histogram_embedding(image)


class ClipImageEmbedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self.processor_id = f"clip:{model_name}"
        self._model = None

    def _ensure(self):
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise RuntimeError("Install mmrag-ingest[embeddings] for CLIP embeddings") from exc
            self._model = SentenceTransformer(self.model_name)
        return self._model

    def embed(self, image: Image.Image) -> list[float]:
        vector = self._ensure().encode(image.convert("RGB"), normalize_embeddings=True)
        return vector.astype(float).tolist()


class FastEmbedImageEmbedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self.processor_id = f"fastembed-image:{model_name}"
        self._model = None

    def _ensure(self):
        if self._model is None:
            try:
                from fastembed import ImageEmbedding
            except ImportError as exc:
                raise RuntimeError("Install mmrag-ingest[embeddings] for FastEmbed") from exc
            self._model = ImageEmbedding(model_name=self.model_name)
        return self._model

    def embed(self, image: Image.Image) -> list[float]:
        vector = next(iter(self._ensure().embed([image.convert("RGB")])))
        return vector.astype(float).tolist()


class ImagePipeline:
    def __init__(self, config: SiteConfig, state: StateStore, artifacts: ArtifactStore):
        self.config, self.state, self.artifacts = config, state, artifacts
        if (
            config.identity.enabled
            and config.identity.face_detector != "none"
            and not config.identity.corpus_authorization_evidence
        ):
            raise PermissionError(
                "Face processing requires corpus_authorization_evidence in SiteConfig"
            )
        self.ocr: OCRAdapter = self._make_ocr()
        self.vision = (
            OpenAIVisionAdapter(config.images.vlm_model, config.images.vlm_prompt_version)
            if config.images.vlm_enabled
            else None
        )
        if config.images.embedding_provider == "clip":
            self.image_embedder = ClipImageEmbedder(config.images.clip_model)
        elif config.images.embedding_provider == "fastembed":
            self.image_embedder = FastEmbedImageEmbedder(config.images.clip_model)
        else:
            self.image_embedder = HistogramImageEmbedder()
        self.vault = (
            SecureTemplateVault(
                config.site_dir / "biometric-vault", config.identity.encryption_key_env
            )
            if config.identity.enabled and config.identity.face_detector != "none"
            else None
        )
        self.face_detector = (
            OpenCVFaceDetector()
            if self.vault and config.identity.face_detector == "opencv"
            else None
        )
        self.stats = ImageRunStats()
        self._anonymous_clusters: dict[str, np.ndarray] = {}
        self._perceptual_cache: dict[int, tuple[str, float]] = {}
        self._download_cache: dict[str, tuple[bytes, dict[str, str]]] = {}

    def _make_ocr(self) -> OCRAdapter:
        if self.config.images.ocr_provider == "none":
            return NullOCR()
        if self.config.images.ocr_provider in {"auto", "paddle"}:
            if importlib.util.find_spec("paddleocr") is not None:
                return PaddleOCRAdapter(self.config.language)
            if self.config.images.ocr_provider == "paddle":
                raise RuntimeError("Install mmrag-ingest[images] for PaddleOCR")
        if self.config.images.ocr_provider == "rapidocr_onnx":
            return RapidOCRAdapter()
        return NullOCR()

    async def process(
        self, reference: ImageReference, *, page_id: str, version: str, event_id: str | None
    ) -> tuple[ProcessedAsset | None, list[FaceObservation]]:
        if not self.config.images.enabled:
            return None, []
        if not is_allowed_url(reference.url, self.config):
            return None, []
        if any(
            fnmatch.fnmatch(reference.url.casefold(), pattern.casefold())
            for pattern in self.config.images.exclude_patterns
        ):
            return None, []
        downloaded = await self._download(reference.url)
        if downloaded is None:
            return None, []
        data, response_headers = downloaded
        digest = sha256_bytes(data)
        try:
            image = Image.open(io.BytesIO(data))
            image.load()
        except (UnidentifiedImageError, OSError):
            return None, []
        if (
            image.width < self.config.images.min_width
            or image.height < self.config.images.min_height
        ):
            return None, []
        suffix = extension_for_url(reference.url) or ".img"
        _, object_path = self.artifacts.put_object(data, suffix)
        asset_id = f"image-{digest[:20]}"
        inference = image.copy()
        inference.thumbnail((self.config.images.max_inference_edge,) * 2)
        image_type = self._classify(reference, inference)
        cache_key = f"{digest}:{self.ocr.processor_id}:v1"
        cached = self.state.cache_get(cache_key)
        perceptual_hash = self._difference_hash(inference)
        near_duplicate = next(
            (
                value
                for known_hash, value in self._perceptual_cache.items()
                if (known_hash ^ perceptual_hash).bit_count() <= 4
            ),
            None,
        )
        if cached:
            text, confidence = cached["text"], cached["confidence"]
            self.stats.cache_hits += 1
        elif near_duplicate:
            text, confidence = near_duplicate
            self.stats.cache_hits += 1
        elif image_type in {"poster", "schedule", "chart", "screenshot"}:
            text, confidence = self.ocr.read(inference)
            self.state.cache_put(cache_key, {"text": text, "confidence": confidence})
            self.stats.ocr_calls += int(self.ocr.processor_id != "none")
        else:
            text, confidence = "", 1.0
        self._perceptual_cache[perceptual_hash] = (text, confidence)
        vision = None
        need_vision = self.vision and (
            confidence < self.config.images.ocr_confidence_threshold
            or image_type in {"chart", "poster"}
        )
        if need_vision:
            vision_key = f"{digest}:{self.vision.processor_id}:{self.config.images.vlm_model}:{self.config.images.vlm_prompt_version}"
            cached_vision = self.state.cache_get(vision_key)
            if cached_vision:
                vision = VisionResult(**cached_vision)
                self.stats.cache_hits += 1
            elif os.getenv("OPENAI_API_KEY"):
                vision = self.vision.analyze(inference, reference.context)
                self.state.cache_put(vision_key, vision.to_dict())
                self.stats.vlm_calls += 1
        embedding_key = f"{digest}:{self.image_embedder.processor_id}:embedding-v1"
        cached_embedding = self.state.cache_get(embedding_key)
        if cached_embedding:
            vector = cached_embedding["vector"]
            self.stats.cache_hits += 1
        else:
            vector = self.image_embedder.embed(inference)
            self.state.cache_put(embedding_key, {"vector": vector})
        observations = self._faces(inference, asset_id, reference.url, page_id, version, event_id)
        asset = ProcessedAsset(
            asset_id,
            reference.url,
            digest,
            Image.MIME.get(image.format, "application/octet-stream"),
            object_path,
            "image",
            text,
            vector,
            vision,
            None,
            response_headers.get("etag"),
            response_headers.get("last-modified"),
        )
        return asset, observations

    async def fingerprints(
        self,
        references: tuple[ImageReference, ...],
        known: dict[str, dict[str, object]],
    ) -> dict[str, str]:
        output: dict[str, str] = {}
        for reference in references:
            if not self._eligible(reference):
                continue
            previous = known.get(reference.url)
            if previous and (previous.get("etag") or previous.get("last_modified")):
                try:
                    async with httpx.AsyncClient(
                        timeout=self.config.crawl.timeout_seconds, follow_redirects=True
                    ) as client:
                        response = await client.head(
                            reference.url,
                            headers={"User-Agent": self.config.crawl.user_agent},
                        )
                    validators = []
                    if previous.get("etag"):
                        validators.append(response.headers.get("etag") == previous["etag"])
                    if previous.get("last_modified"):
                        validators.append(
                            response.headers.get("last-modified") == previous["last_modified"]
                        )
                    if response.status_code < 400 and validators and all(validators):
                        output[reference.url] = str(previous["sha256"])
                        continue
                except httpx.HTTPError:
                    pass
            downloaded = await self._download(reference.url)
            if downloaded is not None:
                output[reference.url] = sha256_bytes(downloaded[0])
        return output

    def _eligible(self, reference: ImageReference) -> bool:
        return (
            self.config.images.enabled
            and is_allowed_url(reference.url, self.config)
            and not any(
                fnmatch.fnmatch(reference.url.casefold(), pattern.casefold())
                for pattern in self.config.images.exclude_patterns
            )
        )

    async def _download(self, url: str) -> tuple[bytes, dict[str, str]] | None:
        if url in self._download_cache:
            return self._download_cache[url]
        async with httpx.AsyncClient(
            timeout=self.config.crawl.timeout_seconds, follow_redirects=True
        ) as client:
            response = await client.get(url, headers={"User-Agent": self.config.crawl.user_agent})
        if (
            response.status_code != 200
            or len(response.content) > self.config.processing.max_asset_bytes
        ):
            return None
        result = (response.content, dict(response.headers))
        self._download_cache[url] = result
        return result

    @staticmethod
    def _classify(reference: ImageReference, image: Image.Image) -> str:
        hint = f"{reference.url} {reference.alt} {reference.context}".casefold()
        if any(word in hint for word in ("lịch", "schedule", "timetable")):
            return "schedule"
        if any(word in hint for word in ("poster", "timeline", "infographic", "thông báo")):
            return "poster"
        if any(word in hint for word in ("chart", "biểu đồ", "sơ đồ")):
            return "chart"
        return "photo"

    @staticmethod
    def _histogram_embedding(image: Image.Image) -> list[float]:
        histogram = np.asarray(image.convert("RGB").resize((64, 64)).histogram(), dtype=np.float32)
        histogram /= max(float(np.linalg.norm(histogram)), 1e-9)
        return histogram.tolist()

    @staticmethod
    def _difference_hash(image: Image.Image) -> int:
        pixels = np.asarray(image.convert("L").resize((9, 8)), dtype=np.int16)
        bits = (pixels[:, 1:] > pixels[:, :-1]).reshape(-1)
        value = 0
        for bit in bits:
            value = (value << 1) | int(bit)
        return value

    def _faces(
        self,
        image: Image.Image,
        asset_id: str,
        source_url: str,
        page_id: str,
        version: str,
        event_id: str | None,
    ) -> list[FaceObservation]:
        if not self.face_detector or not self.vault:
            return []
        output = []
        for bbox, quality, vector in self.face_detector.detect(image):
            template_ref = self.vault.put(vector)
            cluster = self._assign_anonymous_cluster(vector)
            output.append(
                FaceObservation(
                    uuid.uuid4().hex,
                    asset_id,
                    source_url,
                    page_id,
                    version,
                    event_id,
                    bbox,
                    cluster,
                    quality,
                    template_ref,
                )
            )
        return output

    def _assign_anonymous_cluster(self, vector: np.ndarray) -> str:
        best_id, best_distance = None, float("inf")
        for cluster_id, centroid in self._anonymous_clusters.items():
            distance = 1.0 - float(
                np.dot(vector, centroid)
                / max(np.linalg.norm(vector) * np.linalg.norm(centroid), 1e-9)
            )
            if distance < best_distance:
                best_id, best_distance = cluster_id, distance
        if (
            best_id is not None
            and best_distance <= self.config.identity.clustering_distance_threshold
        ):
            centroid = self._anonymous_clusters[best_id] + vector
            self._anonymous_clusters[best_id] = centroid / max(
                float(np.linalg.norm(centroid)), 1e-9
            )
            return best_id
        cluster_id = f"anon-{uuid.uuid4().hex[:16]}"
        self._anonymous_clusters[cluster_id] = vector
        return cluster_id


class ImageQueryEncoder:
    """Public query path: visual similarity + OCR only, with no face detector or identity vault."""

    def __init__(self, config: SiteConfig):
        self.config = config
        if config.images.ocr_provider == "none":
            self.ocr: OCRAdapter = NullOCR()
        elif config.images.ocr_provider == "rapidocr_onnx":
            self.ocr = RapidOCRAdapter()
        else:
            if importlib.util.find_spec("paddleocr") is not None:
                self.ocr = PaddleOCRAdapter(config.language)
            else:
                self.ocr = NullOCR()
        if config.images.embedding_provider == "clip":
            self.image_embedder = ClipImageEmbedder(config.images.clip_model)
        elif config.images.embedding_provider == "fastembed":
            self.image_embedder = FastEmbedImageEmbedder(config.images.clip_model)
        else:
            self.image_embedder = HistogramImageEmbedder()

    def encode(self, data: bytes) -> tuple[list[float], str]:
        image = Image.open(io.BytesIO(data))
        image.load()
        image.thumbnail((self.config.images.max_inference_edge,) * 2)
        vector = self.image_embedder.embed(image)
        text, _ = self.ocr.read(image)
        return vector, text
