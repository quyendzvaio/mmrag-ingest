use crate::config::SiteConfig;
use crate::domain::{canonicalize_url, unique, FetchedPage, ImageRef};
use regex::Regex;
use scraper::{Html, Selector};
use std::collections::HashMap;
use url::Url;

fn selector(value: &str) -> Option<Selector> {
    Selector::parse(value).ok()
}
fn clean_text(value: &str) -> String {
    let spaces = Regex::new(r"[ \t\r\n]+").unwrap();
    spaces.replace_all(value, " ").trim().to_string()
}

pub fn parse_html(
    config: &SiteConfig,
    final_url: &str,
    status: u16,
    headers: HashMap<String, String>,
    raw: String,
) -> FetchedPage {
    let document = Html::parse_document(&raw);
    let title_selector = selector("meta[property='og:title'], h1, title").unwrap();
    let title = document
        .select(&title_selector)
        .next()
        .map(|node| {
            node.value()
                .attr("content")
                .map(str::to_owned)
                .unwrap_or_else(|| clean_text(&node.text().collect::<String>()))
        })
        .unwrap_or_default();
    let configured_selector = config.crawl.content_selector.as_deref().and_then(selector);
    let fallback_selector = selector("main, article, body").unwrap();
    let block_selector = selector("h1, h2, h3, h4, p, li, tr, figcaption").unwrap();
    let mut lines = Vec::new();
    let root = configured_selector
        .as_ref()
        .and_then(|configured| document.select(configured).next())
        .or_else(|| document.select(&fallback_selector).next());
    if let Some(root) = root {
        for element in root.select(&block_selector) {
            let mut text = clean_text(&element.text().collect::<String>());
            if text.is_empty() {
                continue;
            }
            text = match element.value().name() {
                "h1" => format!("# {text}"),
                "h2" => format!("## {text}"),
                "h3" => format!("### {text}"),
                "h4" => format!("#### {text}"),
                _ => text,
            };
            lines.push(text);
        }
    }
    let markdown = lines.join("\n\n");
    let base = Url::parse(final_url).ok();
    let link_selector = selector("a[href]").unwrap();
    let links = unique(
        document
            .select(&link_selector)
            .filter_map(|node| {
                let href = node.value().attr("href")?;
                let joined = base.as_ref()?.join(href).ok()?;
                canonicalize_url(joined.as_str()).ok()
            })
            .collect::<Vec<_>>(),
    );
    let image_selector = selector("img[src], img[data-src]").unwrap();
    let images = document
        .select(&image_selector)
        .filter_map(|node| {
            let src = node
                .value()
                .attr("data-src")
                .or_else(|| node.value().attr("src"))?;
            let url = base.as_ref()?.join(src).ok()?.to_string();
            let parent_context = node
                .parent()
                .and_then(scraper::ElementRef::wrap)
                .map(|p| clean_text(&p.text().collect::<String>()))
                .unwrap_or_default();
            Some(ImageRef {
                url,
                alt: node.value().attr("alt").unwrap_or("").to_string(),
                context: parent_context.chars().take(500).collect(),
                width: node.value().attr("width").and_then(|v| v.parse().ok()),
                height: node.value().attr("height").and_then(|v| v.parse().ok()),
            })
        })
        .collect();
    let date_regex = Regex::new(r"(?x)(?:(?P<d>\d{1,2})[/-](?P<m>\d{1,2})[/-](?P<y>20\d{2})|(?P<y2>20\d{2})-(?P<m2>\d{1,2})-(?P<d2>\d{1,2}))").unwrap();
    let published_at = date_regex
        .captures(&markdown.chars().take(8000).collect::<String>())
        .and_then(|c| {
            let y = c.name("y").or_else(|| c.name("y2"))?.as_str();
            let m = c.name("m").or_else(|| c.name("m2"))?.as_str();
            let d = c.name("d").or_else(|| c.name("d2"))?.as_str();
            Some(format!("{y}-{m:0>2}-{d:0>2}T00:00:00+00:00"))
        });
    let sample = format!(
        "{}\n{}",
        title,
        markdown.chars().take(2000).collect::<String>()
    )
    .to_lowercase();
    let soft_404 = status == 404
        || status == 410
        || (status == 200 && markdown.trim().len() < 20)
        || config
            .crawl
            .soft_404_patterns
            .iter()
            .any(|p| sample.contains(&p.to_lowercase()));
    FetchedPage {
        url: final_url.into(),
        status_code: status,
        raw_html: raw,
        markdown,
        title,
        published_at,
        links,
        images,
        headers,
        error: None,
        soft_404,
    }
}

pub fn chunk_markdown(markdown: &str, chunk_size: usize, overlap: usize) -> Vec<String> {
    let paragraphs: Vec<&str> = markdown
        .split("\n\n")
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    let mut chunks = Vec::new();
    let mut current = String::new();
    for paragraph in paragraphs {
        let candidate = if current.is_empty() {
            paragraph.into()
        } else {
            format!("{current}\n\n{paragraph}")
        };
        if !current.is_empty() && candidate.chars().count() > chunk_size {
            chunks.push(current.clone());
            let tail: String = current
                .chars()
                .rev()
                .take(overlap)
                .collect::<String>()
                .chars()
                .rev()
                .collect();
            current = if overlap > 0 {
                format!("{tail}\n\n{paragraph}")
            } else {
                paragraph.into()
            };
        } else {
            current = candidate;
        }
    }
    if !current.is_empty() {
        chunks.push(current);
    }
    chunks
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config_with_content_selector(value: &str) -> SiteConfig {
        let mut config: SiteConfig = serde_yaml::from_str(
            "site_id: fixture\nroot_urls: [https://fixture.test/vn]\nallowed_domains: [fixture.test]\n",
        )
        .unwrap();
        config.crawl.content_selector = Some(value.into());
        config
    }

    #[test]
    fn chunks_keep_overlap() {
        let c = chunk_markdown("aaaa\n\nbbbb", 5, 2);
        assert_eq!(c, vec!["aaaa", "aa\n\nbbbb"]);
    }

    #[test]
    fn missing_article_selector_falls_back_for_menu_pages() {
        let page = parse_html(
            &config_with_content_selector(".article-detail"),
            "https://fixture.test/vn",
            200,
            HashMap::new(),
            "<html><head><title>Trang chủ</title></head><body><main><h1>SICT</h1><p>Nội dung trang chủ đủ dài để không phải soft 404.</p></main><a href='/vn/tuyen-sinh'>Tuyển sinh</a></body></html>".into(),
        );

        assert!(!page.soft_404);
        assert!(page.markdown.contains("Nội dung trang chủ"));
        assert_eq!(page.links, vec!["https://fixture.test/vn/tuyen-sinh"]);
    }
}
