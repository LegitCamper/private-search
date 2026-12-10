use std::{
    collections::HashMap,
    io::Cursor,
    sync::Mutex,
    time::{Duration, Instant, SystemTime},
};

use reqwest::{Client, Url, redirect::Policy};
use rocket::{
    Request, Response, State,
    http::{ContentType, Status},
    response::{self, Responder},
    tokio::{sync::Semaphore, time::timeout},
};

use crate::rate_limit::ThumbnailRateLimited;

const MAX_BYTES: usize = 2 * 1024 * 1024;
static DOWNLOADS: Semaphore = Semaphore::const_new(8);

pub struct ThumbnailClient {
    http: Client,
    cooldowns: Mutex<HashMap<String, Instant>>,
}

pub fn client() -> ThumbnailClient {
    let http = Client::builder()
        .redirect(Policy::none())
        .connect_timeout(Duration::from_secs(3))
        .timeout(Duration::from_secs(10))
        .user_agent("private-search/0.1 (self-hosted image previews)")
        .build()
        .expect("failed to build thumbnail client");
    ThumbnailClient {
        http,
        cooldowns: Mutex::new(HashMap::new()),
    }
}

#[derive(Debug)]
pub struct ThumbnailError {
    status: Status,
    retry_after: Option<Duration>,
}

impl From<Status> for ThumbnailError {
    fn from(status: Status) -> Self {
        Self {
            status,
            retry_after: None,
        }
    }
}

impl<'r> Responder<'r, 'static> for ThumbnailError {
    fn respond_to(self, _request: &'r Request<'_>) -> response::Result<'static> {
        let mut response = Response::build();
        response
            .status(self.status)
            .raw_header("Cache-Control", "no-store");
        if let Some(delay) = self.retry_after {
            response.raw_header(
                "Retry-After",
                delay
                    .as_secs()
                    .saturating_add(u64::from(delay.subsec_nanos() > 0))
                    .to_string(),
            );
        }
        response.ok()
    }
}

fn retry_delay(value: Option<&str>, now: SystemTime) -> Duration {
    value
        .and_then(|value| {
            value
                .trim()
                .parse::<u64>()
                .ok()
                .map(Duration::from_secs)
                .or_else(|| {
                    httpdate::parse_http_date(value)
                        .ok()
                        .map(|date| date.duration_since(now).unwrap_or_default())
                })
        })
        .filter(|delay| Instant::now().checked_add(*delay).is_some())
        .unwrap_or(Duration::from_secs(60))
}

impl ThumbnailClient {
    fn check_cooldown(&self, host: &str) -> Result<(), ThumbnailError> {
        let mut cooldowns = self.cooldowns.lock().unwrap();
        if let Some(delay) = cooldowns
            .get(host)
            .and_then(|until| until.checked_duration_since(Instant::now()))
        {
            return Err(ThumbnailError {
                status: Status::ServiceUnavailable,
                retry_after: Some(delay),
            });
        }
        cooldowns.remove(host);
        Ok(())
    }

    async fn fetch(&self, url: Url) -> Result<Thumbnail, ThumbnailError> {
        let host = url.host_str().ok_or(Status::BadRequest)?.to_owned();
        self.check_cooldown(&host)?;
        let _permit = timeout(Duration::from_secs(5), DOWNLOADS.acquire())
            .await
            .map_err(|_| Status::ServiceUnavailable)?
            .map_err(|_| Status::ServiceUnavailable)?;
        self.check_cooldown(&host)?;
        let response = self
            .http
            .get(url)
            .send()
            .await
            .map_err(|_| Status::BadGateway)?;
        if matches!(response.status().as_u16(), 429 | 503) {
            let delay = retry_delay(
                response
                    .headers()
                    .get("Retry-After")
                    .and_then(|value| value.to_str().ok()),
                SystemTime::now(),
            );
            let until = Instant::now()
                .checked_add(delay)
                .unwrap_or_else(Instant::now);
            let mut cooldowns = self.cooldowns.lock().unwrap();
            let deadline = cooldowns.entry(host).or_insert(until);
            *deadline = (*deadline).max(until);
            return Err(ThumbnailError {
                status: Status::ServiceUnavailable,
                retry_after: Some(deadline.saturating_duration_since(Instant::now())),
            });
        }
        read_thumbnail(response).await.map_err(Into::into)
    }
}

fn allowed_url(value: &str) -> Result<Url, Status> {
    let url = Url::parse(value).map_err(|_| Status::BadRequest)?;
    let host_allowed = match url.host_str() {
        Some("imgs.search.brave.com") => true,
        Some("upload.wikimedia.org" | "thumb.wikimedia.org") => {
            url.path().starts_with("/wikipedia/commons/")
        }
        _ => false,
    };
    if !host_allowed
        || url.scheme() != "https"
        || url.port_or_known_default() != Some(443)
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
    {
        return Err(Status::BadRequest);
    }
    Ok(url)
}

fn image_type(value: &str) -> Result<ContentType, Status> {
    match value.split(';').next().unwrap_or_default().trim() {
        "image/jpeg" => Ok(ContentType::JPEG),
        "image/png" => Ok(ContentType::PNG),
        "image/gif" => Ok(ContentType::GIF),
        "image/webp" => Ok(ContentType::new("image", "webp")),
        "image/avif" => Ok(ContentType::new("image", "avif")),
        _ => Err(Status::UnsupportedMediaType),
    }
}

pub struct Thumbnail {
    content_type: ContentType,
    bytes: Vec<u8>,
}

impl<'r> Responder<'r, 'static> for Thumbnail {
    fn respond_to(self, _request: &'r Request<'_>) -> response::Result<'static> {
        // ponytail: browser cache only; add bounded shared caching if preview traffic warrants it.
        Response::build()
            .header(self.content_type)
            .raw_header("Cache-Control", "private, max-age=3600")
            .raw_header("X-Content-Type-Options", "nosniff")
            .raw_header("Content-Security-Policy", "default-src 'none'; sandbox")
            .sized_body(self.bytes.len(), Cursor::new(self.bytes))
            .ok()
    }
}

#[rocket::get("/thumbnail?<url>")]
pub async fn thumbnail(
    _limit: ThumbnailRateLimited,
    client: &State<ThumbnailClient>,
    url: &str,
) -> Result<Thumbnail, ThumbnailError> {
    let url = allowed_url(url)?;
    client.fetch(url).await
}

async fn read_thumbnail(mut response: reqwest::Response) -> Result<Thumbnail, Status> {
    if !response.status().is_success() {
        return Err(Status::BadGateway);
    }
    let content_type = image_type(
        response
            .headers()
            .get("content-type")
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default(),
    )?;
    if response
        .content_length()
        .is_some_and(|length| length > MAX_BYTES as u64)
    {
        return Err(Status::PayloadTooLarge);
    }
    let mut bytes = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| Status::BadGateway)? {
        if chunk.len() > MAX_BYTES - bytes.len() {
            return Err(Status::PayloadTooLarge);
        }
        bytes.extend_from_slice(&chunk);
    }
    if bytes.is_empty() {
        return Err(Status::BadGateway);
    }
    Ok(Thumbnail {
        content_type,
        bytes,
    })
}

#[cfg(test)]
mod test {
    use super::*;
    use rocket::tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        net::TcpListener,
    };

    async fn upstream(status: u16, headers: &str, body: &[u8]) -> reqwest::Response {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let mut response =
            format!("HTTP/1.1 {status} Test\r\nConnection: close\r\n{headers}\r\n").into_bytes();
        response.extend_from_slice(body);
        rocket::tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut request = [0; 4096];
            assert!(socket.read(&mut request).await.unwrap() > 0);
            let _ = socket.write_all(&response).await;
        });
        client()
            .http
            .get(format!("http://{address}/"))
            .send()
            .await
            .unwrap()
    }

    #[test]
    fn only_known_https_thumbnail_hosts_are_allowed() {
        for url in [
            "https://imgs.search.brave.com/thumbnail.jpg",
            "https://upload.wikimedia.org/wikipedia/commons/thumb/c/ca/Cat.jpg/300px-Cat.jpg",
            "https://thumb.wikimedia.org/wikipedia/commons/thumb/c/ca/Cat.jpg/300px-Cat.jpg",
        ] {
            assert!(allowed_url(url).is_ok());
        }
        for url in [
            "http://imgs.search.brave.com/image.jpg",
            "https://127.0.0.1/image.jpg",
            "https://169.254.169.254/",
            "file:///etc/passwd",
            "https://example.com/image.jpg",
            "https://imgs.search.brave.com.evil.test/image.jpg",
            "https://user:secret@imgs.search.brave.com/image.jpg",
            "https://imgs.search.brave.com:444/image.jpg",
            "https://upload.wikimedia.org/other/image.jpg",
        ] {
            assert_eq!(allowed_url(url), Err(Status::BadRequest), "{url}");
        }
    }

    #[test]
    fn retry_after_accepts_seconds_dates_and_safe_fallbacks() {
        let now = SystemTime::UNIX_EPOCH + Duration::from_secs(1_700_000_000);
        assert_eq!(retry_delay(Some("120"), now), Duration::from_secs(120));
        let date = httpdate::fmt_http_date(now + Duration::from_secs(90));
        assert_eq!(retry_delay(Some(&date), now), Duration::from_secs(90));
        assert_eq!(
            retry_delay(Some(&httpdate::fmt_http_date(now)), now),
            Duration::ZERO
        );
        for value in [None, Some("bad"), Some("-1"), Some("18446744073709551615")] {
            assert_eq!(retry_delay(value, now), Duration::from_secs(60));
        }
    }

    #[rocket::async_test]
    async fn throttle_suppresses_upstream_requests_until_host_recovers() {
        for status in [429, 503] {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let url = Url::parse(&format!("http://{}/", listener.local_addr().unwrap())).unwrap();
            let server = rocket::tokio::spawn(async move {
                for response in [
                    format!("HTTP/1.1 {status} Busy\r\nContent-Length: 0\r\nRetry-After: 60\r\nConnection: close\r\n\r\n"),
                    "HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 3\r\nConnection: close\r\n\r\npng".into(),
                ] {
                    let (mut socket, _) = listener.accept().await.unwrap();
                    let mut request = [0; 4096];
                    assert!(socket.read(&mut request).await.unwrap() > 0);
                    socket.write_all(response.as_bytes()).await.unwrap();
                }
            });
            let client = client();
            for _ in 0..3 {
                let error = client.fetch(url.clone()).await.err().unwrap();
                assert_eq!(error.status, Status::ServiceUnavailable);
                assert!(error.retry_after.unwrap() > Duration::from_secs(55));
            }
            assert!(client.check_cooldown("other.example").is_ok());
            client
                .cooldowns
                .lock()
                .unwrap()
                .insert("127.0.0.1".into(), Instant::now() - Duration::from_secs(1));
            assert_eq!(client.fetch(url).await.unwrap().bytes, b"png");
            server.await.unwrap();
        }
    }

    #[rocket::async_test]
    async fn cooling_thumbnail_route_returns_uncached_retry_after() {
        let client = client();
        client.cooldowns.lock().unwrap().insert(
            "upload.wikimedia.org".into(),
            Instant::now() + Duration::from_secs(60),
        );
        let app = rocket::local::asynchronous::Client::tracked(
            rocket::build()
                .manage(client)
                .manage(crate::rate_limit::RateLimiter::default())
                .mount("/", rocket::routes![thumbnail]),
        )
        .await
        .unwrap();
        let response = app
            .get(
                "/thumbnail?url=https%3A%2F%2Fupload.wikimedia.org%2Fwikipedia%2Fcommons%2Fcat.png",
            )
            .dispatch()
            .await;
        assert_eq!(response.status(), Status::ServiceUnavailable);
        assert_eq!(response.headers().get_one("Retry-After"), Some("60"));
        assert_eq!(
            response.headers().get_one("Cache-Control"),
            Some("no-store")
        );
    }

    #[test]
    fn only_raster_image_types_are_served() {
        assert_eq!(
            image_type("image/jpeg; charset=binary"),
            Ok(ContentType::JPEG)
        );
        for mime in ["image/svg+xml", "text/html", "application/octet-stream", ""] {
            assert_eq!(image_type(mime), Err(Status::UnsupportedMediaType));
        }
    }

    #[rocket::async_test]
    async fn upstream_failures_redirects_and_oversized_bodies_are_rejected() {
        for (status, headers, body, expected) in [
            (
                302,
                "Location: http://127.0.0.1:1/private\r\n",
                vec![],
                Status::BadGateway,
            ),
            (
                503,
                "Content-Type: image/png\r\n",
                vec![1],
                Status::BadGateway,
            ),
            (
                200,
                "Content-Type: text/html\r\n",
                b"<html>blocked</html>".to_vec(),
                Status::UnsupportedMediaType,
            ),
            (
                200,
                "Content-Type: image/svg+xml\r\n",
                vec![1],
                Status::UnsupportedMediaType,
            ),
            (
                200,
                "Content-Type: image/png\r\nContent-Length: 2097153\r\n",
                vec![],
                Status::PayloadTooLarge,
            ),
            (
                200,
                "Content-Type: image/png\r\n",
                vec![0; MAX_BYTES + 1],
                Status::PayloadTooLarge,
            ),
            (
                200,
                "Content-Type: image/png\r\n",
                vec![],
                Status::BadGateway,
            ),
        ] {
            let result = read_thumbnail(upstream(status, headers, &body).await).await;
            assert!(matches!(result, Err(actual) if actual == expected));
        }
        let result = read_thumbnail(upstream(200, "Content-Type: image/png\r\n", &[1, 2, 3]).await)
            .await
            .unwrap();
        assert_eq!(result.bytes, vec![1, 2, 3]);
    }

    #[rocket::get("/")]
    fn image() -> Thumbnail {
        Thumbnail {
            content_type: ContentType::PNG,
            bytes: vec![1, 2, 3],
        }
    }

    #[rocket::async_test]
    async fn thumbnail_response_has_private_cache_and_no_sniffing() {
        let app = rocket::local::asynchronous::Client::tracked(
            rocket::build().mount("/", rocket::routes![image]),
        )
        .await
        .unwrap();
        let response = app.get("/").dispatch().await;
        assert_eq!(
            response.headers().get_one("Cache-Control"),
            Some("private, max-age=3600")
        );
        assert_eq!(
            response.headers().get_one("X-Content-Type-Options"),
            Some("nosniff")
        );
        assert_eq!(response.content_type(), Some(ContentType::PNG));
        assert_eq!(response.into_bytes().await.unwrap(), vec![1, 2, 3]);
    }
}
