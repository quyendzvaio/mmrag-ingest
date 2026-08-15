# mmrag-ingest

Framework Apache-2.0 thu thập và đồng bộ dữ liệu Multimodal-RAG theo cây nội dung. Rust là control plane mặc định; Python chỉ được nạp trong các worker chuyên biệt khi cần browser, tài liệu hoặc model ML.

> **Deployment target:** hai EC2 `2 vCPU / 4 GB`, S3 immutable artifacts, SQS enrichment
> queue, ECR/SSM rollout và GitHub Actions OIDC. PDF/Docling không nằm trong target product.
> Runtime S3/SQS vẫn đang ở milestone M1; workflow hiện chỉ provision/publish/smoke foundation
> và không giả lập distributed runtime đã hoàn tất.

- Yêu cầu sản phẩm và acceptance gates: [docs/PRD.md](docs/PRD.md)
- Kiến trúc module/AWS: [docs/architecture.md](docs/architecture.md)
- Runbook GitHub/AWS: [docs/deployment.md](docs/deployment.md)
- Tiến độ triển khai: [GitHub milestones](https://github.com/quyendzvaio/mmrag-ingest/milestones)

```text
Python SDK / Rust CLI
          │
          ▼
 Rust core: HTTP · scheduler · SQLite/WAL · CAS · tree · Qdrant
          │ Unix socket 0600 + MessagePack
     ┌────┴─────┐
     ▼          ▼
 browser       ML worker
 Playwright    document-lite · RapidOCR · FastEmbed
 Obscura CDP       │
                   └─ Docling local-layout (tùy chọn)
```

## Chạy nhanh

Mặc định artifact nằm trong `./data`. Nếu dùng ổ dữ liệu riêng, mount ổ
trước rồi trỏ Compose tới một thư mục trên ổ đó:

```bash
export MMRAG_DATA_DIR=/duong/dan/tren/o-du-lieu/mmrag-data
docker compose run --rm ingest status --site sict
```

Không đặt Qdrant/model volume trên NTFS; `MMRAG_DATA_DIR` chỉ chứa trạng thái crawl
SQLite và artifact/CAS. Trước mỗi lần chạy, dùng `findmnt --target "$MMRAG_DATA_DIR"` hoặc
`df -h "$MMRAG_DATA_DIR"` để chắc chắn ổ đã được mount; nếu không Docker có thể
ghi nhầm trở lại ổ hệ thống.

Profile `lite` không có Python, Torch, Docling, Playwright hay model:

```bash
docker compose --profile lite run --rm ingest-lite discover --site sict
docker compose --profile lite run --rm ingest-lite sync --site sict
docker compose --profile lite run --rm ingest-lite status --site sict
```

`lite` crawl HTTP và tạo durable jobs cho các bước ML còn thiếu. `balanced` là profile mặc định: OCR/embedding ONNX và parser nhẹ cho PDF có text layer, DOCX, XLSX, PPTX. Nó không chứa Torch, Docling, LibreOffice, Playwright hay browser binary.

```bash
docker compose run --rm ingest validate --site sict --pull-models
docker compose run --rm ingest sync --site sict
docker compose --profile browser up -d qdrant obscura browser-worker
docker compose run --rm ingest export-tree --site sict --tree tuyen_sinh
docker compose run --rm ingest search --site sict --tree tuyen_sinh --query "học phí CNTT"
```

Chỉ bật Docling local khi PDF scan/bố cục phức tạp hoặc tệp Office cũ thực sự cần nó:

```bash
docker compose --profile local-layout up -d qdrant local-layout-worker
docker compose --profile local-layout run --rm ingest-local-layout sync --site sict
```

`MMRAG_DOCUMENT_PARSER=docling` là override tường minh. Không bật override thì parser `lite` được dùng; page rỗng/text layer thiếu sẽ báo `document_layout_required` để retry bằng worker nặng.

Cài development local bằng uv (không cài vào `~/.local`):

```bash
uv sync --locked --extra python-fallback
uv run maturin develop --uv
uv run mmrag-ingest discover --site sict
```

Không chạy `pip install -e .[...]` bằng Python user/global. Lệnh trần
`mmrag-ingest` trong `~/.local/bin` có thể là CLI Python cũ và kéo CUDA,
Paddle, SentenceTransformers hoặc Crawl4AI vào chung môi trường. Kiểm tra bằng:

```bash
command -v mmrag-ingest
mmrag-ingest --version
```

Trong production, dùng `docker compose run --rm ingest ...`. Khi phát triển local,
chỉ dùng `uv run mmrag-ingest ...` trong `.venv` của repository.

Worker cân bằng cần `uv sync --locked --extra balanced`; local layout thêm `--extra documents-local`. Model nằm trong cache/volume và không được bake vào image. Không chạy `playwright install`: browser worker chỉ kết nối Obscura bằng CDP.

## Profile dung lượng

Kết quả build ngày 2026-08-12, không tính model volume:

| Profile | Kích thước image | Chức năng |
|---|---:|---|
| `lite` | 37,2 MB | Rust HTTP/state/CAS/Qdrant |
| `balanced` | 203,4 MB | ONNX OCR/embed + Office/PDF-lite |
| `browser-worker` | 108,8 MB | Playwright CDP, không browser binary |
| `local-layout-worker` | 651,7 MB | Docling + CPU Torch + LibreOffice |

`crawl4ai-browser-worker` vẫn tồn tại là adapter tương thích cho site cần hook riêng của Crawl4AI, nhưng không nằm trong deployment mặc định.

## Xử lý sự cố nhanh

- `discovered: 0, rejected: 1` trên homepage: rebuild `ingest`; parser hiện fallback
  sang `main/article/body` khi selector bài viết không tồn tại trên menu/homepage.
- `config not found: sites/...`: service Compose phải mount `./sites:/app/sites:ro`;
  file [compose.yaml](compose.yaml) hiện đã mount cho mọi ingest/worker service.
- Cảnh báo Qdrant client/server lệch version: chạy `docker compose pull qdrant`
  và `docker compose up -d qdrant`; server được pin tại `v1.18.3`.
- Thiếu Obscura hoặc LibreOffice là warning của capability tùy chọn,
  không làm `validate` thất bại khi HTTP/parser-lite vẫn hoạt động.

## Public API

```python
from mmrag_ingest import IngestionEngine

engine = IngestionEngine.from_config("sites/sict.yaml")
engine.discover()
engine.sync()
engine.export_tree("tuyen_sinh", format="pdf")
hits = engine.search("học phí ngành CNTT", tree_ids=("tuyen_sinh",))
engine.status()
```

Python SDK gọi native Rust theo command thô, không crossing cho từng URL/chunk. Mọi search bắt buộc có `site_id + tree_id + active=true` ở Qdrant.

## Artifact và incremental sync

```text
data/{site_id}/
├── state.sqlite3
├── objects/{sha-prefix}/{sha}.{ext}
├── pages/{page_id}/{content_hash}/
│   ├── manifest.json
│   ├── raw.html
│   └── clean.md
├── trees/{tree_id}/manifest.json
├── runs/{run_id}.json
├── worker-output/
└── exports/{tree_id}.pdf
```

SQLite dùng WAL và durable `jobs`/`index_outbox`. Page không đổi chỉ so nội dung và asset hash; không tạo parser, OCR hoặc embedding job. Worker/model crash không tạo page version hay Qdrant UUID trùng. `bootstrap_since` chỉ là giới hạn dưới của lần bootstrap, không phải cutoff trên.

## Playwright hiện thông báo gì?

Thông báo trong attachment là thiếu browser revision `chromium_headless_shell-1234` dưới `~/.cache/ms-playwright`. Nó xảy ra khi Python package Playwright đã được cài/cập nhật nhưng browser binary tương ứng chưa được tải; đây không phải lỗi crawler SICT.

Kiến trúc mới loại nguyên nhân đó khỏi deployment: không cài Chromium/Chrome bằng Playwright và không gọi `BrowserType.launch()`. Browser worker dùng `connect_over_cdp()` tới sidecar Obscura đã pin version/digest. Khi Obscura tắt, HTTP sync vẫn chạy và render được ghi `render_pending`/`browser_unsupported`.

Nếu vẫn chạy Python fallback cũ ngoài Docker, có thể dùng Chrome hệ thống qua channel hoặc tải shell bằng `python -m playwright install --only-shell chromium`; hai cách đó không thuộc profile production mới.

## Identity có kiểm soát

Identity mặc định tắt. Framework hỗ trợ anonymous face observations và closed-set registry có bằng chứng ủy quyền. Kết quả máy chỉ là `candidate`; chỉ `confirmed IdentityLink` do quản trị viên duyệt mới xuất hiện trong public retrieval. Không có endpoint dùng ảnh upload tùy ý để xác định người lạ, không bulk-export khuôn mặt và không suy diễn thuộc tính nhạy cảm.

Biometric template nằm ngoài chunk/Qdrant/PDF, trong encrypted store riêng. Page/ảnh đổi sẽ vô hiệu hóa link liên quan; thu hồi ủy quyền loại template và identity link khỏi active store. Xem [SECURITY.md](SECURITY.md).

## Phát triển và kiểm thử

```bash
uv run --extra python-fallback pytest
docker run --rm -v "$PWD":/work -w /work rust:1.91-bookworm cargo test --locked --all-features
docker compose config
```

Thiết kế chi tiết nằm ở [docs/architecture.md](docs/architecture.md), còn quy trình benchmark/parity nằm ở [docs/benchmark.md](docs/benchmark.md).
