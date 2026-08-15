use crate::{config::SiteConfig, domain::FetchedPage, parser::parse_html};
use anyhow::{Context, Result};
use reqwest::{header::HeaderMap, Client};
use robotstxt::DefaultMatcher;
use std::{collections::HashMap, sync::Arc, time::Duration};
use tokio::{
    sync::Mutex,
    time::{sleep, Instant},
};
use url::Url;

#[derive(Clone)]
pub struct HttpFetcher {
    config: SiteConfig,
    client: Client,
    pace: Arc<Mutex<HashMap<String, Instant>>>,
    robots: Arc<Mutex<HashMap<String, Option<String>>>>,
}

impl HttpFetcher {
    pub fn new(config: &SiteConfig) -> Result<Self> {
        let client = Client::builder()
            .user_agent(&config.crawl.user_agent)
            .timeout(Duration::from_secs_f64(config.crawl.timeout_seconds))
            .redirect(reqwest::redirect::Policy::limited(10))
            .pool_max_idle_per_host(config.crawl.concurrency.max(2))
            .build()?;
        Ok(Self {
            config: config.clone(),
            client,
            pace: Default::default(),
            robots: Default::default(),
        })
    }
    async fn wait_rate(&self, url: &str) {
        if self.config.crawl.requests_per_second <= 0.0 {
            return;
        }
        let host = Url::parse(url)
            .ok()
            .and_then(|u| u.host_str().map(str::to_owned))
            .unwrap_or_default();
        let interval = Duration::from_secs_f64(1.0 / self.config.crawl.requests_per_second);
        let delay = {
            let mut map = self.pace.lock().await;
            let now = Instant::now();
            let next = map.get(&host).copied().unwrap_or(now);
            let scheduled = next.max(now);
            map.insert(host, scheduled + interval);
            scheduled.saturating_duration_since(now)
        };
        if !delay.is_zero() {
            sleep(delay).await
        }
    }
    async fn robots_allowed(&self, raw: &str) -> bool {
        if !self.config.crawl.check_robots {
            return true;
        }
        let Ok(url) = Url::parse(raw) else {
            return false;
        };
        let origin = url.origin().ascii_serialization();
        let cached = { self.robots.lock().await.get(&origin).cloned() };
        let body = if let Some(value) = cached {
            value
        } else {
            let robots_url = format!("{origin}/robots.txt");
            let value = match self.client.get(&robots_url).send().await {
                Ok(r) if r.status().is_success() => r.text().await.ok(),
                _ => None,
            };
            self.robots
                .lock()
                .await
                .insert(origin.clone(), value.clone());
            value
        };
        match body {
            None => true,
            Some(text) => {
                let mut matcher = DefaultMatcher::default();
                matcher.one_agent_allowed_by_robots(&text, &self.config.crawl.user_agent, raw)
            }
        }
    }
    pub async fn raw_get(&self, url: &str) -> Result<(String, u16, HeaderMap, Vec<u8>)> {
        self.wait_rate(url).await;
        let response = self.client.get(url).send().await?;
        let status = response.status().as_u16();
        let final_url = response.url().to_string();
        let headers = response.headers().clone();
        let bytes = response.bytes().await?.to_vec();
        Ok((final_url, status, headers, bytes))
    }
    pub async fn fetch(&self, url: &str) -> FetchedPage {
        if !self.robots_allowed(url).await {
            return failure(url, 403, "blocked_by_robots");
        }
        let mut last = None;
        for attempt in 0..=self.config.crawl.retries {
            match self.raw_get(url).await {
                Ok((final_url, status, headers, bytes)) => {
                    let content_type = headers
                        .get(reqwest::header::CONTENT_TYPE)
                        .and_then(|v| v.to_str().ok())
                        .unwrap_or("");
                    if !content_type.contains("html") && !bytes.starts_with(b"<") {
                        return FetchedPage {
                            url: final_url,
                            status_code: status,
                            raw_html: String::new(),
                            markdown: String::new(),
                            title: String::new(),
                            published_at: None,
                            links: vec![],
                            images: vec![],
                            headers: headers_to_map(&headers),
                            error: None,
                            soft_404: false,
                        };
                    }
                    let raw = String::from_utf8_lossy(&bytes).into_owned();
                    return parse_html(
                        &self.config,
                        &final_url,
                        status,
                        headers_to_map(&headers),
                        raw,
                    );
                }
                Err(error) => {
                    last = Some(error.to_string());
                    if attempt < self.config.crawl.retries {
                        sleep(Duration::from_secs((1u64 << attempt.min(3)).min(8))).await
                    }
                }
            }
        }
        failure(url, 0, last.as_deref().unwrap_or("request_failed"))
    }
    pub async fn text_unpaced(&self, url: &str) -> Result<String> {
        let response = self.client.get(url).send().await?.error_for_status()?;
        response.text().await.context("invalid text response")
    }
}

fn headers_to_map(headers: &HeaderMap) -> HashMap<String, String> {
    headers
        .iter()
        .filter_map(|(k, v)| v.to_str().ok().map(|s| (k.as_str().into(), s.into())))
        .collect()
}
fn failure(url: &str, status: u16, error: &str) -> FetchedPage {
    FetchedPage {
        url: url.into(),
        status_code: status,
        raw_html: String::new(),
        markdown: String::new(),
        title: String::new(),
        published_at: None,
        links: vec![],
        images: vec![],
        headers: HashMap::new(),
        error: Some(error.into()),
        soft_404: false,
    }
}
