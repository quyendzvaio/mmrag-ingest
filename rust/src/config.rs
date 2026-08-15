use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

fn default_language() -> String {
    "vi".into()
}
fn default_data_dir() -> PathBuf {
    PathBuf::from("data")
}
fn default_rps() -> f64 {
    0.75
}
fn default_concurrency() -> usize {
    2
}
fn default_timeout() -> f64 {
    30.0
}
fn default_retries() -> usize {
    3
}
fn default_user_agent() -> String {
    "mmrag-ingest/0.2 (+https://example.invalid/contact)".into()
}
fn default_max_depth() -> usize {
    128
}
fn default_max_pages() -> usize {
    5000
}
fn default_tombstone() -> usize {
    3
}
fn default_chunk_size() -> usize {
    1600
}
fn default_chunk_overlap() -> usize {
    200
}
fn default_collection() -> String {
    "mmrag".into()
}
fn default_qdrant_url() -> String {
    "http://qdrant:6334".into()
}
fn default_cdp_url() -> String {
    "http://obscura:9222".into()
}
fn default_worker_dir() -> PathBuf {
    PathBuf::from("/tmp/mmrag-workers")
}
fn default_ocr_threshold() -> f64 {
    0.80
}
fn default_text_model() -> String {
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2".into()
}
fn default_image_model() -> String {
    "Qdrant/clip-ViT-B-32-vision".into()
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct TreeRule {
    pub tree_id: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub roots: Vec<String>,
    #[serde(default)]
    pub include: Vec<String>,
    #[serde(default)]
    pub cross_include: Vec<String>,
    #[serde(default)]
    pub priority: i64,
    #[serde(default)]
    pub subtrees: std::collections::HashMap<String, Vec<String>>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct DiscoveryConfig {
    pub sitemap_paths: Vec<String>,
    pub max_depth: usize,
    pub max_pages: usize,
    pub prefer_sitemap: bool,
    pub follow_pagination: bool,
}
impl Default for DiscoveryConfig {
    fn default() -> Self {
        Self {
            sitemap_paths: vec!["/sitemap.xml".into(), "/sitemap_index.xml".into()],
            max_depth: default_max_depth(),
            max_pages: default_max_pages(),
            prefer_sitemap: true,
            follow_pagination: true,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct CrawlConfig {
    pub provider: String,
    pub strategy: String,
    pub requests_per_second: f64,
    pub concurrency: usize,
    pub timeout_seconds: f64,
    pub retries: usize,
    pub user_agent: String,
    pub check_robots: bool,
    pub scan_full_page: bool,
    pub wait_for_images: bool,
    pub content_selector: Option<String>,
    pub excluded_selector: Option<String>,
    pub soft_404_patterns: Vec<String>,
}
impl Default for CrawlConfig {
    fn default() -> Self {
        Self {
            provider: "rust".into(),
            strategy: "http_first".into(),
            requests_per_second: default_rps(),
            concurrency: default_concurrency(),
            timeout_seconds: default_timeout(),
            retries: default_retries(),
            user_agent: default_user_agent(),
            check_robots: true,
            scan_full_page: true,
            wait_for_images: true,
            content_selector: None,
            excluded_selector: None,
            soft_404_patterns: vec![
                "errUpdating".into(),
                "Dữ liệu đang được cập nhật".into(),
                "404 - File or directory not found".into(),
            ],
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct ProcessingConfig {
    pub docling_enabled: bool,
    pub document_parser: String,
    pub render_visual_pages: bool,
    pub chunk_size: usize,
    pub chunk_overlap: usize,
    pub download_documents: bool,
    pub max_asset_bytes: usize,
    pub document_extensions: Vec<String>,
}
impl Default for ProcessingConfig {
    fn default() -> Self {
        Self {
            docling_enabled: true,
            document_parser: "lite".into(),
            render_visual_pages: false,
            chunk_size: default_chunk_size(),
            chunk_overlap: default_chunk_overlap(),
            download_documents: true,
            max_asset_bytes: 50_000_000,
            document_extensions: vec![
                ".pdf".into(),
                ".doc".into(),
                ".docx".into(),
                ".xls".into(),
                ".xlsx".into(),
                ".ppt".into(),
                ".pptx".into(),
            ],
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct ImagesConfig {
    pub enabled: bool,
    pub min_width: u32,
    pub min_height: u32,
    pub ocr_confidence_threshold: f64,
    pub embedding_provider: String,
    pub clip_model: String,
    pub vlm_enabled: bool,
    pub vlm_model: String,
    pub vlm_prompt_version: String,
    pub exclude_patterns: Vec<String>,
}
impl Default for ImagesConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            min_width: 160,
            min_height: 120,
            ocr_confidence_threshold: default_ocr_threshold(),
            embedding_provider: "fastembed".into(),
            clip_model: default_image_model(),
            vlm_enabled: false,
            vlm_model: "gpt-4.1".into(),
            vlm_prompt_version: "vision-v1".into(),
            exclude_patterns: vec![
                "*/dnn/*".into(),
                "*logo*".into(),
                "*favicon*".into(),
                "*icon*".into(),
            ],
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct IdentityConfig {
    pub enabled: bool,
    pub face_detector: String,
    pub require_authorization: bool,
    pub require_admin_confirmation: bool,
    pub public_identity_search: bool,
    pub allow_upload_identification: bool,
}
impl Default for IdentityConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            face_detector: "none".into(),
            require_authorization: true,
            require_admin_confirmation: true,
            public_identity_search: false,
            allow_upload_identification: false,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct SyncConfig {
    pub tombstone_after_misses: usize,
}
impl Default for SyncConfig {
    fn default() -> Self {
        Self {
            tombstone_after_misses: default_tombstone(),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct IndexConfig {
    pub provider: String,
    pub qdrant_url: String,
    pub collection: String,
    pub text_dimensions: usize,
    pub image_dimensions: usize,
    pub text_embedding_model: String,
}
impl Default for IndexConfig {
    fn default() -> Self {
        Self {
            provider: "qdrant".into(),
            qdrant_url: default_qdrant_url(),
            collection: default_collection(),
            text_dimensions: 384,
            image_dimensions: 512,
            text_embedding_model: default_text_model(),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct BrowserConfig {
    pub backend: String,
    pub cdp_url: String,
    pub socket: PathBuf,
}
impl Default for BrowserConfig {
    fn default() -> Self {
        Self {
            backend: "obscura_cdp".into(),
            cdp_url: default_cdp_url(),
            socket: default_worker_dir().join("browser.sock"),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct WorkerConfig {
    pub enabled: bool,
    pub autostart: bool,
    pub python: String,
    pub socket_dir: PathBuf,
    pub lease_seconds: i64,
    pub max_attempts: usize,
}
impl Default for WorkerConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            autostart: true,
            python: "python3".into(),
            socket_dir: default_worker_dir(),
            lease_seconds: 300,
            max_attempts: 3,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct SiteConfig {
    pub site_id: String,
    pub root_urls: Vec<String>,
    pub allowed_domains: Vec<String>,
    #[serde(default)]
    pub trees: Vec<TreeRule>,
    #[serde(default)]
    pub excluded_url_patterns: Vec<String>,
    #[serde(default)]
    pub bootstrap_since: Option<String>,
    #[serde(default = "default_language")]
    pub language: String,
    #[serde(default = "default_data_dir")]
    pub data_dir: PathBuf,
    #[serde(default)]
    pub discovery: DiscoveryConfig,
    #[serde(default)]
    pub crawl: CrawlConfig,
    #[serde(default)]
    pub processing: ProcessingConfig,
    #[serde(default)]
    pub images: ImagesConfig,
    #[serde(default)]
    pub identity: IdentityConfig,
    #[serde(default)]
    pub sync: SyncConfig,
    #[serde(default)]
    pub index: IndexConfig,
    #[serde(default)]
    pub browser: BrowserConfig,
    #[serde(default)]
    pub workers: WorkerConfig,
    #[serde(skip)]
    pub config_path: PathBuf,
}

impl SiteConfig {
    pub fn load(path: impl AsRef<Path>) -> Result<Self> {
        let path = path
            .as_ref()
            .canonicalize()
            .with_context(|| format!("config not found: {}", path.as_ref().display()))?;
        let raw = std::fs::read_to_string(&path)?;
        let mut config: Self = serde_yaml::from_str(&raw).context("invalid site YAML")?;
        if config.site_id.is_empty()
            || config.root_urls.is_empty()
            || config.allowed_domains.is_empty()
        {
            anyhow::bail!("site_id, root_urls and allowed_domains are required");
        }
        if let Ok(parser) = std::env::var("MMRAG_DOCUMENT_PARSER") {
            let parser = parser.trim().to_ascii_lowercase();
            if !parser.is_empty() {
                config.processing.document_parser = parser;
            }
        }
        if !matches!(
            config.processing.document_parser.as_str(),
            "lite" | "docling"
        ) {
            anyhow::bail!(
                "unsupported document parser '{}'; expected 'lite' or 'docling'",
                config.processing.document_parser
            );
        }
        if config.data_dir.is_relative() {
            config.data_dir = path
                .parent()
                .unwrap_or(Path::new("."))
                .join(&config.data_dir);
        }
        if config.browser.socket.is_relative() {
            config.browser.socket = config.workers.socket_dir.join(&config.browser.socket);
        }
        config.config_path = path;
        Ok(config)
    }
    pub fn site_dir(&self) -> PathBuf {
        self.data_dir.join(&self.site_id)
    }
    pub fn ml_socket(&self) -> PathBuf {
        self.workers.socket_dir.join("ml.sock")
    }
    pub fn browser_socket(&self) -> PathBuf {
        self.workers.socket_dir.join("browser.sock")
    }
}
