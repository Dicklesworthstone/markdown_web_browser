//! One bounded HTTP exchange over Asupersync's native runtime, sockets and TLS.
//!
//! Credentials and request bodies arrive only on stdin. Stdout is one versioned
//! JSON result; diagnostics never contain request, response, URL or error text.

use asupersync::http::Client;
use asupersync::http::h1::{ClientError, HttpError, Method, ParsedUrl};
use asupersync::runtime::{RootDrainOutcome, RuntimeBuilder};
use asupersync::signal::{SignalKind, signal};
use asupersync::{CancelKind, Cx};
use serde::{Deserialize, Serialize};
use std::future::{Future, poll_fn};
use std::io::{self, Read, Write};
use std::process::ExitCode;
use std::time::Duration;

const PROTOCOL: &str = "mdwb.http.v1";
const MAX_INPUT_BYTES: usize = 32 * 1024 * 1024;
const MAX_RESPONSE_BYTES: usize = 16 * 1024 * 1024;
const MAX_HEADER_BYTES: usize = 64 * 1024;
const MAX_TIMEOUT_MS: u64 = 600_000;
const USER_AGENT: &str =
    "markdown_web_browser/0.1 (+https://github.com/Dicklesworthstone/markdown_web_browser)";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct HttpRequest {
    protocol: String,
    method: String,
    url: String,
    headers: Vec<(String, String)>,
    body: String,
    timeout_ms: u64,
    #[serde(default = "default_response_limit")]
    max_response_bytes: usize,
}

const fn default_response_limit() -> usize {
    MAX_RESPONSE_BYTES
}

#[derive(Serialize)]
struct HttpResponse {
    protocol: &'static str,
    status: u16,
    headers: Vec<(String, String)>,
    body: String,
}

#[derive(Clone, Copy, Serialize)]
struct SafeError {
    code: &'static str,
    message: &'static str,
}

impl SafeError {
    const fn new(code: &'static str, message: &'static str) -> Self {
        Self { code, message }
    }

    const fn invalid() -> Self {
        Self::new("invalid_request", "Invalid HTTP transport request")
    }
}

#[derive(Serialize)]
struct ErrorResponse {
    protocol: &'static str,
    error: SafeError,
}

fn parse_request(input: &[u8]) -> Result<HttpRequest, SafeError> {
    if input.len() > MAX_INPUT_BYTES {
        return Err(SafeError::new("input_too_large", "HTTP transport input exceeds limit"));
    }
    let request: HttpRequest = serde_json::from_slice(input).map_err(|_| SafeError::invalid())?;
    if request.protocol != PROTOCOL
        || !matches!(request.method.as_str(), "POST" | "GET")
        || !(1..=MAX_TIMEOUT_MS).contains(&request.timeout_ms)
        || !(1..=MAX_RESPONSE_BYTES).contains(&request.max_response_bytes)
        || request.url.len() > 8192
        || request.headers.len() > 256
        || request
            .headers
            .iter()
            .map(|(name, value)| name.len() + value.len())
            .sum::<usize>()
            > MAX_HEADER_BYTES
        || request.headers.iter().any(|(name, value)| {
            name.is_empty()
                || !name.bytes().all(|c| {
                    c.is_ascii_alphanumeric() || b"!#$%&'*+-.^_\x60|~".contains(&c)
                })
                || value.bytes().any(|c| c == b'\r' || c == b'\n' || c == 0)
        })
        || ParsedUrl::parse(&request.url).is_err()
    {
        return Err(SafeError::invalid());
    }
    Ok(request)
}

fn safe_http_error(error: ClientError) -> SafeError {
    match error {
        ClientError::DeadlineExceeded => SafeError::new("timeout", "HTTP request deadline exceeded"),
        ClientError::Cancelled => SafeError::new("cancelled", "HTTP request cancelled"),
        ClientError::HttpError(HttpError::BodyTooLarge | HttpError::BodyTooLargeDetailed { .. }) => {
            SafeError::new("response_too_large", "HTTP response exceeds limit")
        }
        ClientError::DnsError(_) | ClientError::ConnectError(_) | ClientError::TlsError(_) => {
            SafeError::new("connect", "HTTP connection or TLS verification failed")
        }
        _ => SafeError::new("http", "HTTP exchange failed"),
    }
}

async fn exchange(request: HttpRequest) -> Result<HttpResponse, SafeError> {
    let cx = Cx::current()
        .ok_or_else(|| SafeError::new("runtime", "HTTP runtime context is unavailable"))?;
    let mut terminate = signal(SignalKind::terminate())
        .map_err(|_| SafeError::new("runtime", "HTTP runtime signal setup failed"))?;
    let mut interrupt = signal(SignalKind::interrupt())
        .map_err(|_| SafeError::new("runtime", "HTTP runtime signal setup failed"))?;
    let timeout = Duration::from_millis(request.timeout_ms);
    let client = Client::builder()
        .request_timeout(timeout)
        .max_body_size(request.max_response_bytes)
        .max_connections_per_host(1)
        .max_total_connections(1)
        .no_redirects()
        .no_retries()
        .user_agent(USER_AGENT)
        .build();
    let method = if request.method == "POST" {
        Method::Post
    } else {
        Method::Get
    };
    // The bridge carries UTF-8 JSON, not compressed wire bytes. Let the native
    // codec determine body framing and the URL determine Host.
    let mut headers: Vec<_> = request
        .headers
        .into_iter()
        .filter(|(name, _)| {
            !["accept-encoding", "content-length", "transfer-encoding", "host", "user-agent"]
                .iter()
                .any(|blocked| name.eq_ignore_ascii_case(blocked))
        })
        .collect();
    headers.push(("Accept-Encoding".to_owned(), "identity".to_owned()));
    let mut response = std::pin::pin!(client.request_with_timeout(
        &cx,
        method,
        &request.url,
        headers,
        request.body.into_bytes(),
        timeout,
    ));
    let mut terminated = std::pin::pin!(terminate.recv());
    let mut interrupted = std::pin::pin!(interrupt.recv());
    let mut stopping = false;
    let response = poll_fn(|task| {
        if !stopping
            && (terminated.as_mut().poll(task).is_ready()
                || interrupted.as_mut().poll(task).is_ready())
        {
            stopping = true;
            cx.cancel_with(CancelKind::User, Some("HTTP helper termination requested"));
        }
        response.as_mut().poll(task)
    })
    .await
    .map_err(safe_http_error)?;
    if response.body.len() > request.max_response_bytes {
        return Err(SafeError::new("response_too_large", "HTTP response exceeds limit"));
    }
    if response.headers.iter().any(|(name, value)| {
        name.eq_ignore_ascii_case("content-encoding")
            && !value.trim().eq_ignore_ascii_case("identity")
    }) {
        return Err(SafeError::new(
            "response_encoding",
            "HTTP response must use identity encoding",
        ));
    }
    let body = String::from_utf8(response.body)
        .map_err(|_| SafeError::new("response_encoding", "HTTP response is not UTF-8"))?;
    Ok(HttpResponse {
        protocol: PROTOCOL,
        status: response.status,
        headers: response.headers,
        body,
    })
}

fn run_http() -> Result<HttpResponse, SafeError> {
    let mut input = Vec::new();
    io::stdin()
        .lock()
        .take((MAX_INPUT_BYTES + 1) as u64)
        .read_to_end(&mut input)
        .map_err(|_| SafeError::new("input", "Could not read HTTP transport input"))?;
    let request = parse_request(&input)?;
    let runtime = RuntimeBuilder::current_thread()
        .build()
        .map_err(|_| SafeError::new("runtime", "Could not initialize HTTP runtime"))?;
    let result = runtime.block_on(exchange(request));
    let report = runtime.shutdown_drained(Duration::from_secs(1));
    if report.outcome != RootDrainOutcome::Quiescent {
        return Err(SafeError::new("shutdown", "HTTP runtime did not drain"));
    }
    result
}

fn main() -> ExitCode {
    // Third-party panic messages can contain request data. Only a fixed
    // diagnostic may reach stderr; ordinary errors use the JSON protocol.
    std::panic::set_hook(Box::new(|_| eprintln!("mdwb-runtime: internal failure")));
    let mut args = std::env::args().skip(1);
    let result = if args.next().as_deref() == Some("http") && args.next().is_none() {
        run_http()
    } else {
        Err(SafeError::new("usage", "Expected mdwb-runtime http"))
    };
    let mut output = io::stdout().lock();
    let (written, code) = match result {
        Ok(response) => (serde_json::to_writer(&mut output, &response), ExitCode::SUCCESS),
        Err(error) => (
            serde_json::to_writer(&mut output, &ErrorResponse { protocol: PROTOCOL, error }),
            ExitCode::from(2),
        ),
    };
    if written.is_err() || output.write_all(b"\n").is_err() || output.flush().is_err() {
        return ExitCode::from(2);
    }
    code
}

#[cfg(test)]
mod tests {
    use super::*;

    fn valid_request() -> serde_json::Value {
        serde_json::json!({
            "protocol": PROTOCOL,
            "method": "POST",
            "url": "https://api.example.test/v1",
            "headers": [["Authorization", "Bearer private-test-token"]],
            "body": "{\"content\":\"private-test-body\"}",
            "timeout_ms": 1000,
            "max_response_bytes": 4096,
        })
    }

    #[test]
    fn rejects_invalid_limits_and_protocol_before_io() {
        for (key, value) in [
            ("timeout_ms", serde_json::json!(0)),
            ("timeout_ms", serde_json::json!(MAX_TIMEOUT_MS + 1)),
            ("max_response_bytes", serde_json::json!(0)),
            ("max_response_bytes", serde_json::json!(MAX_RESPONSE_BYTES + 1)),
            ("protocol", serde_json::json!("mdwb.http.v2")),
            ("method", serde_json::json!("CONNECT")),
            ("url", serde_json::json!("file:///etc/passwd")),
            ("url", serde_json::json!("https://user:secret@example.test/")),
            ("headers", serde_json::json!([["X-Test", "ok\r\nInjected: yes"]])),
        ] {
            let mut request = valid_request();
            request[key] = value;
            let result = parse_request(&serde_json::to_vec(&request).unwrap());
            assert!(result.is_err(), "accepted invalid {key}");
        }
        assert!(parse_request(&serde_json::to_vec(&valid_request()).unwrap()).is_ok());
    }

    #[test]
    fn errors_never_echo_secrets() {
        let error = safe_http_error(ClientError::InvalidUrl("private-test-token".to_owned()));
        let json = serde_json::to_string(&error).unwrap();
        assert!(!json.contains("private-test-token"));
        assert!(!json.contains("private-test-body"));
        assert_eq!(error.code, "http");
    }
}
