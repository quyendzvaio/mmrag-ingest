from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .crawler import PageCrawler
from .state import StateStore
from .storage import ArtifactStore


class TreeExporter:
    def __init__(self, state: StateStore, artifacts: ArtifactStore, crawler: PageCrawler):
        self.state, self.artifacts, self.crawler = state, artifacts, crawler

    async def export_pdf(self, tree_id: str) -> Path:
        pages = sorted(
            self.state.pages(active_only=True, tree_id=tree_id),
            key=lambda row: (row["depth"], row["url"]),
        )
        if not pages:
            raise ValueError(f"Tree {tree_id!r} has no active pages")
        with tempfile.TemporaryDirectory(prefix="mmrag-export-") as temp_name:
            temporary = Path(temp_name)
            inputs: list[Path] = []
            for order, page in enumerate(pages, 1):
                separator = temporary / f"{order:05d}-separator.pdf"
                self._separator(
                    separator,
                    page["title"] or page["url"],
                    page["url"],
                    page["content_hash"] or "unknown",
                )
                inputs.append(separator)
                visual = Path(page["artifact_dir"] or "") / "visual.pdf"
                if not visual.exists():
                    fetched = await self.crawler.fetch(page["url"], capture_pdf=True)
                    if fetched.pdf_bytes:
                        visual.parent.mkdir(parents=True, exist_ok=True)
                        visual.write_bytes(fetched.pdf_bytes)
                if visual.exists():
                    inputs.append(visual)
            output = self.artifacts.exports_dir / f"{tree_id}.pdf"
            self._merge(inputs, output)
        return output

    @staticmethod
    def _separator(path: Path, title: str, url: str, version: str) -> None:
        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from reportlab.pdfgen.canvas import Canvas
        except ImportError as exc:
            raise RuntimeError("Install mmrag-ingest[documents] to export tree PDFs") from exc
        canvas = Canvas(str(path), pagesize=A4)
        canvas.setTitle(title)
        font_path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
        font_name = "DejaVuSans" if font_path.exists() else "Helvetica"
        if font_path.exists() and font_name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(font_name, str(font_path)))
        canvas.setFont(font_name, 18)
        canvas.drawString(52, 780, title[:90])
        canvas.setFont(font_name, 9)
        canvas.drawString(52, 750, url[:130])
        canvas.drawString(52, 735, f"Active page version: {version}")
        canvas.showPage()
        canvas.save()

    @staticmethod
    def _merge(inputs: list[Path], output: Path) -> None:
        output.parent.mkdir(parents=True, exist_ok=True)
        if shutil.which("pdfunite"):
            subprocess.run(["pdfunite", *map(str, inputs), str(output)], check=True)
            return
        try:
            from pypdf import PdfReader, PdfWriter
        except ImportError as exc:
            raise RuntimeError("Install pypdf or pdfunite to merge tree PDFs") from exc
        writer = PdfWriter()
        for item in inputs:
            for page in PdfReader(str(item)).pages:
                writer.add_page(page)
        with output.open("wb") as handle:
            writer.write(handle)
