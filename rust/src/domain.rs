use crate::config::{SiteConfig, TreeRule};
use regex::Regex;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use url::Url;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ImageRef {
    pub url: String,
    pub alt: String,
    pub context: String,
    pub width: Option<u32>,
    pub height: Option<u32>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct FetchedPage {
    pub url: String,
    pub status_code: u16,
    pub raw_html: String,
    pub markdown: String,
    pub title: String,
    pub published_at: Option<String>,
    pub links: Vec<String>,
    pub images: Vec<ImageRef>,
    pub headers: std::collections::HashMap<String, String>,
    pub error: Option<String>,
    pub soft_404: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct DiscoveredPage {
    pub url: String,
    pub parent_url: Option<String>,
    pub depth: usize,
    pub source: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TreeAssignment {
    pub primary_tree_id: String,
    pub cross_tree_ids: Vec<String>,
    pub subtree_path: String,
    pub reason: String,
}

pub fn canonicalize_url(raw: &str) -> anyhow::Result<String> {
    let mut url = Url::parse(raw)?;
    if !matches!(url.scheme(), "http" | "https") {
        anyhow::bail!("unsupported URL scheme")
    }
    url.set_fragment(None);
    if (url.scheme() == "https" && url.port() == Some(443))
        || (url.scheme() == "http" && url.port() == Some(80))
    {
        let _ = url.set_port(None);
    }
    let mut kept: Vec<(String, String)> = url
        .query_pairs()
        .filter(|(k, _)| {
            let key = k.to_ascii_lowercase();
            !key.starts_with("utm_")
                && !matches!(key.as_str(), "fbclid" | "gclid" | "mc_cid" | "mc_eid")
        })
        .map(|(k, v)| (k.into_owned(), v.into_owned()))
        .collect();
    kept.sort();
    url.set_query(None);
    if !kept.is_empty() {
        url.query_pairs_mut().extend_pairs(kept);
    }
    let path = url.path().trim_end_matches('/').to_string();
    url.set_path(if path.is_empty() { "/" } else { &path });
    Ok(url.to_string())
}

fn glob_match(pattern: &str, value: &str) -> bool {
    let escaped = regex::escape(pattern)
        .replace(r"\*", ".*")
        .replace(r"\?", ".");
    Regex::new(&format!("(?i)^{}$", escaped))
        .map(|r| r.is_match(value))
        .unwrap_or(false)
}

fn rule_match(rule: &TreeRule, url: &Url) -> bool {
    rule.roots.iter().any(|root| {
        url.path() == root
            || url
                .path()
                .starts_with(&format!("{}/", root.trim_end_matches('/')))
    }) || rule
        .include
        .iter()
        .any(|pattern| glob_match(pattern, url.as_str()))
}

pub fn assign_tree(config: &SiteConfig, raw_url: &str) -> TreeAssignment {
    let Ok(url) = Url::parse(raw_url) else {
        return TreeAssignment {
            primary_tree_id: "unclassified".into(),
            cross_tree_ids: vec![],
            subtree_path: String::new(),
            reason: "invalid_url".into(),
        };
    };
    let mut rules: Vec<&TreeRule> = config.trees.iter().collect();
    rules.sort_by_key(|rule| std::cmp::Reverse(rule.priority));
    let primary = rules.iter().find(|rule| rule_match(rule, &url)).copied();
    let primary_id = primary
        .map(|r| r.tree_id.clone())
        .unwrap_or_else(|| "unclassified".into());
    let mut cross: Vec<String> = rules
        .iter()
        .filter(|r| {
            r.tree_id != primary_id
                && (rule_match(r, &url)
                    || r.cross_include.iter().any(|p| glob_match(p, url.as_str())))
        })
        .map(|r| r.tree_id.clone())
        .collect();
    cross.sort();
    cross.dedup();
    let subtree = primary
        .and_then(|rule| {
            rule.subtrees
                .iter()
                .find(|(_, patterns)| patterns.iter().any(|p| glob_match(p, url.as_str())))
                .map(|(id, _)| id.clone())
        })
        .unwrap_or_default();
    TreeAssignment {
        primary_tree_id: primary_id,
        cross_tree_ids: cross,
        subtree_path: subtree,
        reason: if primary.is_some() {
            "explicit_rule".into()
        } else {
            "fallback".into()
        },
    }
}

pub fn allowed(config: &SiteConfig, raw: &str) -> bool {
    let Ok(url) = Url::parse(raw) else {
        return false;
    };
    let Some(host) = url.host_str() else {
        return false;
    };
    config
        .allowed_domains
        .iter()
        .any(|domain| host == domain || host.ends_with(&format!(".{domain}")))
        && !config
            .excluded_url_patterns
            .iter()
            .any(|pattern| glob_match(pattern, raw))
}

pub fn page_id(url: &str) -> String {
    hex::encode(Sha256::digest(url.as_bytes()))[..24].into()
}
pub fn content_hash(title: &str, markdown: &str) -> String {
    let spaces = Regex::new(r"[ \t]+").unwrap();
    let input = format!("{title}\n{markdown}");
    let normalized = spaces.replace_all(&input, " ");
    hex::encode(Sha256::digest(normalized.trim().as_bytes()))
}

pub fn unique(values: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut seen = HashSet::new();
    values
        .into_iter()
        .filter(|v| seen.insert(v.clone()))
        .collect()
}
