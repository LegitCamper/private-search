use async_trait::async_trait;
use serde::Deserialize;

use crate::{EngineError, EngineInfo, ImageEngine, RawImage, sites};

#[derive(Clone)]
pub struct WikimediaCommons;

const PER_PAGE: usize = 20;
const USER_AGENT: &str =
    "private-search/0.1 (https://github.com/legitcamper/private-search; self-hosted metasearch)";

impl EngineInfo for WikimediaCommons {
    fn name(&self) -> &'static str {
        "Wikimedia Commons"
    }
}

fn search_url(query: &str, start: usize) -> String {
    format!(
        "https://commons.wikimedia.org/w/api.php?action=query&format=json&formatversion=2\
         &generator=search&gsrnamespace=6&gsrsearch={}&gsrlimit={PER_PAGE}&gsroffset={start}\
         &prop=imageinfo&iiprop=url&iiurlwidth=300&maxlag=5",
        sites::encode(&format!("{query} filetype:bitmap")),
    )
}

#[derive(Deserialize)]
struct Response {
    query: Option<Query>,
    error: Option<serde_json::Value>,
    batchcomplete: Option<bool>,
}

#[derive(Deserialize)]
struct Query {
    pages: Vec<Page>,
}

#[derive(Deserialize)]
struct Page {
    index: usize,
    title: String,
    #[serde(default)]
    imageinfo: Vec<ImageInfo>,
}

#[derive(Deserialize)]
struct ImageInfo {
    thumburl: Option<String>,
}

fn images(response: Response) -> Result<Vec<RawImage>, EngineError> {
    if response.error.is_some() {
        return Err(EngineError::ParseError(
            "Wikimedia Commons returned an API error".into(),
        ));
    }
    let Some(mut query) = response.query else {
        return if response.batchcomplete == Some(true) {
            Ok(Vec::new())
        } else {
            Err(EngineError::ParseError(
                "Wikimedia Commons response is missing results".into(),
            ))
        };
    };
    query.pages.sort_by_key(|page| page.index);
    Ok(query
        .pages
        .into_iter()
        .filter_map(|page| {
            let mut url =
                reqwest::Url::parse(&page.imageinfo.into_iter().find_map(|info| info.thumburl)?)
                    .ok()?;
            if url.scheme() != "https"
                || !matches!(
                    url.host_str(),
                    Some("upload.wikimedia.org" | "thumb.wikimedia.org")
                )
                || !url.path().starts_with("/wikipedia/commons/")
            {
                return None;
            }
            url.set_query(None);
            Some(RawImage {
                url: url.into(),
                title: page
                    .title
                    .strip_prefix("File:")
                    .unwrap_or(&page.title)
                    .replace('_', " "),
            })
        })
        .collect())
}

#[async_trait]
impl ImageEngine for WikimediaCommons {
    fn next_image_start(&self, start: usize, _result_count: usize) -> usize {
        start.saturating_add(PER_PAGE)
    }

    async fn search_images(
        &self,
        query: &str,
        start: usize,
        _count: usize,
    ) -> Result<Vec<RawImage>, EngineError> {
        let response = sites::get_json_with(
            &search_url(query, start),
            self.name(),
            &[("User-Agent", USER_AGENT)],
        )
        .await?;
        images(response)
    }
}

#[cfg(test)]
mod test {
    use super::*;

    #[test]
    fn image_search_encodes_terms_and_advances_past_filtered_rows() {
        let url = search_url("cats & dogs", 20);
        assert!(url.contains("gsrsearch=cats%20%26%20dogs%20filetype:bitmap"));
        assert!(url.contains("gsroffset=20"));
        assert_eq!(WikimediaCommons.next_image_start(20, 3), 40);
    }

    #[test]
    fn image_results_keep_search_order_and_skip_missing_previews() {
        let response = serde_json::from_str(r#"{"query":{"pages":[
            {"index":2,"title":"File:Second_cat.jpg","imageinfo":[{"thumburl":"https://upload.wikimedia.org/wikipedia/commons/second.jpg"}]},
            {"index":1,"title":"File:First_cat.jpg","imageinfo":[{"thumburl":"https://thumb.wikimedia.org/wikipedia/commons/first.jpg?utm_source=commons"}]},
            {"index":3,"title":"File:Missing.jpg"}
        ]}}"#).unwrap();
        let results = images(response).unwrap();
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].title, "First cat.jpg");
        assert_eq!(
            results[0].url,
            "https://thumb.wikimedia.org/wikipedia/commons/first.jpg"
        );
        assert!(results[1].url.ends_with("second.jpg"));
    }

    #[test]
    fn empty_results_are_distinct_from_malformed_and_failed_responses() {
        assert!(
            images(serde_json::from_str(r#"{"batchcomplete":true}"#).unwrap())
                .unwrap()
                .is_empty()
        );
        for body in ["{}", r#"{"error":{"code":"maxlag"}}"#] {
            assert!(images(serde_json::from_str(body).unwrap()).is_err());
        }
    }
}
