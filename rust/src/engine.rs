use crate::{
    config::SiteConfig,
    discovery::{DiscoveryEngine, DiscoveryResult},
    domain::{allowed, assign_tree, content_hash, page_id, DiscoveredPage, FetchedPage, ImageRef},
    http::HttpFetcher,
    index::{QdrantIndex, VectorPoint},
    parser::chunk_markdown,
    state::StateStore,
    storage::ArtifactStore,
    worker::{WorkerClient, WorkerRequest},
};
use anyhow::{Context, Result};
use chrono::Utc;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    time::Instant,
};
use url::Url;

pub struct CoreEngine {
    pub config: SiteConfig,
    state: StateStore,
    artifacts: ArtifactStore,
    fetcher: HttpFetcher,
}

#[derive(Default)]
struct Counts {
    discovered: usize,
    new: usize,
    unchanged: usize,
    updated: usize,
    moved: usize,
    missing: usize,
    tombstoned: usize,
    skipped: usize,
    failed: usize,
    parsed: usize,
    indexed: usize,
    assets: usize,
    ocr_calls: usize,
    cache_hits: usize,
    index_pending: usize,
}

struct PreparedAsset {
    reference: Option<ImageRef>,
    source_url: String,
    digest: String,
    path: PathBuf,
    mime_type: String,
    etag: Option<String>,
    last_modified: Option<String>,
    document: bool,
    wants_ocr: bool,
}

enum Dispatch {
    Completed(Value),
    Cached(Value),
    Pending,
}

impl CoreEngine {
    pub fn from_config(path: impl AsRef<Path>) -> Result<Self> {
        let config = SiteConfig::load(path)?;
        let state = StateStore::open(&config.site_dir().join("state.sqlite3"))?;
        let artifacts = ArtifactStore::new(config.site_dir())?;
        let fetcher = HttpFetcher::new(&config)?;
        Ok(Self {
            config,
            state,
            artifacts,
            fetcher,
        })
    }

    async fn discover_internal(&self) -> Result<DiscoveryResult> {
        DiscoveryEngine::new(&self.config, self.state.clone(), self.fetcher.clone())
            .run()
            .await
    }

    pub async fn discover(&self) -> Result<Value> {
        let started = Instant::now();
        let result = self.discover_internal().await?;
        let mut by_tree = HashMap::<String, usize>::new();
        for item in &result.pages {
            let fetched = result.fetched.get(&item.url);
            let assignment = assign_tree(&self.config, &item.url);
            *by_tree
                .entry(assignment.primary_tree_id.clone())
                .or_default() += 1;
            let existing = self.state.page(&item.url)?;
            self.state.upsert_page(
                &page_id(&item.url),
                &item.url,
                fetched.map(|page| page.title.as_str()).unwrap_or(""),
                &assignment.primary_tree_id,
                &assignment.cross_tree_ids,
                &assignment.subtree_path,
                existing
                    .as_ref()
                    .and_then(|value| value["content_hash"].as_str()),
                existing
                    .as_ref()
                    .and_then(|value| value["published_at"].as_str()),
                existing
                    .as_ref()
                    .and_then(|value| value["state"].as_str())
                    .unwrap_or("new"),
                true,
                item.parent_url.as_deref(),
                item.depth,
                existing
                    .as_ref()
                    .and_then(|value| value["artifact_dir"].as_str()),
            )?;
        }
        Ok(json!({
            "site_id": self.config.site_id,
            "discovered": result.pages.len(),
            "by_tree": by_tree,
            "external_links": result.external_links.len(),
            "rejected": result.rejected.len(),
            "phase_timings_ms": {"discovery": started.elapsed().as_millis()},
            "runtime": {"core": "rust", "version": env!("CARGO_PKG_VERSION")}
        }))
    }

    pub async fn sync(&self) -> Result<Value> {
        let run_id = uuid::Uuid::new_v4().simple().to_string();
        let started_at = Utc::now();
        let total = Instant::now();
        let discovery_started = Instant::now();
        let result = self.discover_internal().await?;
        let discovery_ms = discovery_started.elapsed().as_millis();
        let mut counts = Counts {
            discovered: result.pages.len(),
            ..Default::default()
        };
        let mut errors = Vec::new();
        let mut seen = Vec::new();
        let process_started = Instant::now();
        let mut ml = workers_enabled(&self.config)
            .then(|| WorkerClient::new(&self.config, self.state.clone(), "ml"));
        let mut tree_pages: HashMap<String, Vec<Value>> = HashMap::new();

        for item in result.pages {
            let Some(fetched) = result.fetched.get(&item.url) else {
                continue;
            };
            seen.push(item.url.clone());
            match self.sync_page(&item, fetched, &mut ml, &mut counts).await {
                Ok((tree, manifest)) => tree_pages.entry(tree).or_default().push(manifest),
                Err(error) => {
                    counts.failed += 1;
                    errors.push(format!("{}: {error:#}", item.url));
                }
            }
        }
        let processing_ms = process_started.elapsed().as_millis();
        let (missing, tombstoned) = self
            .state
            .mark_missing(&seen, self.config.sync.tombstone_after_misses)?;
        counts.missing = missing;
        counts.tombstoned = tombstoned;
        for (tree, pages) in tree_pages {
            self.artifacts.write_tree(
                &tree,
                &json!({
                    "site_id": self.config.site_id,
                    "tree_id": tree,
                    "generated_at": Utc::now().to_rfc3339(),
                    "pages": pages,
                }),
            )?;
        }
        let (pending_jobs, pending_index_batches) = self.state.pending_counts()?;
        let finished = Utc::now();
        let report = json!({
            "run_id": run_id,
            "site_id": self.config.site_id,
            "started_at": started_at.to_rfc3339(),
            "finished_at": finished.to_rfc3339(),
            "discovered": counts.discovered,
            "new": counts.new,
            "unchanged": counts.unchanged,
            "updated": counts.updated,
            "moved": counts.moved,
            "missing": counts.missing,
            "tombstoned": counts.tombstoned,
            "skipped": counts.skipped,
            "failed": counts.failed,
            "parsed": counts.parsed,
            "indexed": counts.indexed,
            "assets": counts.assets,
            "ocr_calls": counts.ocr_calls,
            "vlm_calls": 0,
            "cache_hits": counts.cache_hits,
            "index_pending": counts.index_pending,
            "pending_jobs": pending_jobs,
            "pending_index_batches": pending_index_batches,
            "estimated_cost_usd": 0.0,
            "errors": errors,
            "phase_timings_ms": {
                "discovery": discovery_ms,
                "processing": processing_ms,
                "total": total.elapsed().as_millis(),
            },
            "runtime": {"core": "rust", "version": env!("CARGO_PKG_VERSION")},
        });
        self.state.save_run(&report)?;
        self.artifacts.write_run(&run_id, &report)?;
        Ok(report)
    }

    async fn sync_page(
        &self,
        item: &DiscoveredPage,
        fetched: &FetchedPage,
        ml: &mut Option<WorkerClient>,
        counts: &mut Counts,
    ) -> Result<(String, Value)> {
        if fetched.error.is_some() || fetched.soft_404 || fetched.status_code >= 400 {
            anyhow::bail!("fetch rejected: {:?}", fetched.error);
        }
        let existing = self.state.page(&item.url)?;
        if existing.is_none() {
            if let (Some(lower), Some(published)) =
                (&self.config.bootstrap_since, &fetched.published_at)
            {
                if published.get(..10).unwrap_or(published) < lower.as_str() {
                    counts.skipped += 1;
                    return Ok((
                        assign_tree(&self.config, &item.url).primary_tree_id,
                        json!({"url": item.url, "skipped": "bootstrap_lower_bound"}),
                    ));
                }
            }
        }

        // Only bytes and hashes are prepared here. No parser/model job may run until the
        // active page version has been compared with the previous version.
        let assets = self.prepare_assets(fetched).await;
        let mut fingerprints = assets
            .iter()
            .map(|asset| format!("{}:{}", asset.source_url, asset.digest))
            .collect::<Vec<_>>();
        fingerprints.sort();
        let version = hex::encode(Sha256::digest(
            format!(
                "{}\n{}",
                content_hash(&fetched.title, &fetched.markdown),
                fingerprints.join("\n")
            )
            .as_bytes(),
        ));
        let assignment = assign_tree(&self.config, &item.url);
        let page_id_value = page_id(&item.url);
        let previous = existing
            .as_ref()
            .and_then(|value| value["content_hash"].as_str());
        let moved = existing
            .as_ref()
            .and_then(|value| value["primary_tree_id"].as_str())
            .map(|tree| tree != assignment.primary_tree_id)
            .unwrap_or(false);
        if previous == Some(&version) && !moved {
            counts.unchanged += 1;
            counts.cache_hits += 1;
            self.state.upsert_page(
                &page_id_value,
                &item.url,
                &fetched.title,
                &assignment.primary_tree_id,
                &assignment.cross_tree_ids,
                &assignment.subtree_path,
                Some(&version),
                fetched.published_at.as_deref(),
                "unchanged",
                true,
                item.parent_url.as_deref(),
                item.depth,
                existing
                    .as_ref()
                    .and_then(|value| value["artifact_dir"].as_str()),
            )?;
            return Ok((
                assignment.primary_tree_id,
                json!({
                    "page_id": page_id_value,
                    "url": item.url,
                    "title": fetched.title,
                    "content_hash": version,
                    "active": true,
                }),
            ));
        }

        let state = if moved {
            counts.moved += 1;
            "moved"
        } else if previous.is_some() {
            counts.updated += 1;
            "updated"
        } else {
            counts.new += 1;
            "new"
        };
        if previous.is_some() {
            self.state.invalidate_page_relations(&page_id_value)?;
        }

        let event_id = format!("event-{page_id_value}");
        let mut asset_manifests = Vec::new();
        let mut extra_markdown = String::new();
        let mut image_blocks = Vec::<(String, String)>::new();
        let mut image_vectors = HashMap::<String, Vec<f32>>::new();

        for asset in assets {
            let asset_id = format!(
                "{}-{}",
                if asset.document { "document" } else { "image" },
                &asset.digest[..20]
            );
            self.state.upsert_asset(
                &asset_id,
                &asset.source_url,
                &asset.digest,
                &asset.path.display().to_string(),
                &asset.mime_type,
                &page_id_value,
                &version,
                (!asset.document).then_some(event_id.as_str()),
                asset.etag.as_deref(),
                asset.last_modified.as_deref(),
            )?;
            counts.assets += 1;
            asset_manifests.push(json!({
                "asset_id": asset_id,
                "url": asset.source_url,
                "sha256": asset.digest,
                "object_path": asset.path,
                "mime_type": asset.mime_type,
                "etag": asset.etag,
                "last_modified": asset.last_modified,
            }));

            if asset.document {
                if self.config.processing.docling_enabled {
                    let request = WorkerRequest::new(
                        "document.parse",
                        &asset.digest,
                        &asset.path,
                        format!("document-{}", self.config.processing.document_parser),
                        "v1",
                        "",
                        json!({
                            "source_url": asset.source_url,
                            "parser": self.config.processing.document_parser,
                        }),
                    );
                    match self.dispatch(ml, request).await? {
                        Dispatch::Completed(result) => {
                            if let Some(markdown) = result["markdown"].as_str() {
                                extra_markdown.push_str(&format!(
                                    "\n\n## Tài liệu đính kèm: {}\n\n{}",
                                    asset.source_url, markdown
                                ));
                            }
                        }
                        Dispatch::Cached(result) => {
                            counts.cache_hits += 1;
                            if let Some(markdown) = result["markdown"].as_str() {
                                extra_markdown.push_str(&format!(
                                    "\n\n## Tài liệu đính kèm: {}\n\n{}",
                                    asset.source_url, markdown
                                ));
                            }
                        }
                        Dispatch::Pending => counts.index_pending += 1,
                    }
                }
                continue;
            }

            let reference = asset.reference.as_ref().expect("image reference");
            let mut text = format!("{}\n{}", reference.alt, reference.context)
                .trim()
                .to_string();
            if asset.wants_ocr {
                let request = WorkerRequest::new(
                    "image.ocr",
                    &asset.digest,
                    &asset.path,
                    "rapidocr-onnx",
                    "v1",
                    "",
                    json!({}),
                );
                match self.dispatch(ml, request).await? {
                    Dispatch::Completed(result) => {
                        counts.ocr_calls += 1;
                        text = append_text(text, result["text"].as_str().unwrap_or(""));
                    }
                    Dispatch::Cached(result) => {
                        counts.cache_hits += 1;
                        text = append_text(text, result["text"].as_str().unwrap_or(""));
                    }
                    Dispatch::Pending => counts.index_pending += 1,
                }
            }
            let request = WorkerRequest::new(
                "image.embed_batch",
                &asset.digest,
                &asset.path,
                "fastembed-image",
                &self.config.images.clip_model,
                "",
                json!({}),
            );
            match self.dispatch(ml, request).await? {
                Dispatch::Completed(result) | Dispatch::Cached(result) => {
                    if let Some(vector) = json_vector(&result["vector"]) {
                        image_vectors.insert(asset_id.clone(), vector);
                    }
                }
                Dispatch::Pending => counts.index_pending += 1,
            }
            image_blocks.push((
                asset_id,
                if text.is_empty() {
                    format!("Image from {}", fetched.title)
                } else {
                    text
                },
            ));
        }

        let markdown = format!("{}{}", fetched.markdown, extra_markdown);
        let manifest = json!({
            "site_id": self.config.site_id,
            "page_id": page_id_value,
            "source_url": item.url,
            "content_hash": version,
            "title": fetched.title,
            "published_at": fetched.published_at,
            "primary_tree_id": assignment.primary_tree_id,
            "cross_tree_ids": assignment.cross_tree_ids,
            "subtree_path": assignment.subtree_path,
            "links": fetched.links,
            "assets": asset_manifests,
            "fetched_at": Utc::now().to_rfc3339(),
            "runtime": "rust",
        });
        let artifact_dir = self.artifacts.write_page(
            &page_id_value,
            &version,
            &fetched.raw_html,
            &markdown,
            &manifest,
        )?;

        let mut rows = Vec::new();
        for (order, text) in chunk_markdown(
            &markdown,
            self.config.processing.chunk_size,
            self.config.processing.chunk_overlap,
        )
        .into_iter()
        .enumerate()
        {
            let block_id = hex::encode(Sha256::digest(
                format!("{page_id_value}:{version}:{order}").as_bytes(),
            ))[..24]
                .to_string();
            rows.push(json!({
                "block_id": block_id,
                "page_version": version,
                "tree_id": assignment.primary_tree_id,
                "modality": "text",
                "text": text,
                "payload": payload_for(
                    &self.config.site_id,
                    &assignment.primary_tree_id,
                    &assignment.subtree_path,
                    &page_id_value,
                    &version,
                    &block_id,
                    "text",
                    &item.url,
                    fetched.published_at.as_deref(),
                    &assignment.cross_tree_ids,
                ),
            }));
        }
        for (asset_id, text) in image_blocks {
            let block_id = hex::encode(Sha256::digest(
                format!("{page_id_value}:{version}:{asset_id}").as_bytes(),
            ))[..24]
                .to_string();
            rows.push(json!({
                "block_id": block_id,
                "page_version": version,
                "tree_id": assignment.primary_tree_id,
                "modality": "image",
                "text": text,
                "asset_id": asset_id,
                "payload": payload_for(
                    &self.config.site_id,
                    &assignment.primary_tree_id,
                    &assignment.subtree_path,
                    &page_id_value,
                    &version,
                    &block_id,
                    "image",
                    &item.url,
                    fetched.published_at.as_deref(),
                    &assignment.cross_tree_ids,
                ),
            }));
        }
        self.state.replace_chunks(&page_id_value, &rows)?;
        counts.parsed += 1;
        self.state.upsert_page(
            &page_id_value,
            &item.url,
            &fetched.title,
            &assignment.primary_tree_id,
            &assignment.cross_tree_ids,
            &assignment.subtree_path,
            Some(&version),
            fetched.published_at.as_deref(),
            state,
            true,
            item.parent_url.as_deref(),
            item.depth,
            Some(&artifact_dir.display().to_string()),
        )?;

        let (raw_object_sha256, raw_object) = self
            .artifacts
            .put_object(fetched.raw_html.as_bytes(), "html")?;
        let texts = rows
            .iter()
            .map(|row| row["text"].clone())
            .collect::<Vec<_>>();
        let request = WorkerRequest::new(
            "text.embed_batch",
            raw_object_sha256,
            &raw_object,
            "fastembed-text",
            &self.config.index.text_embedding_model,
            "",
            json!({"texts": texts}),
        );
        match self.dispatch(ml, request).await? {
            Dispatch::Completed(result) | Dispatch::Cached(result) => {
                let vectors = result["vectors"].as_array().cloned().unwrap_or_default();
                if vectors.len() == rows.len() {
                    let points = rows
                        .iter()
                        .zip(vectors)
                        .filter_map(|(row, vector)| {
                            let text = json_vector(&vector)?;
                            let image = row["asset_id"]
                                .as_str()
                                .and_then(|id| image_vectors.get(id))
                                .cloned();
                            Some(VectorPoint {
                                block_id: format!(
                                    "{}:{}",
                                    self.config.site_id,
                                    row["block_id"].as_str()?
                                ),
                                text,
                                image,
                                payload: row["payload"].clone(),
                            })
                        })
                        .collect::<Vec<_>>();
                    match QdrantIndex::connect(&self.config) {
                        Ok(index) => match index.upsert(points).await {
                            Ok(()) => counts.indexed += rows.len(),
                            Err(error) => {
                                self.record_index_pending(&page_id_value, &version, &error)?;
                                counts.index_pending += rows.len();
                            }
                        },
                        Err(error) => {
                            self.record_index_pending(&page_id_value, &version, &error)?;
                            counts.index_pending += rows.len();
                        }
                    }
                } else {
                    counts.index_pending += rows.len();
                }
            }
            Dispatch::Pending => counts.index_pending += rows.len(),
        }

        Ok((
            assignment.primary_tree_id,
            json!({
                "page_id": page_id_value,
                "url": item.url,
                "title": fetched.title,
                "content_hash": version,
                "active": true,
                "artifact_dir": artifact_dir,
            }),
        ))
    }

    async fn prepare_assets(&self, fetched: &FetchedPage) -> Vec<PreparedAsset> {
        let mut assets = Vec::new();
        if self.config.images.enabled {
            for image in &fetched.images {
                if !allowed(&self.config, &image.url) || decorative(&self.config, image) {
                    continue;
                }
                if let Ok(asset) = self
                    .fetch_asset(&image.url, Some(image.clone()), false)
                    .await
                {
                    assets.push(asset);
                }
            }
        }
        if self.config.processing.download_documents {
            for link in &fetched.links {
                if !allowed(&self.config, link) || !is_document(&self.config, link) {
                    continue;
                }
                if let Ok(asset) = self.fetch_asset(link, None, true).await {
                    assets.push(asset);
                }
            }
        }
        assets
    }

    async fn fetch_asset(
        &self,
        url: &str,
        reference: Option<ImageRef>,
        document: bool,
    ) -> Result<PreparedAsset> {
        let (_, status, headers, bytes) = self.fetcher.raw_get(url).await?;
        if status != 200 || bytes.len() > self.config.processing.max_asset_bytes {
            anyhow::bail!("asset rejected");
        }
        let extension = extension(url).unwrap_or_else(|| "bin".into());
        let mime_type = headers
            .get("content-type")
            .and_then(|value| value.to_str().ok())
            .unwrap_or("application/octet-stream")
            .split(';')
            .next()
            .unwrap_or("application/octet-stream")
            .to_string();
        let (digest, path) = self.artifacts.put_object(&bytes, &extension)?;
        let hint = reference
            .as_ref()
            .map(|image| format!("{} {} {}", image.url, image.alt, image.context).to_lowercase())
            .unwrap_or_default();
        let wants_ocr = [
            "poster",
            "lịch",
            "timeline",
            "thông báo",
            "chart",
            "biểu đồ",
            "sơ đồ",
        ]
        .iter()
        .any(|term| hint.contains(term));
        Ok(PreparedAsset {
            reference,
            source_url: url.to_string(),
            digest,
            path,
            mime_type,
            etag: headers
                .get("etag")
                .and_then(|value| value.to_str().ok())
                .map(str::to_owned),
            last_modified: headers
                .get("last-modified")
                .and_then(|value| value.to_str().ok())
                .map(str::to_owned),
            document,
            wants_ocr,
        })
    }

    async fn dispatch(
        &self,
        worker: &mut Option<WorkerClient>,
        request: WorkerRequest,
    ) -> Result<Dispatch> {
        if let Some(cached) = self.state.cached_job_result(&request.job_id)? {
            return Ok(Dispatch::Cached(cached));
        }
        if let Some(worker) = worker.as_mut() {
            return Ok(match worker.call(request).await {
                Ok(result) => Dispatch::Completed(result),
                Err(_) => Dispatch::Pending,
            });
        }
        self.state.enqueue(&request.as_job())?;
        Ok(Dispatch::Pending)
    }

    fn record_index_pending(
        &self,
        page_id: &str,
        version: &str,
        error: &anyhow::Error,
    ) -> Result<()> {
        self.state.enqueue_outbox(
            "qdrant.upsert_page",
            &json!({
                "site_id": self.config.site_id,
                "page_id": page_id,
                "page_version": version,
                "error": error.to_string(),
            }),
        )?;
        Ok(())
    }

    pub async fn search(&self, query: &str, tree_ids: &[String], limit: u64) -> Result<Value> {
        if tree_ids.is_empty() {
            anyhow::bail!("tree routing is mandatory");
        }
        if !workers_enabled(&self.config) {
            anyhow::bail!("text query embedding requires the balanced ML worker");
        }
        let (artifact_sha256, artifact) = self.artifacts.put_object(query.as_bytes(), "txt")?;
        let mut worker = WorkerClient::new(&self.config, self.state.clone(), "ml");
        let request = WorkerRequest::new(
            "text.embed_batch",
            artifact_sha256,
            &artifact,
            "fastembed-text",
            &self.config.index.text_embedding_model,
            "",
            json!({"texts": [query]}),
        );
        let result = worker.call(request).await?;
        let vector = result["vectors"]
            .as_array()
            .and_then(|vectors| vectors.first())
            .and_then(json_vector)
            .context("ML worker returned no query vector")?;
        let points = QdrantIndex::connect(&self.config)?
            .search(&self.config.site_id, tree_ids, vector, limit)
            .await?;
        Ok(json!({"query": query, "tree_ids": tree_ids, "results": points}))
    }

    pub fn status(&self) -> Result<Value> {
        let mut status = self.state.status(&self.config.site_id)?;
        let (pending_jobs, pending_index_batches) = self.state.pending_counts()?;
        status["pending_jobs"] = pending_jobs.into();
        status["pending_index_batches"] = pending_index_batches.into();
        status["runtime"] = json!({"core": "rust", "version": env!("CARGO_PKG_VERSION")});
        Ok(status)
    }

    pub async fn export_tree(&self, tree_id: &str) -> Result<Value> {
        let pages = self.state.active_pages(Some(tree_id))?;
        if pages.is_empty() {
            anyhow::bail!("tree {tree_id:?} has no active pages");
        }
        let run = uuid::Uuid::new_v4().simple().to_string();
        let temporary = self
            .config
            .site_dir()
            .join("worker-output")
            .join(format!("export-{run}"));
        std::fs::create_dir_all(&temporary)?;
        let mut inputs = Vec::<PathBuf>::new();
        let mut pending = Vec::new();
        let (placeholder_sha256, placeholder) =
            self.artifacts.put_object(b"browser-render", "txt")?;
        let mut browser = WorkerClient::new(&self.config, self.state.clone(), "browser");
        for (order, page) in pages.iter().enumerate() {
            let separator = temporary.join(format!("{order:05}-separator.pdf"));
            write_separator_pdf(
                &separator,
                page["title"].as_str().unwrap_or("Page"),
                page["url"].as_str().unwrap_or(""),
                page["content_hash"].as_str().unwrap_or("unknown"),
            )?;
            inputs.push(separator);
            let visual = temporary.join(format!("{order:05}-visual.pdf"));
            let request = WorkerRequest::new(
                "browser.render",
                &placeholder_sha256,
                &placeholder,
                "crawl4ai-obscura",
                "v0.2.0",
                "",
                json!({
                    "url": page["url"],
                    "cdp_url": self.config.browser.cdp_url,
                    "capture_pdf": true,
                    "output_path": visual,
                    "timeout_ms": 60000,
                }),
            );
            match browser.call(request).await {
                Ok(result)
                    if result["pdf_path"]
                        .as_str()
                        .map(Path::new)
                        .is_some_and(Path::exists) =>
                {
                    inputs.push(visual)
                }
                _ => pending.push(page["url"].clone()),
            }
        }
        let output = self
            .config
            .site_dir()
            .join("exports")
            .join(format!("{tree_id}.pdf"));
        let status = tokio::process::Command::new("pdfunite")
            .args(inputs.iter())
            .arg(&output)
            .status()
            .await
            .context("pdfunite is required for Rust tree export")?;
        if !status.success() {
            anyhow::bail!("pdfunite failed");
        }
        Ok(json!({
            "path": output,
            "tree_id": tree_id,
            "pages": pages.len(),
            "render_pending": pending,
        }))
    }

    pub async fn validate(&self, pull_models: bool) -> Result<Value> {
        let mut issues = Vec::new();
        let mut warnings = Vec::new();
        let mut capabilities = json!({
            "rust_core": true,
            "http": true,
            "browser": false,
            "qdrant": false,
            "ml_worker": false,
            "libreoffice": false,
        });
        if self.config.crawl.strategy != "http_first" {
            issues.push("crawl.strategy must be http_first".to_string());
        }
        if self.config.browser.backend != "obscura_cdp" {
            issues.push("browser.backend must be obscura_cdp".into());
        }
        capabilities["browser"] = self
            .fetcher
            .text_unpaced(&format!(
                "{}/json/version",
                self.config.browser.cdp_url.trim_end_matches('/')
            ))
            .await
            .is_ok()
            .into();
        if capabilities["browser"] == false {
            warnings.push(format!(
                "Obscura CDP unavailable at {}; HTTP sync remains available",
                self.config.browser.cdp_url
            ));
        }
        if let Ok(index) = QdrantIndex::connect(&self.config) {
            capabilities["qdrant"] = index.healthy().await.into();
        }
        if capabilities["qdrant"] == false {
            issues.push(format!(
                "Qdrant gRPC unavailable at {}; indexing will remain pending",
                self.config.index.qdrant_url
            ));
        }
        capabilities["libreoffice"] = std::process::Command::new("libreoffice")
            .arg("--version")
            .output()
            .map(|output| output.status.success())
            .unwrap_or(false)
            .into();
        if self.config.processing.document_parser == "docling"
            && capabilities["libreoffice"] == false
        {
            warnings.push(
                "LibreOffice is missing; legacy DOC/XLS/PPT conversion is unavailable".into(),
            );
        }
        if self.config.identity.public_identity_search {
            issues.push("public_identity_search must remain disabled".into());
        }
        if self.config.identity.allow_upload_identification {
            issues.push("allow_upload_identification is prohibited".into());
        }
        if self.config.identity.enabled
            && (!self.config.identity.require_authorization
                || !self.config.identity.require_admin_confirmation)
        {
            issues.push("identity processing requires authorization and admin confirmation".into());
        }
        if pull_models && workers_enabled(&self.config) {
            let (artifact_sha256, path) = self.artifacts.put_object(b"model-preflight", "txt")?;
            let mut ml = WorkerClient::new(&self.config, self.state.clone(), "ml");
            let request = WorkerRequest::new(
                "text.embed_batch",
                artifact_sha256,
                &path,
                "fastembed-text",
                &self.config.index.text_embedding_model,
                "",
                json!({"texts": ["kiểm tra mô hình"]}),
            );
            match ml.call(request).await {
                Ok(_) => capabilities["ml_worker"] = true.into(),
                Err(error) => issues.push(format!("ML worker preflight failed: {error}")),
            }
        }
        Ok(json!({
            "valid": issues.is_empty(),
            "issues": issues,
            "warnings": warnings,
            "capabilities": capabilities,
            "runtime": {"core": "rust", "version": env!("CARGO_PKG_VERSION")},
        }))
    }
}

fn extension(raw: &str) -> Option<String> {
    let url = Url::parse(raw).ok()?;
    Path::new(url.path())
        .extension()?
        .to_str()
        .map(|value| value.to_ascii_lowercase())
}

fn is_document(config: &SiteConfig, raw: &str) -> bool {
    let Some(extension) = extension(raw) else {
        return false;
    };
    config
        .processing
        .document_extensions
        .iter()
        .any(|candidate| {
            candidate
                .trim_start_matches('.')
                .eq_ignore_ascii_case(&extension)
        })
}

fn decorative(config: &SiteConfig, image: &ImageRef) -> bool {
    let hint = format!("{} {}", image.url, image.alt).to_ascii_lowercase();
    let explicitly_excluded = config.images.exclude_patterns.iter().any(|pattern| {
        let token = pattern.trim_matches('*').to_ascii_lowercase();
        !token.is_empty() && hint.contains(&token)
    });
    let too_small = image
        .width
        .is_some_and(|width| width < config.images.min_width)
        || image
            .height
            .is_some_and(|height| height < config.images.min_height);
    explicitly_excluded || too_small
}

fn append_text(base: String, addition: &str) -> String {
    [base.trim(), addition.trim()]
        .into_iter()
        .filter(|value| !value.is_empty())
        .collect::<Vec<_>>()
        .join("\n")
}

fn json_vector(value: &Value) -> Option<Vec<f32>> {
    value.as_array().map(|values| {
        values
            .iter()
            .filter_map(|value| value.as_f64().map(|v| v as f32))
            .collect()
    })
}

#[allow(clippy::too_many_arguments)]
fn payload_for(
    site_id: &str,
    tree_id: &str,
    subtree_path: &str,
    page_id: &str,
    page_version: &str,
    block_id: &str,
    modality: &str,
    source_url: &str,
    published_at: Option<&str>,
    cross_tree_ids: &[String],
) -> Value {
    json!({
        "site_id": site_id,
        "tree_id": tree_id,
        "subtree_path": subtree_path,
        "page_id": page_id,
        "page_version": page_version,
        "block_id": block_id,
        "modality": modality,
        "published_at": published_at,
        "source_url": source_url,
        "active": true,
        "cross_tree_ids": cross_tree_ids,
    })
}

fn workers_enabled(config: &SiteConfig) -> bool {
    config.workers.enabled
        && std::env::var("MMRAG_WORKERS_ENABLED")
            .map(|value| value != "0")
            .unwrap_or(true)
}

fn write_separator_pdf(path: &Path, title: &str, url: &str, version: &str) -> Result<()> {
    fn escape(value: &str) -> String {
        value
            .chars()
            .filter(|character| character.is_ascii())
            .collect::<String>()
            .replace('\\', "\\\\")
            .replace('(', "\\(")
            .replace(')', "\\)")
    }
    let stream = format!(
        "BT /F1 18 Tf 52 790 Td ({}) Tj 0 -35 Td /F1 9 Tf ({}) Tj 0 -16 Td (Active page version: {}) Tj ET",
        escape(title),
        escape(url),
        escape(version)
    );
    let objects = [
        "<< /Type /Catalog /Pages 2 0 R >>".to_string(),
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>".to_string(),
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>".to_string(),
        format!("<< /Length {} >>\nstream\n{}\nendstream", stream.len(), stream),
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>".to_string(),
    ];
    let mut output = b"%PDF-1.4\n".to_vec();
    let mut offsets = Vec::new();
    for (index, object) in objects.iter().enumerate() {
        offsets.push(output.len());
        output.extend_from_slice(format!("{} 0 obj\n{}\nendobj\n", index + 1, object).as_bytes());
    }
    let xref = output.len();
    output.extend_from_slice(
        format!("xref\n0 {}\n0000000000 65535 f \n", objects.len() + 1).as_bytes(),
    );
    for offset in offsets {
        output.extend_from_slice(format!("{offset:010} 00000 n \n").as_bytes());
    }
    output.extend_from_slice(
        format!(
            "trailer << /Size {} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n",
            objects.len() + 1
        )
        .as_bytes(),
    );
    std::fs::write(path, output)?;
    Ok(())
}
