use crate::{
    EngineError, EngineInfo, ImageEngine, RawImage, RawResult, SearchEngine, body_or_block,
    parse_images, parse_search,
    proxy::{self, Plan, Route},
};
use async_trait::async_trait;
use percent_encoding::{NON_ALPHANUMERIC, utf8_percent_encode};
use serde::Deserialize;

#[derive(Clone)]
pub struct Brave;

impl EngineInfo for Brave {
    fn name(&self) -> &'static str {
        "Brave"
    }
}

/// Results per `offset` increment on Brave's web results page — confirmed
/// empirically, not documented by Brave.
const BRAVE_RESULTS_PER_PAGE: usize = 20;

fn api_key() -> Option<String> {
    std::env::var("BRAVE_SEARCH_API_KEY")
        .ok()
        .filter(|key| !key.trim().is_empty())
}

fn api_request(
    path: &str,
    key: &str,
    query: &str,
    start: usize,
    count: usize,
) -> Result<reqwest::RequestBuilder, EngineError> {
    let mut token = reqwest::header::HeaderValue::from_str(key)
        .map_err(|_| EngineError::ParseError("invalid BRAVE_SEARCH_API_KEY header".into()))?;
    token.set_sensitive(true);
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(std::time::Duration::from_secs(3))
        .timeout(std::time::Duration::from_secs(8))
        .build()
        .map_err(EngineError::ReqwestError)?;
    let request = client
        .get(format!("https://api.search.brave.com/res/v1/{path}/search"))
        .header("Accept", "application/json")
        .header("X-Subscription-Token", token)
        .query(&[("q", query.to_owned()), ("count", count.to_string())]);
    Ok(if path == "web" {
        request.query(&[("offset", start / BRAVE_RESULTS_PER_PAGE)])
    } else {
        request
    })
}

async fn api_body(request: reqwest::RequestBuilder) -> Result<String, EngineError> {
    let response = request.send().await.map_err(EngineError::ReqwestError)?;
    let status = response.status();
    let body = body_or_block(response, "Brave").await?;
    if !status.is_success() {
        return Err(EngineError::ParseError(format!(
            "Brave API returned HTTP {}",
            status.as_u16()
        )));
    }
    Ok(body)
}

#[derive(Deserialize)]
struct ApiWebResponse {
    #[serde(rename = "type")]
    kind: String,
    web: Option<ApiWebResults>,
}

#[derive(Deserialize)]
struct ApiWebResults {
    results: Vec<ApiWebResult>,
}

#[derive(Deserialize)]
struct ApiWebResult {
    url: String,
    title: String,
    #[serde(default)]
    description: String,
}

fn parse_api_search(body: &str) -> Result<Vec<RawResult>, EngineError> {
    let response: ApiWebResponse = serde_json::from_str(body)
        .map_err(|_| EngineError::ParseError("invalid Brave web API response".into()))?;
    if response.kind != "search" {
        return Err(EngineError::ParseError(
            "unexpected Brave web API response type".into(),
        ));
    }
    Ok(response
        .web
        .map(|web| web.results)
        .unwrap_or_default()
        .into_iter()
        .map(|result| RawResult {
            url: result.url,
            title: result.title,
            description: scraper::Html::parse_fragment(&result.description)
                .root_element()
                .text()
                .collect(),
        })
        .collect())
}

#[derive(Deserialize)]
struct ApiImageResponse {
    results: Vec<ApiImage>,
}

#[derive(Deserialize)]
struct ApiImage {
    title: String,
    thumbnail: ApiThumbnail,
}

#[derive(Deserialize)]
struct ApiThumbnail {
    src: String,
}

fn parse_api_images(body: &str) -> Result<Vec<RawImage>, EngineError> {
    let response: ApiImageResponse = serde_json::from_str(body)
        .map_err(|_| EngineError::ParseError("invalid Brave image API response".into()))?;
    Ok(response
        .results
        .into_iter()
        .map(|image| RawImage {
            url: image.thumbnail.src,
            title: image.title,
        })
        .collect())
}

fn build_search_url(query: &str, start: usize) -> String {
    let page = start / BRAVE_RESULTS_PER_PAGE;
    let query = utf8_percent_encode(query, NON_ALPHANUMERIC);
    let mut url = format!("https://search.brave.com/search?q={query}");
    if page > 0 {
        url.push_str(&format!("&offset={page}"));
    }
    url
}

fn build_image_search_url(query: &str) -> String {
    let query = utf8_percent_encode(query, NON_ALPHANUMERIC);
    format!("https://search.brave.com/images?q={query}")
}

// A real Brave results page always has the SvelteKit app shell's
// `id="search-page"` container, even with 0 hits; only a block/captcha
// interstitial omits it. Without this check a block silently parses to an
// empty Vec, indistinguishable from genuine exhaustion. (Brave's pre-2026
// markup used `id="results"`; the SvelteKit redesign dropped it.)
fn looks_like_search_results(html: &str) -> bool {
    html.contains(r#"id="search-page""#)
}

fn looks_like_image_results(html: &str) -> bool {
    html.contains("image-result")
}

#[async_trait]
impl SearchEngine for Brave {
    fn page_size(&self) -> Option<usize> {
        Some(BRAVE_RESULTS_PER_PAGE)
    }

    async fn search_results(
        &self,
        query: &str,
        start: usize,
        _count: usize,
    ) -> Result<Vec<RawResult>, EngineError> {
        if let Some(key) = api_key() {
            if start / BRAVE_RESULTS_PER_PAGE > 9 {
                return Ok(Vec::new());
            }
            return parse_api_search(&api_body(api_request("web", &key, query, start, 20)?).await?);
        }
        let url = build_search_url(query, start);
        proxy::race(
            Plan {
                engine: "Brave",
                target: &url,
                pinned: None,
            },
            |route| fetch_search(route, url.clone()),
        )
        .await
        .map(|won| won.value)
    }
}

async fn fetch_search(route: Route, url: String) -> Result<Vec<RawResult>, EngineError> {
    let resp = route
        .client()
        .get(url)
        .send()
        .await
        .map_err(EngineError::ReqwestError)?;
    let html = body_or_block(resp, "Brave").await?;
    if !looks_like_search_results(&html) {
        return Err(proxy::marker_error(
            "Brave",
            &route.id,
            "Brave response markup may have changed; results marker was missing",
        ));
    }
    parse_search_response(&html)
}

pub fn parse_search_response(html: &str) -> Result<Vec<RawResult>, EngineError> {
    // Brave's SvelteKit page tags every snippet with a `data-type`; organic
    // web hits are `data-type="web"`, which also excludes `cluster`/news/
    // video rollup blocks (the old markup's `#results` wrapper and
    // `.standalone` class are gone).
    let results = parse_search(
        html,
        r#".snippet[data-pos][data-type="web"]"#,
        ".title",
        "a",
        ".generic-snippet, .video-snippet > .snippet-description",
    );
    Ok(results
        .into_iter()
        .map(|mut result| {
            if result.url.starts_with("/go/v1/") {
                result.url.insert_str(0, "https://search.brave.com");
            }
            result
        })
        .collect())
}

#[async_trait]
impl ImageEngine for Brave {
    /// Both the static page and the image API provide a single batch.
    async fn search_images(
        &self,
        query: &str,
        start: usize,
        _count: usize,
    ) -> Result<Vec<RawImage>, EngineError> {
        if start > 0 {
            return Ok(Vec::new());
        }
        if let Some(key) = api_key() {
            return parse_api_images(&api_body(api_request("images", &key, query, 0, 100)?).await?);
        }
        let url = build_image_search_url(query);
        proxy::race(
            Plan {
                engine: "Brave",
                target: &url,
                pinned: None,
            },
            |route| fetch_images(route, url.clone()),
        )
        .await
        .map(|won| won.value)
    }
}

async fn fetch_images(route: Route, url: String) -> Result<Vec<RawImage>, EngineError> {
    let resp = route
        .client()
        .get(url)
        .send()
        .await
        .map_err(EngineError::ReqwestError)?;

    let html = body_or_block(resp, "Brave").await?;
    if !looks_like_image_results(&html) {
        return Err(proxy::marker_error(
            "Brave",
            &route.id,
            "Brave image response markup may have changed; results marker was missing",
        ));
    }

    parse_image_response(&html)
}

pub fn parse_image_response(html: &str) -> Result<Vec<RawImage>, EngineError> {
    // Brave mixes a non-image "Find elsewhere" navigation card into the same
    // `.image-result` class as real image tiles. That card has no `<img>`,
    // so including it produces a broken entry with an empty `url` and
    // `title` in every live Brave image search — exclude it by its second
    // class instead.
    Ok(parse_images(
        html,
        ".image-result:not(.image-result-search-elsewhere)",
        ".image-metadata-title",
        "img",
    ))
}

#[cfg(test)]
mod test {
    use super::*;

    #[tokio::test]
    async fn image_pagination_does_not_refetch_the_first_page() {
        assert!(Brave.search_images("cats", 1, 25).await.unwrap().is_empty());
    }

    #[test]
    fn api_request_encodes_query_keeps_token_out_of_url_and_pages_correctly() {
        let request = api_request("web", "test-token", "cats & dogs", 40, 20)
            .unwrap()
            .build()
            .unwrap();
        assert_eq!(request.url().host_str(), Some("api.search.brave.com"));
        assert!(
            request
                .url()
                .query_pairs()
                .any(|(key, value)| key == "offset" && value == "2")
        );
        assert!(
            request
                .url()
                .query_pairs()
                .any(|(key, value)| key == "q" && value == "cats & dogs")
        );
        assert!(!request.url().as_str().contains("test-token"));
        assert!(request.headers()["X-Subscription-Token"].is_sensitive());
        let image = api_request("images", "test-token", "cats", 0, 100)
            .unwrap()
            .build()
            .unwrap();
        assert!(!image.url().query_pairs().any(|(key, _)| key == "offset"));
        assert!(api_request("web", "invalid\nkey", "cats", 0, 20).is_err());
    }

    #[test]
    fn web_api_response_preserves_rank_and_removes_snippet_markup() {
        let rows = parse_api_search(r#"{"type":"search","web":{"results":[
            {"url":"https://example.com/first","title":"First","description":"A <strong>cat</strong> &amp; dog"},
            {"url":"https://example.com/second","title":"Second"}
        ]}}"#).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].description, "A cat & dog");
        assert_eq!(rows[1].description, "");
        assert!(parse_api_search(r#"{"type":"search"}"#).unwrap().is_empty());
        for body in [
            "{}",
            r#"{"type":"ErrorResponse"}"#,
            r#"{"type":"search","web":{}}"#,
        ] {
            assert!(parse_api_search(body).is_err());
        }
    }

    #[test]
    fn image_api_uses_thumbnail_not_publisher_url() {
        let rows = parse_api_images(
            r#"{"results":[{"url":"https://publisher.example/page","title":"Cat",
            "thumbnail":{"src":"https://imgs.search.brave.com/cat"}}]}"#,
        )
        .unwrap();
        assert_eq!(rows[0].url, "https://imgs.search.brave.com/cat");
        assert!(parse_api_images(r#"{"results":[]}"#).unwrap().is_empty());
        assert!(parse_api_images(r#"{"error":"unavailable"}"#).is_err());
    }

    #[test]
    fn filtered_pages_advance_by_upstream_page_not_parsed_count() {
        for count in [1, 12, 19, 20, 23] {
            let next = Brave.next_start(0, count);
            assert_eq!(next, 20);
            assert!(build_search_url("rust", next).ends_with("&offset=1"));
            assert_eq!(Brave.next_start(next, count), 40);
        }
    }

    #[test]
    fn build_search_url_omits_offset_on_first_page() {
        assert_eq!(
            build_search_url("rust async", 0),
            "https://search.brave.com/search?q=rust%20async"
        );
        assert_eq!(
            build_search_url("rust async", BRAVE_RESULTS_PER_PAGE - 1),
            "https://search.brave.com/search?q=rust%20async"
        );
    }

    #[test]
    fn build_search_url_adds_offset_for_later_pages() {
        assert_eq!(
            build_search_url("rust async", BRAVE_RESULTS_PER_PAGE),
            "https://search.brave.com/search?q=rust%20async&offset=1"
        );
        assert_eq!(
            build_search_url("rust async", BRAVE_RESULTS_PER_PAGE * 2 + 5),
            "https://search.brave.com/search?q=rust%20async&offset=2"
        );
    }

    #[test]
    fn build_search_url_encodes_reserved_characters() {
        assert_eq!(
            build_search_url("AT&T c++ #tag", 0),
            "https://search.brave.com/search?q=AT%26T%20c%2B%2B%20%23tag"
        );
    }

    /// Non-ASCII queries must survive a full percent-encode round trip —
    /// regression guard for "encoding support" (unicode search terms are a
    /// normal, not edge-case, input for a search engine).
    #[test]
    fn build_search_url_encodes_non_ascii_query() {
        assert_eq!(
            build_search_url("café 日本語", 0),
            "https://search.brave.com/search?q=caf%C3%A9%20%E6%97%A5%E6%9C%AC%E8%AA%9E"
        );
    }

    #[test]
    fn looks_like_search_results_rejects_a_block_page() {
        assert!(looks_like_search_results(
            r#"<div id="search-page">...</div>"#
        ));
        assert!(!looks_like_search_results(
            "<html><body>please verify you're human</body></html>"
        ));
    }

    #[test]
    fn looks_like_image_results_rejects_a_block_page() {
        assert!(looks_like_image_results(
            r#"<div class="image-result">...</div>"#
        ));
        assert!(!looks_like_image_results(
            "<html><body>please verify you're human</body></html>"
        ));
    }

    // Mirrors Brave's SvelteKit markup (confirmed against a live fetch):
    // snippets are tagged with `data-type`, and only `data-type="web"` rows
    // are organic results — `cluster` (and news/video rollups) share the
    // same `.snippet` class but must be excluded.
    const SEARCH_FIXTURE: &str = r#"
        <div id="search-page">
            <div class="snippet svelte-x" data-pos="1" data-type="web">
                <a href="https://example.com/rust">
                    <div class="title search-snippet-title">Rust Programming Language</div>
                </a>
                <div class="generic-snippet">A systems language for reliable software.</div>
            </div>
            <div class="snippet svelte-x" data-pos="2" data-type="web">
                <a href="https://example.com/video">
                    <div class="title search-snippet-title">Rust in 100 seconds</div>
                </a>
                <div class="video-snippet">
                    <div class="snippet-description">A quick video overview.</div>
                </div>
            </div>
            <div class="snippet svelte-x" data-pos="3" data-type="cluster">
                <a href="https://example.com/ignored">
                    <div class="title">Should be excluded</div>
                </a>
                <div class="generic-snippet">Cluster rollups aren't organic results.</div>
            </div>
        </div>
    "#;

    #[test]
    fn parse_search_response_extracts_results_and_skips_non_web_snippets() {
        let results = parse_search_response(SEARCH_FIXTURE).unwrap();

        assert_eq!(results.len(), 2);

        assert_eq!(results[0].url, "https://example.com/rust");
        assert_eq!(results[0].title, "Rust Programming Language");
        assert_eq!(
            results[0].description,
            "A systems language for reliable software."
        );

        assert_eq!(results[1].url, "https://example.com/video");
        assert_eq!(results[1].title, "Rust in 100 seconds");
        assert_eq!(results[1].description, "A quick video overview.");

        assert!(
            results
                .iter()
                .all(|r| r.url != "https://example.com/ignored")
        );
    }

    const IMAGE_FIXTURE: &str = r#"
        <div class="image-result">
            <img src="https://imgs.example.com/rust-logo.png">
            <div class="image-metadata-title">Rust Logo</div>
        </div>
        <div class="image-result">
            <img src="https://imgs.example.com/ferris.png">
            <div class="image-metadata-title">Ferris the Crab</div>
        </div>
    "#;

    #[test]
    fn relative_brave_redirects_use_braves_origin_not_the_local_app() {
        let html = SEARCH_FIXTURE.replace("https://example.com/rust", "/go/v1/opaque-token");
        let results = parse_search_response(&html).unwrap();
        assert_eq!(
            results[0].url,
            "https://search.brave.com/go/v1/opaque-token"
        );
        assert_eq!(results[1].url, "https://example.com/video");
    }

    #[test]
    fn parse_image_response_extracts_images() {
        let images = parse_image_response(IMAGE_FIXTURE).unwrap();

        assert_eq!(images.len(), 2);
        assert_eq!(images[0].url, "https://imgs.example.com/rust-logo.png");
        assert_eq!(images[0].title, "Rust Logo");
        assert_eq!(images[1].url, "https://imgs.example.com/ferris.png");
        assert_eq!(images[1].title, "Ferris the Crab");
    }

    // These pin the parsers against real Brave markup captured on
    // 2026-08-19 (`tests/fixtures/brave/`), so the next upstream redesign
    // fails CI with a loud assertion instead of silently returning zero
    // results to users, the way the SvelteKit rewrite did. Fixtures are read
    // straight off disk (not through `fixtures::cached_html`), so a missing
    // file fails the test instead of quietly falling back to a live fetch.
    fn read_brave_fixture(relative: &str) -> String {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(relative);
        std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("missing fixture {relative}: {e}"))
    }

    #[test]
    fn looks_like_search_results_accepts_the_real_brave_fixture() {
        let html = read_brave_fixture("brave/search_p0.html");
        assert!(looks_like_search_results(&html));
    }

    #[test]
    fn parse_search_response_returns_twenty_results_from_the_real_fixture() {
        let html = read_brave_fixture("brave/search_p0.html");
        let results = parse_search_response(&html).unwrap();
        assert_eq!(results.len(), 20);
    }

    #[test]
    fn parse_search_response_extracts_non_empty_fields_from_the_real_fixture() {
        let html = read_brave_fixture("brave/search_p0.html");
        let results = parse_search_response(&html).unwrap();
        assert!(
            results
                .iter()
                .all(|r| !r.url.is_empty() && !r.title.is_empty()),
            "a selector that matches containers but extracts nothing would \
             leave url/title empty — the exact failure mode that made Brave \
             return empty strings"
        );
    }

    #[test]
    fn parse_search_response_first_result_matches_the_real_fixture() {
        let html = read_brave_fixture("brave/search_p0.html");
        let results = parse_search_response(&html).unwrap();
        assert_eq!(results[0].url, "https://rust-lang.github.io/async-book/");
        assert_eq!(
            results[0].title,
            "Introduction - Asynchronous Programming in Rust"
        );
    }

    #[test]
    fn parse_search_response_page_two_does_not_repeat_page_one_on_the_real_fixtures() {
        let page1 = parse_search_response(&read_brave_fixture("brave/search_p0.html")).unwrap();
        let page2 = parse_search_response(&read_brave_fixture("brave/search_p1.html")).unwrap();

        assert_eq!(page2.len(), 20);
        assert!(
            page2
                .iter()
                .all(|r2| !page1.iter().any(|r1| r1.url == r2.url)),
            "pagination should advance, not repeat page 1's results"
        );
    }

    #[test]
    fn parse_image_response_returns_fifty_images_from_the_real_fixture() {
        let html = read_brave_fixture("brave/images_p0.html");
        assert!(looks_like_image_results(&html));

        let images = parse_image_response(&html).unwrap();
        assert_eq!(images.len(), 50);
        assert!(
            images
                .iter()
                .all(|i| !i.url.is_empty() && !i.title.is_empty()),
            "a selector that matches Brave's non-image \"Find elsewhere\" \
             filler card would leave url/title empty on that entry"
        );
    }

    use crate::fixtures::cached_html;

    #[ignore]
    #[tokio::test]
    async fn test_brave_search_live() {
        let html = cached_html(
            "brave/search_p0.html",
            &build_search_url("rust async", 0),
            looks_like_search_results,
        )
        .await;
        let results = parse_search_response(&html).unwrap();
        assert!(!results.is_empty());
    }

    #[ignore]
    #[tokio::test]
    async fn test_brave_search_pagination_live() {
        let page1_html = cached_html(
            "brave/search_p0.html",
            &build_search_url("rust async", 0),
            looks_like_search_results,
        )
        .await;
        let page2_html = cached_html(
            "brave/search_p1.html",
            &build_search_url("rust async", BRAVE_RESULTS_PER_PAGE),
            looks_like_search_results,
        )
        .await;

        let page1 = parse_search_response(&page1_html).unwrap();
        let page2 = parse_search_response(&page2_html).unwrap();

        assert!(!page1.is_empty());
        assert!(!page2.is_empty());
        assert!(
            page1
                .iter()
                .all(|r| !page2.iter().any(|r2| r2.url == r.url)),
            "page 2 should not repeat page 1's results"
        );
    }

    #[ignore]
    #[tokio::test]
    async fn test_brave_images_live() {
        let html = cached_html(
            "brave/images_p0.html",
            &build_image_search_url("rust async"),
            looks_like_image_results,
        )
        .await;
        let images = parse_image_response(&html).unwrap();
        assert!(!images.is_empty());
    }
}
