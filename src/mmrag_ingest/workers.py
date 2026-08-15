from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import traceback
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import msgpack

PROTOCOL_VERSION = 2
MAX_FRAME = 32 * 1024 * 1024


class WorkerFailure(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class WorkerServer:
    def __init__(self, kind: str, socket: Path, cas_root: Path, output_root: Path, config: Path):
        self.kind = kind
        self.socket = socket
        self.cas_root = cas_root.resolve()
        self.output_root = output_root.resolve()
        self.config_path = config.resolve()
        self._models: dict[str, Any] = {}

    def _input_path(self, raw: str) -> Path:
        parsed = urlsplit(raw)
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            raise WorkerFailure(
                "unsupported_artifact_scheme",
                "local worker protocol v2 accepts file:// artifacts only",
            )
        path = Path(unquote(parsed.path)).resolve(strict=True)
        try:
            path.relative_to(self.cas_root)
        except ValueError as exc:
            raise WorkerFailure(
                "path_outside_cas", "artifact_uri must resolve inside CAS root"
            ) from exc
        return path

    @staticmethod
    def _options_hash(options: Any) -> str:
        encoded = json.dumps(
            options, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _verify_artifact(path: Path, expected: str) -> None:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise WorkerFailure(
                "artifact_hash_mismatch", "artifact bytes do not match artifact_sha256"
            )

    def _output_path(self, raw: str) -> Path:
        path = Path(raw).resolve(strict=False)
        try:
            path.relative_to(self.output_root)
        except ValueError as exc:
            raise WorkerFailure(
                "path_outside_output", "output_path must be inside worker output root"
            ) from exc
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request: dict[str, Any] = {}
        try:
            header = await reader.readexactly(4)
            size = struct.unpack(">I", header)[0]
            if size > MAX_FRAME:
                raise WorkerFailure("frame_too_large", "request exceeds 32 MiB")
            request = msgpack.unpackb(await reader.readexactly(size), raw=False)
            if request.get("protocol_version") != PROTOCOL_VERSION:
                raise WorkerFailure("protocol_mismatch", "unsupported worker protocol")
            options = request.get("options", {})
            if request.get("options_hash") != self._options_hash(options):
                raise WorkerFailure("options_hash_mismatch", "worker options were modified")
            operation = str(request.get("operation", ""))
            if self.kind == "browser" and operation != "browser.render":
                raise WorkerFailure("unsupported_operation", operation)
            if self.kind == "ml" and operation == "browser.render":
                raise WorkerFailure("unsupported_operation", operation)
            result = await self.dispatch(request)
            response = {
                "protocol_version": PROTOCOL_VERSION,
                "job_id": request["job_id"],
                "ok": True,
                "result": result,
            }
        except WorkerFailure as exc:
            response = {
                "protocol_version": PROTOCOL_VERSION,
                "job_id": request.get("job_id", ""),
                "ok": False,
                "result": {},
                "error_code": exc.code,
                "error": str(exc),
            }
        except Exception as exc:  # noqa: BLE001 - normalize third-party adapter failures
            response = {
                "protocol_version": PROTOCOL_VERSION,
                "job_id": request.get("job_id", ""),
                "ok": False,
                "result": {},
                "error_code": "worker_exception",
                "error": str(exc),
            }
            if os.getenv("MMRAG_WORKER_DEBUG") == "1":
                traceback.print_exc()
        payload = msgpack.packb(response, use_bin_type=True)
        writer.write(struct.pack(">I", len(payload)) + payload)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        operation = request["operation"]
        if operation == "browser.render":
            return await self._browser_render(request)
        path = self._input_path(request["artifact_uri"])
        self._verify_artifact(path, request["artifact_sha256"])
        if operation == "document.parse":
            return await asyncio.to_thread(self._document_parse, path, request)
        if operation == "image.ocr":
            return await asyncio.to_thread(self._image_ocr, path, request)
        if operation == "text.embed_batch":
            return await asyncio.to_thread(self._text_embed, request)
        if operation == "image.embed_batch":
            return await asyncio.to_thread(self._image_embed, path, request)
        if operation == "image.face_observe":
            return await asyncio.to_thread(self._face_observe, path, request)
        if operation == "vision.analyze":
            return await asyncio.to_thread(self._vision, path, request)
        raise WorkerFailure("unsupported_operation", operation)

    async def _browser_render(self, request: dict[str, Any]) -> dict[str, Any]:
        options = request.get("options", {})
        cdp_url = options.get("cdp_url", "http://obscura:9222")
        try:
            from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
        except ImportError:
            output = await self._playwright_extract(cdp_url, options)
            output["adapter"] = "playwright-cdp"
        else:
            browser = BrowserConfig(
                browser_mode="cdp", cdp_url=cdp_url, create_isolated_context=True
            )
            run = CrawlerRunConfig(
                cache_mode=CacheMode.BYPASS,
                scan_full_page=True,
                wait_for_images=True,
                pdf=False,
                page_timeout=int(options.get("timeout_ms", 60000)),
            )
            async with AsyncWebCrawler(config=browser) as crawler:
                result = await crawler.arun(url=options["url"], config=run)
            if not result.success:
                raise WorkerFailure("browser_unsupported", str(result.error_message))
            output = {
                "url": result.url or options["url"],
                "status_code": result.status_code or 200,
                "html": result.html or "",
                "markdown": getattr(result.markdown, "raw_markdown", str(result.markdown or "")),
                "adapter": "crawl4ai-cdp",
            }
        if options.get("capture_pdf") and options.get("output_path"):
            target = self._output_path(options["output_path"])
            try:
                await self._render_pdf_with_fallback(
                    cdp_url, options["url"], target, int(options.get("timeout_ms", 60000))
                )
                output["pdf_path"] = str(target)
            except Exception as exc:  # noqa: BLE001 - rendering failure becomes pending work
                output["render_pending"] = True
                output["render_error"] = str(exc)
        return output

    async def _playwright_extract(self, cdp_url: str, options: dict[str, Any]) -> dict[str, Any]:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise WorkerFailure(
                "missing_browser_extra", "install browser-minimal or browser dependencies"
            ) from exc
        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()
            try:
                response = await page.goto(
                    options["url"],
                    wait_until="networkidle",
                    timeout=int(options.get("timeout_ms", 60000)),
                )
                await page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                await page.wait_for_timeout(150)
                return {
                    "url": page.url,
                    "status_code": response.status if response else 200,
                    "html": await page.content(),
                    "markdown": await page.locator("body").inner_text(),
                }
            finally:
                await page.close()

    async def _render_pdf_with_fallback(
        self, cdp_url: str, url: str, target: Path, timeout_ms: int
    ) -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(cdp_url)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()
            try:
                await page.set_viewport_size({"width": 1280, "height": 1600})
                await page.goto(url, wait_until="networkidle", timeout=timeout_ms)
                try:
                    await page.pdf(
                        path=str(target), print_background=True, prefer_css_page_size=True
                    )
                    return
                except Exception as exc:
                    message = str(exc).casefold()
                    if "pixel budget" not in message and "bitmap is too large" not in message:
                        raise
                await page.add_style_tag(
                    content="header,nav,footer,.sidebar,.irs-blog-sidebar{display:none!important}"
                )
                await page.evaluate(
                    """() => { for (const el of document.querySelectorAll('*')) {
                      const p = getComputedStyle(el).position;
                      if (p === 'fixed' || p === 'sticky') el.style.visibility = 'hidden';
                    }}"""
                )
                height = int(await page.evaluate("document.documentElement.scrollHeight"))
                segments: list[Path] = []
                step = 1480
                with tempfile.TemporaryDirectory(prefix="mmrag-segments-") as temp_name:
                    for index, y in enumerate(range(0, height, step)):
                        if index >= 100:
                            raise WorkerFailure(
                                "render_too_long", "page exceeds 100 viewport segments"
                            )
                        await page.evaluate("y => window.scrollTo(0, y)", y)
                        await page.wait_for_timeout(80)
                        segment = Path(temp_name) / f"{index:04}.png"
                        await page.screenshot(path=str(segment), full_page=False)
                        segments.append(segment)
                    self._segments_to_pdf(segments, target)
            finally:
                await page.close()

    @staticmethod
    def _segments_to_pdf(segments: list[Path], target: Path) -> None:
        try:
            from PIL import Image
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.utils import ImageReader
            from reportlab.pdfgen.canvas import Canvas
        except ImportError as exc:
            raise WorkerFailure(
                "missing_document_extra", "reportlab and Pillow are required for segmented PDF"
            ) from exc
        canvas = Canvas(str(target), pagesize=A4)
        page_width, page_height = A4
        for segment in segments:
            with Image.open(segment) as image:
                width, height = image.size
            scale = min(page_width / width, page_height / height)
            draw_width, draw_height = width * scale, height * scale
            canvas.drawImage(
                ImageReader(str(segment)),
                (page_width - draw_width) / 2,
                page_height - draw_height,
                width=draw_width,
                height=draw_height,
            )
            canvas.showPage()
        canvas.save()

    def _document_parse(self, path: Path, request: dict[str, Any]) -> dict[str, Any]:
        options = request.get("options", {})
        prefer_docling = options.get("parser") == "docling"
        if prefer_docling:
            return self._document_parse_docling(path, request)
        try:
            markdown = self._document_parse_lite(path, request)
        except WorkerFailure:
            raise
        except Exception as exc:
            raise WorkerFailure("document_parse_failed", str(exc)) from exc
        if markdown.strip():
            return {"markdown": markdown, "processor_id": "document-lite"}
        # Empty text layers are the escalation signal. A local-layout worker can handle
        # them without changing the job interface; the lean worker reports the missing
        # capability and leaves the durable job retryable.
        try:
            return self._document_parse_docling(path, request)
        except WorkerFailure as exc:
            if exc.code == "missing_document_local_extra":
                raise WorkerFailure(
                    "document_layout_required",
                    "empty text layer; retry with the documents-local worker profile",
                ) from exc
            raise

    def _document_parse_docling(self, path: Path, request: dict[str, Any]) -> dict[str, Any]:
        try:
            from docling.document_converter import DocumentConverter
        except ImportError as exc:
            raise WorkerFailure(
                "missing_document_local_extra",
                "install the documents-local profile for Docling local layout models",
            ) from exc
        converter = self._models.setdefault("docling", DocumentConverter())
        converted = self._convert_legacy(path, request)
        result = converter.convert(str(converted))
        return {
            "markdown": result.document.export_to_markdown(),
            "processor_id": "docling-local",
        }

    def _document_parse_lite(self, path: Path, request: dict[str, Any]) -> str:
        converted = self._convert_legacy(path, request)
        suffix = converted.suffix.casefold()
        if suffix == ".pdf":
            try:
                from pypdf import PdfReader
            except ImportError as exc:
                raise WorkerFailure(
                    "missing_documents_lite_extra", "install the documents-lite profile"
                ) from exc
            return "\n\n".join(
                f"## Trang {number}\n\n{text}"
                for number, page in enumerate(PdfReader(str(converted)).pages, 1)
                if (text := (page.extract_text() or "").strip())
            )
        if suffix == ".docx":
            try:
                from docx import Document
            except ImportError as exc:
                raise WorkerFailure(
                    "missing_documents_lite_extra", "install the documents-lite profile"
                ) from exc
            document = Document(str(converted))
            blocks = [paragraph.text.strip() for paragraph in document.paragraphs]
            for table in document.tables:
                blocks.extend(
                    " | ".join(cell.text.strip() for cell in row.cells) for row in table.rows
                )
            return "\n\n".join(block for block in blocks if block)
        if suffix == ".xlsx":
            try:
                from openpyxl import load_workbook
            except ImportError as exc:
                raise WorkerFailure(
                    "missing_documents_lite_extra", "install the documents-lite profile"
                ) from exc
            workbook = load_workbook(str(converted), read_only=True, data_only=True)
            blocks: list[str] = []
            cells_seen = 0
            try:
                for sheet in workbook.worksheets:
                    rows: list[str] = []
                    for row in sheet.iter_rows(values_only=True):
                        values = ["" if value is None else str(value).strip() for value in row]
                        cells_seen += len(values)
                        if cells_seen > 200_000:
                            raise WorkerFailure(
                                "document_too_large", "spreadsheet exceeds 200,000 cells"
                            )
                        if any(values):
                            rows.append(" | ".join(values).rstrip())
                    if rows:
                        blocks.append(f"## Sheet: {sheet.title}\n\n" + "\n".join(rows))
            finally:
                workbook.close()
            return "\n\n".join(blocks)
        if suffix == ".pptx":
            try:
                from pptx import Presentation
            except ImportError as exc:
                raise WorkerFailure(
                    "missing_documents_lite_extra", "install the documents-lite profile"
                ) from exc
            presentation = Presentation(str(converted))
            slides = []
            for number, slide in enumerate(presentation.slides, 1):
                texts = [
                    shape.text.strip()
                    for shape in slide.shapes
                    if getattr(shape, "has_text_frame", False) and shape.text.strip()
                ]
                if texts:
                    slides.append(f"## Slide {number}\n\n" + "\n\n".join(texts))
            return "\n\n".join(slides)
        raise WorkerFailure("unsupported_document", f"unsupported document format: {suffix}")

    def _convert_legacy(self, path: Path, request: dict[str, Any]) -> Path:
        if path.suffix.casefold() not in {".doc", ".xls", ".ppt"}:
            return path
        if not shutil.which("libreoffice"):
            raise WorkerFailure(
                "libreoffice_required",
                "legacy DOC/XLS/PPT requires the documents-local profile",
            )
        legacy_dir = self.output_root / "legacy" / request["job_id"]
        legacy_dir.mkdir(parents=True, exist_ok=True)
        process = subprocess.run(
            [
                "libreoffice",
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                str(legacy_dir),
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        converted = legacy_dir / f"{path.stem}.pdf"
        if process.returncode or not converted.exists():
            raise WorkerFailure("libreoffice_failed", process.stderr[-1000:])
        return converted

    def _image_ocr(self, path: Path, request: dict[str, Any]) -> dict[str, Any]:
        try:
            from rapidocr import RapidOCR
        except ImportError as exc:
            raise WorkerFailure("missing_ocr_extra", "install RapidOCR ONNX dependencies") from exc
        engine = self._models.setdefault("rapidocr", RapidOCR())
        result = engine(str(path))
        texts: list[str] = []
        scores: list[float] = []
        payload = getattr(result, "txts", None)
        if payload is not None:
            texts = list(payload or [])
            scores = [float(v) for v in (getattr(result, "scores", None) or [])]
        elif isinstance(result, tuple) and result and result[0]:
            for row in result[0]:
                if len(row) >= 3:
                    texts.append(str(row[1]))
                    scores.append(float(row[2]))
        return {
            "text": "\n".join(texts),
            "confidence": sum(scores) / len(scores) if scores else 0.0,
        }

    def _text_embed(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise WorkerFailure(
                "missing_embedding_extra", "install FastEmbed ONNX dependencies"
            ) from exc
        model_name = (
            request.get("model_version")
            or "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
        )
        model = self._models.setdefault(f"text:{model_name}", TextEmbedding(model_name=model_name))
        texts = request.get("options", {}).get("texts", [])
        return {"vectors": [vector.astype(float).tolist() for vector in model.embed(texts)]}

    def _image_embed(self, path: Path, request: dict[str, Any]) -> dict[str, Any]:
        try:
            from fastembed import ImageEmbedding
        except ImportError as exc:
            raise WorkerFailure(
                "missing_embedding_extra", "install FastEmbed image dependencies"
            ) from exc
        model_name = request.get("model_version") or "Qdrant/clip-ViT-B-32-vision"
        model = self._models.setdefault(
            f"image:{model_name}", ImageEmbedding(model_name=model_name)
        )
        vector = next(iter(model.embed([str(path)])))
        return {"vector": vector.astype(float).tolist()}

    def _face_observe(self, path: Path, request: dict[str, Any]) -> dict[str, Any]:
        try:
            import cv2
        except ImportError as exc:
            raise WorkerFailure(
                "missing_faces_extra", "install the authorized faces profile"
            ) from exc
        image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if image is None:
            raise WorkerFailure("invalid_image", str(path))
        detector = self._models.get("face-detector")
        if detector is None:
            detector = cv2.CascadeClassifier(
                str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
            )
            self._models["face-detector"] = detector
        boxes = detector.detectMultiScale(image, scaleFactor=1.1, minNeighbors=5, minSize=(40, 40))
        return {
            "observations": [
                {
                    "bbox": [int(x), int(y), int(w), int(h)],
                    "quality": min(1.0, float(w * h) / (160 * 160)),
                }
                for x, y, w, h in boxes
            ]
        }

    def _vision(self, path: Path, request: dict[str, Any]) -> dict[str, Any]:
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise WorkerFailure("missing_vision_extra", "install the vision extra") from exc
        options = request.get("options", {})
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        response = OpenAI().responses.create(
            model=request.get("model_version") or "gpt-4.1",
            store=False,
            input=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": options.get(
                                "prompt", "Extract visible text and summarize the image as JSON."
                            ),
                        },
                        {"type": "input_image", "image_url": f"data:image/jpeg;base64,{encoded}"},
                    ],
                }
            ],
        )
        return {"output_text": response.output_text}

    async def run(self) -> None:
        self.socket.parent.mkdir(parents=True, exist_ok=True)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.socket.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self.handle, path=str(self.socket))
        os.chmod(self.socket, 0o600)
        async with server:
            await server.serve_forever()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mmrag-worker")
    parser.add_argument("kind", choices=("browser", "ml"))
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--cas-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    asyncio.run(
        WorkerServer(args.kind, args.socket, args.cas_root, args.output_root, args.config).run()
    )


if __name__ == "__main__":
    main()
