# Benchmark và parity gates

Không tuyên bố Rust tăng tốc model inference. Benchmark tách `wall time`, `CPU time`, `peak RSS`, queue wait và model time để phân biệt control-plane gain khỏi network/model cost.

## Corpus cục bộ

Chuẩn bị snapshot cố định gồm 5.000 HTML, assets và expected discovery graph. Chạy Python fallback đã tối ưu và Rust trên cùng máy, warm cache giống nhau:

```bash
/usr/bin/time -v uv run --extra python-fallback python scripts/benchmark_python.py fixtures/corpus
/usr/bin/time -v target/release/mmrag-ingest-rs sync --config fixtures/benchmark.yaml
```

So sánh URL, primary/cross tree, title, ordered Markdown, links, images và published date. Gate: URL/tree/link parity >= 99.99%; không mất nội dung có nghĩa. Với 100.000 URL/1 triệu edge, Rust phải đạt ít nhất 2x throughput hoặc giảm >=40% peak RSS.

## Live SICT

Giữ `0.75 req/s`, cùng user-agent/retry và tập representative page: homepage, tin bài, gallery, quy chế PDF, XLS và soft-404. Gate: error rate không tăng, wall time không chậm hơn Python baseline quá 5%. Không diễn giải rate-limit wait là CPU regression.

## Fault injection

- Tắt ML worker giữa request: job còn durable, hết lease có thể retry, chỉ một active page version.
- Tắt Qdrant: sync hoàn tất với `index_pending`; outbox được giữ để rebuild/retry.
- Tắt Obscura: HTTP sync hoàn tất; export báo `render_pending`.
- Chạy sync hai lần không đổi: lần hai có zero parser/OCR/embed jobs.
- Gửi path ngoài CAS, frame >32 MiB hoặc protocol version sai: worker từ chối.

## Image size gates

Sau build, đo bằng:

```bash
docker image inspect mmrag-ingest:lite --format '{{.Size}}'
docker history mmrag-ingest:balanced
docker run --rm --entrypoint python mmrag-ingest:balanced -c \
  'import importlib.util; assert all(importlib.util.find_spec(n) is None for n in ("torch", "docling", "crawl4ai", "playwright", "paddle", "paddlex", "sentence_transformers"))'
```

Gate: lite <200 MiB compressed, Obscura <80 MiB và balanced <2 GiB không tính model volume.

## Kết quả smoke build hiện tại

Đo bằng `docker image inspect ... --format '{{.Size}}'` trên máy phát triển ngày
2026-08-12:

- `lite`: 37.200.130 byte.
- `balanced`: 203.399.980 byte, giảm 78,3% so với baseline 937.283.049 byte.
- `browser-worker`: 108.837.484 byte, giảm 66,5% so với adapter Crawl4AI 324.807.151 byte.
- `local-layout-worker`: 651.745.474 byte; chỉ pull/chạy khi cần Docling/Torch/LibreOffice.
- Obscura `v0.2.0`: 70.676.197 byte.

Runtime `balanced` đã xác nhận không có Torch, Docling, Crawl4AI,
Playwright, Paddle/PaddleX/SentenceTransformers; RapidOCR ONNX đã inference thành công và parser
lite đã đọc DOCX/XLSX/PPTX. Runtime `local-layout-worker` xác nhận
`torch==2.13.0+cpu`, `torch.version.cuda is None`, Docling 2.119.0 và LibreOffice 7.4.7.2.
Cả hai không có cache browser Playwright. Đây là smoke/build gate; các gate 5.000 HTML,
100.000 URL/1 triệu edge và live SICT vẫn phải chạy trên corpus chuẩn trước khi công bố
số liệu hiệu năng.
