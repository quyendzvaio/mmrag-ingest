# PRD: SICT Multimodal-RAG ingestion and retrieval

## 1. Mục tiêu sản phẩm

Xây dựng nền tảng luôn đồng bộ dữ liệu công khai từ `https://sict.haui.edu.vn/vn`, liên kết
text, ảnh, người và sự kiện để chatbot trả lời có nguồn. Hệ thống phải chạy được trên hai
EC2 `2 vCPU / 4 GB RAM`, dùng S3 làm immutable artifact store và SQS làm durable enrichment
queue.

Thành công được đo bằng bốn outcome:

1. Trang mới hoặc trang thay đổi xuất hiện trong active index sau một chu kỳ sync mà không
   crawl và embedding lại toàn site.
2. Ảnh truy vấn tìm được event/page nguồn, các ảnh nội dung cùng event và context bao quanh.
3. Truy vấn người bằng tên/chức vụ trả profile công khai, ảnh và sự kiện đã xác nhận.
4. Người ngoài closed-set registry không bị gán tên; hệ thống trả `unknown` thay vì ép top-1.

## 2. Người dùng và use case bắt buộc

### Người dùng chatbot

- Gửi ảnh kèm câu hỏi “đây là giáo viên nào hay sự kiện nào?”.
- Gửi ảnh không có text; router tự chạy exact/near-duplicate, visual, OCR, event và closed-set
  face lookup.
- Tìm bằng text: “hiệu trưởng Trường Công nghệ thông tin và Truyền thông” hoặc “thầy Đặng
  Trọng Hợp”.
- Nhận câu trả lời gồm nguồn chính thức, event phù hợp, ảnh cùng page và các block context
  có nhãn bằng chứng.

### Quản trị viên dữ liệu

- Theo dõi discovery/sync/enrichment backlog và lỗi.
- Duyệt hoặc từ chối identity candidate.
- Thu hồi quyền xử lý và làm identity/link liên quan biến mất khỏi active retrieval.
- Rebuild Qdrant hoàn toàn từ SQLite + S3.

### Người vận hành

- Deploy bằng GitHub Actions OIDC, ECR và SSM; không lưu AWS access key trong GitHub.
- Nâng cấp từng role độc lập và rollback theo immutable image digest.
- Tiếp tục crawl khi enrichment host hoặc Qdrant tạm ngừng.

## 3. Yêu cầu chức năng

### Discovery và incremental sync

- Sitemap trước, menu/BFS fallback; canonical URL, robots, soft-404 và link-loop protection.
- `bootstrap_since: 2022-01-01` là mốc dưới của bootstrap, không phải cutoff trên.
- Mỗi page có đúng một `primary_tree_id`; quan hệ phụ nằm trong `cross_tree_ids`.
- Hash tách riêng page text, image occurrence graph và asset bytes để chỉ chạy lại phần đổi.
- URL mất ba lần reconciliation liên tiếp mới tombstone.

### Image grounding

Mỗi lần ảnh xuất hiện là một `ImageOccurrence`, tách khỏi asset deduplicate. Evidence bắt buộc
giữ riêng:

- `intrinsic_ocr`: text thật trong pixel, bbox và confidence;
- `explicit_caption`, `alt_text`;
- `section_heading`, `context_before`, `context_after`;
- `vision_description`: suy luận, không được coi là source text.

Ảnh trúng retrieval phải resolve được `occurrence -> page version -> event -> sibling images`.
Tên gần ảnh không tự động chứng minh danh tính.

### Person và event retrieval

- Role lookup dùng lịch sử chức vụ có hiệu lực, không hard-code tên người.
- Face lookup chỉ so với registry đã được ủy quyền và quản trị viên xác nhận.
- Ảnh nhiều mặt ưu tiên event trước, sau đó liệt kê những người confirmed.
- `0.80` chỉ là calibrated visual/event score; face decision dùng calibration riêng, quality
  gate, top-1/top-2 margin và fail-closed.
- Ảnh upload không được lưu; embedding query mã hóa có TTL 15 phút.

### Tài liệu ngoài phạm vi

- Không render, parse, OCR, merge hoặc export PDF.
- Không cài Docling, LibreOffice, pypdf, reportlab hoặc local layout/VLM model.
- PDF link chỉ được giữ dưới dạng metadata có URL, title, MIME và source page.
- Tree export chỉ hỗ trợ Markdown/JSONL.

## 4. Yêu cầu phi chức năng

- EC2 ingestion peak RSS `< 1.5 GB`; EC2 services peak RSS `< 3.2 GB`.
- Ingestion giữ đúng rate limit SICT `0.75 request/s`.
- SQS redelivery không tạo duplicate page version, asset, job result hoặc Qdrant point.
- Mọi Qdrant query bắt buộc filter `site_id + tree_id + active=true`.
- Artifact lớn không đi qua SQS; message chỉ chứa S3 URI, hash và processor identity.
- SQLite/Qdrant/Unix socket chỉ nằm trên EBS ext4, không nằm trên S3 mount hoặc NTFS.
- Identity view/review/revoke được audit nhưng không log ảnh hay biometric template.

## 5. Deployment và vận hành

- `ingestion` EC2: Rust HTTP crawler/parser, SQLite state, S3 adapter và SQS producer/result
  consumer.
- `services` EC2: query interface, Qdrant, một ML worker tuần tự, Lightpanda escalation và
  external Vision adapter.
- Cả hai EC2 cùng VPC/subnet và AWS Region; dùng instance role. Default VPC có thể dùng public
  IP nhưng security group không có inbound rule; private subnet dùng NAT/VPC endpoints.
- S3 versioning + encryption; SQS jobs/results + DLQ; ECR tách image theo role.
- GitHub Actions: CI trên pull request; deploy main/workflow_dispatch qua OIDC, ECR và SSM.
- Nếu service host ngừng hoạt động, crawler vẫn ghi artifact/job `pending`; backlog được xử lý
  sau khi host phục hồi.

## 6. Milestone và acceptance gate

### M0 — repository và deployment foundation

- GitHub repository, CI, CloudFormation, ECR publish và SSM smoke deployment hoạt động.
- Không có static AWS key trong repository/GitHub Actions.

### M1 — S3/SQS split runtime

- Rust `ArtifactStore` hỗ trợ local và S3 URI.
- Worker protocol v2 dùng artifact URI; SQS jobs/results idempotent và có DLQ.
- EC2 ingestion sync được khi EC2 services tắt.

### M2 — image/event grounding

- OCR giữ bbox/line confidence; occurrence graph giữ DOM order và surrounding context.
- Held-out event image đạt top-1 event retrieval ít nhất 90%.
- Related images chỉ gồm active content images cùng event/page version.

### M3 — controlled person retrieval

- YuNet/SFace thay raw grayscale feature.
- Validation đạt FAR không quá 0.1%; thiếu calibration không trả tên.
- Unknown face không tạo persistent observation/template.

### M4 — production readiness

- 24 giờ soak test không OOM trên hai EC2 `t3.medium`.
- Backup/restore SQLite và Qdrant từ S3 được kiểm chứng.
- Rollback image digest qua SSM hoàn tất mà không mất crawl state.

## 7. Không nằm trong phiên bản này

- Nhận diện người lạ ngoài authorized registry.
- Suy diễn tuổi, giới tính, dân tộc, sức khỏe hoặc thuộc tính nhạy cảm từ ảnh.
- GPU, local VLM, PDF pipeline, bulk face export hoặc public biometric endpoint.
- Multi-region active-active hoặc autoscaling nhiều ML worker.

## 8. Trạng thái hiện tại

Rust core, Python worker, filesystem CAS, SQLite, Qdrant adapter và các model nền đã có
scaffold. Worker protocol v2 local đã dùng artifact URI, kiểm tra artifact/options hash và
định danh job theo toàn bộ processor contract; job protocol v1 được migrate thành `obsolete`
thay vì dispatch lại. S3/SQS transport, image occurrence evidence đầy đủ, SFace identity
matching và query interface end-to-end vẫn là các milestone chưa hoàn tất. CI/CD chỉ được phép
deploy foundation và smoke validation cho đến khi M1 đạt acceptance gate.

Backlog và acceptance checklist được theo dõi tại
[GitHub milestones](https://github.com/quyendzvaio/mmrag-ingest/milestones); tài liệu này là
nguồn yêu cầu, còn issue GitHub là nguồn trạng thái thực thi.
