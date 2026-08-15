use crate::{
    config::SiteConfig,
    domain::{allowed, canonicalize_url, DiscoveredPage, FetchedPage},
    http::HttpFetcher,
    state::StateStore,
};
use futures::{stream, StreamExt};
use regex::Regex;
use serde::Serialize;
use std::collections::{HashMap, HashSet, VecDeque};
use url::Url;

#[derive(Debug, Serialize)]
pub struct DiscoveryResult {
    pub pages: Vec<DiscoveredPage>,
    #[serde(skip_serializing)]
    pub fetched: HashMap<String, FetchedPage>,
    pub external_links: HashSet<String>,
    pub rejected: HashSet<String>,
}

pub struct DiscoveryEngine {
    config: SiteConfig,
    state: StateStore,
    fetcher: HttpFetcher,
}
impl DiscoveryEngine {
    pub fn new(config: &SiteConfig, state: StateStore, fetcher: HttpFetcher) -> Self {
        Self {
            config: config.clone(),
            state,
            fetcher,
        }
    }
    async fn sitemap_urls(&self) -> Vec<String> {
        if !self.config.discovery.prefer_sitemap {
            return vec![];
        }
        let re = Regex::new(r"(?is)<loc[^>]*>\s*([^<]+)\s*</loc>").unwrap();
        let mut output = Vec::new();
        let mut candidates = Vec::new();
        for root in &self.config.root_urls {
            if let Ok(url) = Url::parse(root) {
                let origin = url.origin().ascii_serialization();
                for path in &self.config.discovery.sitemap_paths {
                    candidates.push(format!("{}{}", origin, path));
                }
            }
        }
        for candidate in candidates {
            if let Ok(text) = self.fetcher.text_unpaced(&candidate).await {
                for capture in re.captures_iter(&text) {
                    let value = capture[1].trim().replace("&amp;", "&");
                    if value.contains("sitemap") && value.ends_with(".xml") {
                        if let Ok(nested) = self.fetcher.text_unpaced(&value).await {
                            output.extend(
                                re.captures_iter(&nested)
                                    .map(|c| c[1].trim().replace("&amp;", "&")),
                            );
                        }
                    } else {
                        output.push(value)
                    }
                }
            }
        }
        output
    }
    pub async fn run(&self) -> anyhow::Result<DiscoveryResult> {
        let mut queue = VecDeque::new();
        for url in self.sitemap_urls().await {
            if let Ok(url) = canonicalize_url(&url) {
                if accepted(&self.config, &url) {
                    queue.push_back(DiscoveredPage {
                        url,
                        parent_url: None,
                        depth: 0,
                        source: "sitemap".into(),
                    })
                }
            }
        }
        for root in &self.config.root_urls {
            queue.push_back(DiscoveredPage {
                url: canonicalize_url(root)?,
                parent_url: None,
                depth: 0,
                source: "root".into(),
            })
        }
        let mut visited = HashSet::new();
        let mut result = DiscoveryResult {
            pages: vec![],
            fetched: HashMap::new(),
            external_links: HashSet::new(),
            rejected: HashSet::new(),
        };
        while !queue.is_empty() && visited.len() < self.config.discovery.max_pages {
            let mut batch = Vec::new();
            while batch.len() < self.config.crawl.concurrency
                && visited.len() < self.config.discovery.max_pages
            {
                let Some(item) = queue.pop_front() else { break };
                if item.depth > self.config.discovery.max_depth || !visited.insert(item.url.clone())
                {
                    continue;
                }
                self.state.upsert_frontier(
                    &item.url,
                    item.parent_url.as_deref(),
                    item.depth,
                    &item.source,
                    "pending",
                )?;
                batch.push(item)
            }
            if batch.is_empty() {
                continue;
            }
            let fetcher = self.fetcher.clone();
            let fetched: Vec<_> = stream::iter(batch.into_iter().map(|item| {
                let fetcher = fetcher.clone();
                async move {
                    let page = fetcher.fetch(&item.url).await;
                    (item, page)
                }
            }))
            .buffer_unordered(self.config.crawl.concurrency)
            .collect()
            .await;
            let mut edges = Vec::new();
            for (item, page) in fetched {
                result.fetched.insert(item.url.clone(), page.clone());
                if page.error.is_some() || page.soft_404 || page.status_code >= 400 {
                    result.rejected.insert(item.url.clone());
                    self.state.upsert_frontier(
                        &item.url,
                        item.parent_url.as_deref(),
                        item.depth,
                        &item.source,
                        "rejected",
                    )?;
                    continue;
                }
                self.state.upsert_frontier(
                    &item.url,
                    item.parent_url.as_deref(),
                    item.depth,
                    &item.source,
                    "fetched",
                )?;
                result.pages.push(item.clone());
                for link in &page.links {
                    let Ok(link) = canonicalize_url(link) else {
                        continue;
                    };
                    if !allowed(&self.config, &link) {
                        result.external_links.insert(link);
                        continue;
                    }
                    if !accepted(&self.config, &link) {
                        result.rejected.insert(link);
                        continue;
                    }
                    edges.push((item.url.clone(), link.clone()));
                    if !visited.contains(&link) {
                        queue.push_back(DiscoveredPage {
                            url: link,
                            parent_url: Some(item.url.clone()),
                            depth: item.depth + 1,
                            source: "link".into(),
                        })
                    }
                }
            }
            self.state.record_edges(&edges)?;
        }
        Ok(result)
    }
}

fn accepted(config: &SiteConfig, url: &str) -> bool {
    if !allowed(config, url) {
        return false;
    }
    let path = Url::parse(url)
        .map(|u| u.path().to_ascii_lowercase())
        .unwrap_or_default();
    let assets = [
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".mp4", ".mp3", ".pdf", ".doc",
        ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".7z",
    ];
    !assets.iter().any(|ext| path.ends_with(ext))
}
