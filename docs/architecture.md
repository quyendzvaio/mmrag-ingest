# Kiến trúc AWS hai host cho SICT Multimodal-RAG

## 1. System context

```text
GitHub Actions --OIDC--> AWS IAM
      |                    |
      +---- image -------> ECR
                           |
                           +--SSM rollout--------------------------+
                                                                    |
SICT --> EC2-A ingestion --> S3 immutable artifacts --> EC2-B services
              |                     ^                      |
              +---- SQS jobs -------+------ results -------+
                                                           |
                                                     Qdrant + query
```

Hai EC2 dùng `t3.medium` (`2 vCPU / 4 GB`) trong cùng VPC/subnet và Region. Default deployment
dùng public subnet nhưng security group không có inbound rule; private subnet có NAT/VPC
endpoints có thể tắt public IP. S3 là
artifact store dùng chung qua object interface; không mount S3 thành POSIX filesystem.
Cross-host enrichment dùng SQS. Unix socket chỉ tồn tại nội bộ EC2-B tại `/run/mmrag`.

## 2. Ranh giới module

### IngestionEngine

Interface công khai vẫn nhỏ:

```python
engine = IngestionEngine.from_config("sites/sict.yaml")
engine.discover()
engine.sync()
engine.status()
engine.search(...)
```

Rust implementation sở hữu canonical URL, discovery graph, tree assignment, rate limiting,
incremental state machine, durable job identity, active version và index outbox. Caller không
cần biết artifact nằm local hay S3 và job chạy local hay qua SQS.

### ArtifactStore seam

```text
put(bytes, metadata) -> ArtifactRef(uri, sha256, size, mime)
get(ArtifactRef)      -> verified byte stream
exists(sha256)        -> bool
```

Adapters:

- `LocalArtifactStore`: development/test fixture.
- `S3ArtifactStore`: production, immutable object key và checksum verification.

SQLite và Qdrant không đi qua seam này vì chúng cần database filesystem semantics, không phải
object semantics.

### EnrichmentQueue seam

```text
enqueue(JobSpec) -> job_id
receive()         -> leased JobSpec
complete(job_id, ResultRef)
fail(job_id, ErrorCode)
```

Adapters:

- `LocalWorkerQueue`: Unix socket + SQLite cho development.
- `SqsWorkerQueue`: jobs/results/DLQ cho deployment hai EC2.

`job_id` xác định từ operation, artifact SHA-256, processor/model/prompt/options version. SQS
có thể phát lại message; SQLite unique key, immutable result object và deterministic Qdrant ID
đảm bảo exactly-once logic.

## 3. EC2-A: ingestion role

Chỉ chạy Rust binary:

- shared `reqwest::Client`, robots, sitemap/menu/BFS và HTTP-first crawl;
- HTML parsing, ordered DOM blocks, link/image occurrence extraction;
- SQLite WAL cho frontier, versions, edges, jobs, outbox và audit;
- S3 streaming upload và SQS producer/result consumer;
- bounded local spool trên EBS ext4.

EC2-A không cài Python, ONNX, OCR, image model, Qdrant hoặc browser. Concurrency HTTP mặc định
là 2 nhưng domain limiter của SICT giữ `0.75 request/s`. Mục tiêu peak RSS dưới `1.5 GB`.

Khi S3 hoặc SQS lỗi, transaction không được đánh dấu complete. Retry dùng exponential backoff
có jitter. Khi EC2-B lỗi, discovery/sync vẫn tiếp tục và enrichment job giữ `pending`.

## 4. EC2-B: services role

EC2-B chạy:

- query interface và tree-aware retrieval;
- Qdrant trên encrypted EBS ext4, vector/payload on-disk;
- một ML worker tuần tự: RapidOCR ONNX, FastEmbed text/image, YuNet/SFace;
- Lightpanda escalation cho page thật sự cần JavaScript;
- external Vision adapter cho poster/chart được policy chọn.

Interactive query có priority cao hơn background enrichment. Worker chỉ giữ một model family
trong RAM và unload sau 60 giây idle. Cgroup budgets:

| Process | Budget |
|---|---:|
| Qdrant | 600 MiB |
| ML worker | 1.5 GiB |
| Browser | 500 MiB |
| Query/supervisor | 300 MiB |

Tổng peak RSS mục tiêu dưới `3.2 GB`. Hai GB swap là emergency buffer, không phải normal working
memory. Local VLM, Docling, Torch và LibreOffice bị cấm trong profile này.

## 5. Artifact và message contract

S3 layout:

```text
sites/{site_id}/
  objects/{sha256-prefix}/{sha256}
  pages/{page_id}/{page_version}/raw.html
  pages/{page_id}/{page_version}/clean.json
  worker-results/{job_id}.json
  runs/{run_id}.json
  backups/{sqlite|qdrant}/...
```

Worker protocol v2:

```json
{
  "protocol_version": 2,
  "job_id": "uuid-v5",
  "operation": "image.ocr",
  "artifact_uri": "s3://bucket/sites/sict/objects/...",
  "artifact_sha256": "...",
  "processor_id": "rapidocr",
  "model_version": "...",
  "options_hash": "..."
}
```

Raw bytes không đi qua SQS. Worker role chỉ được đọc prefix input và ghi result prefix. Worker
tải vào sandbox tạm, kiểm tra hash, xử lý và xóa file. Message sai version/hash/prefix đi thẳng
vào normalized failure path, không retry vô hạn.

## 6. Multimodal domain model

`ImageAsset` là bytes deduplicate; `ImageOccurrence` là một lần asset xuất hiện trên một page
version. Occurrence giữ DOM order, section, event và evidence edges:

- OCR trong pixel có bbox/confidence;
- caption/alt do tác giả khai báo;
- heading và block trước/sau;
- Vision description được đánh dấu derived.

Retrieval ảnh resolve theo:

```text
query image
  -> exact/pHash + visual vector + OCR + optional closed-set face
  -> ranked ImageOccurrence
  -> EventRecord/PageVersion
  -> sibling content images + context blocks + confirmed people
```

Face lookup chỉ chạy với authorized registry. Unknown face bị discard, không lưu template. Chỉ
confirmed identity link mới vào public result. Query image gốc ở RAM; encrypted query embedding
cache trên EBS có TTL 15 phút.

## 7. Index invariant

SQLite + S3 là source of truth; Qdrant có thể rebuild. Một collection có named vectors `text`
và `image`. Point ID xác định từ `site_id + block_id`; payload bắt buộc có:

```text
site_id, tree_id, subtree_path, page_id, page_version,
block_id, modality, source_url, active
```

Mọi search phải có `site_id + tree_id + active=true`. Qdrant downtime chỉ làm outbox thành
`index_pending`, không rollback page ingestion.

## 8. PDF policy

Không có PDF pipeline. Framework không render page PDF, parse/OCR PDF, merge tree PDF hoặc cài
Docling/LibreOffice/pypdf/reportlab. PDF link chỉ lưu `DocumentReference` metadata. Tree export
chỉ có Markdown và JSONL.

## 9. Security và deployment

- GitHub Actions dùng OIDC assume role; không có static AWS secret.
- Image push vào hai ECR repository theo immutable commit SHA.
- Rollout qua SSM, EC2 không cần inbound SSH.
- Instance profiles cấp quyền tối thiểu theo role.
- S3 encryption/versioning, EBS encryption và SQS SSE được bật.
- Production rollout dùng image digest; rollback chọn digest trước đó.
- CI deploy foundation hiện chỉ pull image + smoke validation. Runtime S3/SQS chỉ được enable
  sau khi M1 trong [PRD](PRD.md) đạt acceptance gate.

## 10. Failure modes

| Failure | Behavior |
|---|---|
| SICT timeout/429 | Domain backoff, frontier giữ retry state |
| S3 unavailable | Không commit artifact/page version |
| SQS duplicate | Deterministic job/result deduplicate |
| Services EC2 down | Crawl tiếp tục, enrichment backlog tăng |
| Qdrant down | Ghi index outbox, source of truth không đổi |
| Worker OOM | Lease hết hạn, restart/backoff, model concurrency vẫn 1 |
| Unknown face | Trả unknown, không persistent template |
| GitHub deploy lỗi | EC2 giữ image digest trước đó |

## 11. Implementation status

Rust/local adapters và worker protocol v2 local đã tồn tại. Protocol v2 dùng `artifact_uri`,
`artifact_sha256`, `options_hash` và deterministic job identity; local worker chỉ resolve
`file://` bên trong CAS rồi kiểm tra hash trước inference. S3 store và SQS adapter vẫn cần triển
khai ở milestone M1; remote worker sẽ materialize `s3://` vào sandbox trước khi đi qua cùng
validation interface. Hạ tầng và deployment foundation có thể provision trước, nhưng không
được quảng bá runtime distributed là hoàn tất cho đến khi parity/idempotency tests qua.
