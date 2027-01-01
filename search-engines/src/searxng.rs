use crate::search_config::{Category, SearchConfig, SearchOptions};
use crate::{
    BlockKind, EngineError, EngineInfo, ImageEngine, ImagePage, RawImage, RawResult, ResultPage,
    SearchEngine,
};
use async_trait::async_trait;
use reqwest::{Client, Url, header, redirect::Policy};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{sync::OnceLock, time::Duration};

const MAX_BODY: usize = 8 * 1024 * 1024;
static CONFIG: OnceLock<Result<Option<Config>, String>> = OnceLock::new();

pub struct Config {
    client: Client,
    endpoint: Url,
    pub settings: SearchConfig,
    namespace: String,
}

fn load_config() -> Result<Option<Config>, String> {
    let endpoint = match std::env::var("SEARXNG_URL") {
        Ok(value) => value,
        Err(std::env::VarError::NotPresent) => return Ok(None),
        Err(_) => return Err("Invalid SEARXNG_URL".into()),
    };
    let mut endpoint = Url::parse(&endpoint).map_err(|_| "Invalid SEARXNG_URL")?;
    if endpoint.scheme() != "http"
        || !matches!(endpoint.host_str(), Some("127.0.0.1" | "[::1]"))
        || !endpoint.username().is_empty()
        || endpoint.password().is_some()
        || endpoint.query().is_some()
        || endpoint.fragment().is_some()
        || endpoint.path() != "/"
    {
        return Err("SEARXNG_URL must be an HTTP loopback origin without credentials".into());
    }
    endpoint.set_path("/search");
    if std::env::var_os("SEARXNG_PROFILES").is_some() {
        return Err("SEARXNG_PROFILES was replaced by PRIVATE_SEARCH_CONFIG (TOML)".into());
    }
    let settings = match std::env::var("PRIVATE_SEARCH_CONFIG") {
        Ok(path) => {
            std::fs::read_to_string(path).map_err(|_| "Cannot read PRIVATE_SEARCH_CONFIG")?
        }
        Err(std::env::VarError::NotPresent) => include_str!("../../private-search.toml").to_owned(),
        Err(_) => return Err("Invalid PRIVATE_SEARCH_CONFIG".into()),
    };
    let settings = SearchConfig::parse(&settings)?;
    let token = std::env::var("SEARXNG_TOKEN").map_err(|_| "SEARXNG_TOKEN is required")?;
    if token.len() < 32 {
        return Err("SEARXNG_TOKEN must contain at least 32 characters".into());
    }
    let mut authorization = header::HeaderValue::from_str(&format!("Bearer {token}"))
        .map_err(|_| "Invalid SEARXNG_TOKEN")?;
    authorization.set_sensitive(true);
    let mut headers = header::HeaderMap::new();
    headers.insert(header::AUTHORIZATION, authorization);
    let client = Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .timeout(Duration::from_secs(7))
        .default_headers(headers)
        .build()
        .map_err(|_| "Cannot build SearXNG client")?;
    let identity = serde_json::to_string(&settings).map_err(|_| "Invalid search config")?;
    let epoch = std::env::var("SEARXNG_CACHE_EPOCH").unwrap_or_default();
    let identity = format!("{:x}", Sha256::digest(identity));
    let namespace = format!("searxng-v2:{endpoint}:{epoch}:{identity}");
    Ok(Some(Config {
        client,
        endpoint,
        settings,
        namespace,
    }))
}

pub fn initialize() -> Result<(), String> {
    CONFIG
        .get_or_init(load_config)
        .as_ref()
        .map(|_| ())
        .map_err(Clone::clone)
}

pub fn config() -> Option<&'static Config> {
    CONFIG
        .get_or_init(load_config)
        .as_ref()
        .expect("Invalid SearXNG configuration")
        .as_ref()
}

impl Config {
    pub fn engines(&self, category: &'static Category, options: SearchOptions) -> Vec<Searxng> {
        category
            .engines
            .iter()
            .map(|name| Searxng { name, options })
            .collect()
    }

    pub fn cache_namespace(&self, category: &Category, options: SearchOptions) -> String {
        format!(
            "{}:{}:{}:{}:{}",
            self.namespace, category.id, options.language, options.safesearch, options.time_range
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Searxng {
    pub name: &'static str,
    pub options: SearchOptions,
}

#[derive(Deserialize)]
struct Page {
    results: Vec<RawResult>,
    exhausted: bool,
}

impl Searxng {
    async fn fetch(&self, query: &str, start: usize, kind: &str) -> Result<Page, EngineError> {
        let config =
            config().ok_or_else(|| EngineError::ParseError("SearXNG backend disabled".into()))?;
        self.fetch_with(config, query, start, kind).await
    }

    async fn fetch_with(
        &self,
        config: &Config,
        query: &str,
        start: usize,
        kind: &str,
    ) -> Result<Page, EngineError> {
        if query.trim().is_empty() || query.len() > 8192 || start > 10000 {
            return Err(EngineError::QueryRejected(
                "Invalid SearXNG query or page".into(),
            ));
        }
        let payload = serde_json::to_vec(&serde_json::json!({
            "query": query, "engine": self.name, "page": start + 1, "kind": kind,
            "language": self.options.language, "safesearch": self.options.safesearch,
            "time_range": self.options.time_range,
        }))
        .map_err(|_| EngineError::ParseError("Cannot encode SearXNG request".into()))?;
        let response = config
            .client
            .post(config.endpoint.clone())
            .header(header::CONTENT_TYPE, "application/json")
            .body(payload)
            .send()
            .await
            .map_err(EngineError::ReqwestError)?;
        if response.status() == reqwest::StatusCode::CONFLICT {
            return Err(EngineError::PaginationExpired(
                "SearXNG pagination expired".into(),
            ));
        }
        if response.status().is_client_error() || response.status().is_server_error() {
            let retry_after = response
                .headers()
                .get(header::RETRY_AFTER)
                .and_then(|value| value.to_str().ok())
                .and_then(|value| value.parse::<u32>().ok())
                .map(|seconds| Duration::from_secs(seconds.into()));
            // Only fixed bridge codes are public; error bodies may contain query text.
            let code = response
                .headers()
                .get("X-Search-Error")
                .and_then(|value| value.to_str().ok());
            if matches!(code, Some("busy" | "suspended")) {
                return Err(EngineError::Deferred {
                    message: if code == Some("busy") {
                        "SearXNG worker busy"
                    } else {
                        "SearXNG engine suspended"
                    }
                    .into(),
                    retry_after: retry_after.unwrap_or(Duration::from_secs(5)),
                });
            }
            let kind = match code {
                Some("captcha") => Some(BlockKind::Captcha),
                Some("rate_limited") => Some(BlockKind::RateLimited),
                Some("access_denied") => Some(BlockKind::AccessDenied),
                Some("upstream_error") => Some(BlockKind::ServerError),
                Some("timeout") if retry_after.is_some() => Some(BlockKind::ServerError),
                Some("timeout") => return Err(EngineError::Timeout),
                _ => None,
            };
            if let Some(kind) = kind {
                return Err(EngineError::Blocked {
                    kind,
                    retry_after,
                    detail: if code == Some("timeout") {
                        "SearXNG upstream timed out"
                    } else {
                        "SearXNG upstream request refused or failed"
                    }
                    .into(),
                });
            }
        }
        let mut response = response
            .error_for_status()
            .map_err(EngineError::ReqwestError)?;
        if response.status() != reqwest::StatusCode::OK
            || response
                .content_length()
                .is_some_and(|size| size > MAX_BODY as u64)
        {
            return Err(EngineError::ParseError("Invalid SearXNG response".into()));
        }
        let mut body = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(EngineError::ReqwestError)? {
            if body.len().saturating_add(chunk.len()) > MAX_BODY {
                return Err(EngineError::ParseError(
                    "SearXNG response exceeds 8 MiB".into(),
                ));
            }
            body.extend_from_slice(&chunk);
        }
        decode_page(&body)
    }
}

fn decode_page(body: &[u8]) -> Result<Page, EngineError> {
    let page: Page = serde_json::from_slice(body)
        .map_err(|_| EngineError::ParseError("Malformed SearXNG response".into()))?;
    if page.results.len() > 5000 || (page.results.is_empty() && !page.exhausted) {
        return Err(EngineError::ParseError("Invalid SearXNG pagination".into()));
    }
    for row in &page.results {
        let url = Url::parse(&row.url)
            .map_err(|_| EngineError::ParseError("Invalid result URL".into()))?;
        if !matches!(url.scheme(), "http" | "https")
            || url.host_str().is_none()
            || !url.username().is_empty()
            || url.password().is_some()
            || row.url.chars().any(char::is_control)
        {
            return Err(EngineError::ParseError("Unsafe result URL".into()));
        }
    }
    Ok(page)
}

impl EngineInfo for Searxng {
    fn name(&self) -> &'static str {
        self.name
    }
}

#[async_trait]
impl SearchEngine for Searxng {
    fn page_size(&self) -> Option<usize> {
        Some(1)
    }

    async fn search_results(
        &self,
        query: &str,
        start: usize,
        count: usize,
    ) -> Result<Vec<RawResult>, EngineError> {
        Ok(self.search_result_page(query, start, count).await?.rows)
    }

    async fn search_result_page(
        &self,
        query: &str,
        start: usize,
        _count: usize,
    ) -> Result<ResultPage, EngineError> {
        let page = self.fetch(query, start, "text").await?;
        Ok(ResultPage {
            rows: page.results,
            next_start: start + 1,
            exhausted: Some(page.exhausted),
        })
    }
}

#[async_trait]
impl ImageEngine for Searxng {
    fn next_image_start(&self, start: usize, _result_count: usize) -> usize {
        start.saturating_add(1)
    }

    async fn search_images(
        &self,
        query: &str,
        start: usize,
        count: usize,
    ) -> Result<Vec<RawImage>, EngineError> {
        Ok(self.search_image_page(query, start, count).await?.rows)
    }

    async fn search_image_page(
        &self,
        query: &str,
        start: usize,
        _count: usize,
    ) -> Result<ImagePage, EngineError> {
        let page = self.fetch(query, start, "images").await?;
        Ok(ImagePage {
            rows: page
                .results
                .into_iter()
                .map(|row| RawImage {
                    url: row.url,
                    title: row.title,
                })
                .collect(),
            next_start: start + 1,
            exhausted: Some(page.exhausted),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cache_namespace_separates_every_filter_and_category() {
        let config = Config {
            client: Client::new(),
            endpoint: Url::parse("http://127.0.0.1:8888/search").unwrap(),
            settings: SearchConfig::parse(include_str!("../../private-search.toml")).unwrap(),
            namespace: "fixture-config".into(),
        };
        let mut namespaces = std::collections::HashSet::new();
        for category in &config.settings.category {
            for language in ["all", "en", "de"] {
                for safesearch in 0..=2 {
                    for time_range in crate::search_config::TIME_RANGES {
                        assert!(namespaces.insert(config.cache_namespace(
                            category,
                            SearchOptions {
                                language,
                                safesearch,
                                time_range
                            }
                        )));
                    }
                }
            }
        }
        assert_eq!(namespaces.len(), 7 * 3 * 3 * 5);
    }

    #[test]
    fn validates_protocol_and_pagination() {
        assert!(decode_page(br#"{"results":[],"exhausted":true}"#).is_ok());
        assert!(decode_page(br#"{"results":[],"exhausted":false}"#).is_err());
        assert!(decode_page(br#"{"error":"engine failed"}"#).is_err());
        for url in [
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://example.org:invalid/",
            "https://example.org:65536/",
            "https://example.org/\nsecret",
            "//example.org/",
            "https://user:pass@example.org/",
        ] {
            let body = serde_json::to_vec(&serde_json::json!({"results":[{"url":url,"title":"","description":""}],"exhausted":false})).unwrap();
            assert!(decode_page(&body).is_err());
        }
        assert_eq!(
            Searxng {
                name: "brave",
                options: SearchOptions::default()
            }
            .next_start(2, 40),
            3
        );
    }

    #[tokio::test]
    async fn posts_one_engine_page_and_redacts_errors() {
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            net::TcpListener,
        };
        for (status, body) in [
            (
                "200 OK",
                r#"{"results":[{"url":"https://example.org/","title":"hit","description":"text"}],"exhausted":false}"#,
            ),
            ("502 Bad Gateway", "private-query"),
            (
                "502 Bad Gateway\r\nX-Search-Error: rate_limited\r\nRetry-After: 180",
                "private-query",
            ),
            (
                "502 Bad Gateway\r\nX-Search-Error: captcha",
                "private-query",
            ),
            (
                "502 Bad Gateway\r\nX-Search-Error: access_denied",
                "private-query",
            ),
            (
                "503 Service Unavailable\r\nX-Search-Error: suspended\r\nRetry-After: 3600",
                "private-query",
            ),
            (
                "503 Service Unavailable\r\nX-Search-Error: busy\r\nRetry-After: 5",
                "private-query",
            ),
            (
                "503 Service Unavailable\r\nX-Search-Error: busy\r\nRetry-After: invalid",
                "private-query",
            ),
            (
                "504 Gateway Timeout\r\nX-Search-Error: timeout",
                "private-query",
            ),
            (
                "504 Gateway Timeout\r\nX-Search-Error: timeout\r\nRetry-After: 3600",
                "private-query",
            ),
            (
                "502 Bad Gateway\r\nX-Search-Error: private-query",
                "private-query",
            ),
            ("409 Conflict", "private-query"),
            ("301 Moved Permanently", "private-query"),
            ("204 No Content", ""),
            ("200 OK", "invalid"),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let endpoint =
                Url::parse(&format!("http://{}/search", listener.local_addr().unwrap())).unwrap();
            let server = tokio::spawn(async move {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut bytes = Vec::new();
                let mut buffer = [0; 4096];
                loop {
                    let size = socket.read(&mut buffer).await.unwrap();
                    assert!(size > 0);
                    bytes.extend_from_slice(&buffer[..size]);
                    if let Some(split) = bytes.windows(4).position(|part| part == b"\r\n\r\n")
                        && let Ok(value) =
                            serde_json::from_slice::<serde_json::Value>(&bytes[split + 4..])
                    {
                        assert_eq!(value["engine"], "brave");
                        assert_eq!(value["page"], 3);
                        assert_eq!(value["query"], "private-query");
                        assert_eq!(value["language"], "en");
                        assert_eq!(value["safesearch"], 2);
                        assert_eq!(value["time_range"], "week");
                        break;
                    }
                }
                socket.write_all(format!("HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
            });
            let config = Config {
                client: Client::builder()
                    .no_proxy()
                    .redirect(Policy::none())
                    .timeout(Duration::from_secs(2))
                    .build()
                    .unwrap(),
                endpoint,
                settings: SearchConfig::parse(include_str!("../../private-search.toml")).unwrap(),
                namespace: String::new(),
            };
            let result = Searxng {
                name: "brave",
                options: SearchOptions {
                    language: "en",
                    safesearch: 2,
                    time_range: "week",
                },
            }
            .fetch_with(&config, "private-query", 2, "text")
            .await;
            if status.starts_with("409") {
                assert!(matches!(result, Err(EngineError::PaginationExpired(_))));
            } else if body.starts_with('{') {
                assert_eq!(result.unwrap().results.len(), 1);
            } else {
                let error = result.err().unwrap();
                assert!(!error.to_string().contains("private-query"));
                if status.contains("rate_limited") {
                    assert!(matches!(error, EngineError::Blocked {
                        kind: BlockKind::RateLimited, retry_after: Some(delay), ..
                    } if delay == Duration::from_secs(180)));
                } else if status.contains("captcha") {
                    assert!(matches!(
                        error,
                        EngineError::Blocked {
                            kind: BlockKind::Captcha,
                            ..
                        }
                    ));
                } else if status.contains("access_denied") {
                    assert!(matches!(
                        error,
                        EngineError::Blocked {
                            kind: BlockKind::AccessDenied,
                            ..
                        }
                    ));
                } else if status.contains("suspended") || status.contains("busy") {
                    let expected = if status.contains("suspended") {
                        3600
                    } else {
                        5
                    };
                    assert!(matches!(error, EngineError::Deferred { retry_after, .. }
                        if retry_after == Duration::from_secs(expected)));
                } else if status.contains("X-Search-Error: timeout") {
                    if status.contains("Retry-After") {
                        assert!(
                            matches!(error, EngineError::Blocked { retry_after: Some(delay), .. }
                            if delay == Duration::from_secs(3600))
                        );
                    } else {
                        assert!(matches!(error, EngineError::Timeout));
                    }
                }
            }
            server.await.unwrap();
        }
    }

    #[tokio::test]
    async fn rejects_oversized_and_truncated_bridge_responses() {
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            net::TcpListener,
        };

        let oversized_chunk = format!(
            "{:x}\r\n{}\r\n0\r\n\r\n",
            MAX_BODY + 1,
            "x".repeat(MAX_BODY + 1)
        );
        for response in [
            format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n",
                MAX_BODY + 1
            ),
            format!("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n{oversized_chunk}"),
            "HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{}".into(),
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n{}\r\n".into(),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let endpoint =
                Url::parse(&format!("http://{}/search", listener.local_addr().unwrap())).unwrap();
            let server = tokio::spawn(async move {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut request = [0; 4096];
                assert!(socket.read(&mut request).await.unwrap() > 0);
                let _ = socket.write_all(response.as_bytes()).await;
            });
            let config = Config {
                client: Client::builder()
                    .no_proxy()
                    .timeout(Duration::from_secs(2))
                    .build()
                    .unwrap(),
                endpoint,
                settings: SearchConfig::parse(include_str!("../../private-search.toml")).unwrap(),
                namespace: String::new(),
            };
            let error = Searxng {
                name: "brave",
                options: SearchOptions::default(),
            }
            .fetch_with(&config, "private-query", 0, "text")
            .await
            .err()
            .unwrap();
            assert!(!error.to_string().contains("private-query"));
            server.await.unwrap();
        }
    }
}
