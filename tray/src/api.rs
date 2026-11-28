//! Minimal HTTP/1.1 client for the local Glowbo engine (127.0.0.1 only, so no TLS, no deps).

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

use serde_json::Value;

pub const HOST: &str = "127.0.0.1:8137";

fn request(method: &str, path: &str, body: &str, timeout: Duration) -> Option<String> {
    let addr: SocketAddr = HOST.parse().ok()?;
    let mut s = TcpStream::connect_timeout(&addr, timeout).ok()?;
    s.set_read_timeout(Some(timeout)).ok()?;
    s.set_write_timeout(Some(timeout)).ok()?;
    let req = format!(
        "{method} {path} HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\
         Content-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
        body.len()
    );
    s.write_all(req.as_bytes()).ok()?;
    let mut buf = Vec::new();
    s.read_to_end(&mut buf).ok()?;
    let text = String::from_utf8_lossy(&buf);
    let (head, rest) = text.split_once("\r\n\r\n")?;
    if !head.starts_with("HTTP/1.1 200") {
        return None;
    }
    Some(rest.to_string())
}

/// Full state snapshot, or None when the engine isn't answering.
pub fn state() -> Option<Value> {
    serde_json::from_str(&request("GET", "/api/state", "", Duration::from_secs(3))?).ok()
}

/// The mood catalog as (category, id, name), in the engine's order.
pub fn moods() -> Option<Vec<(String, String, String)>> {
    let v: Value = serde_json::from_str(&request("GET", "/api/moods?lite=1", "", Duration::from_secs(5))?).ok()?;
    let list = v["moods"].as_array()?;
    Some(
        list.iter()
            .filter_map(|m| {
                Some((m["cat"].as_str()?.to_string(), m["id"].as_str()?.to_string(), m["name"].as_str()?.to_string()))
            })
            .collect(),
    )
}

/// Send one command (same JSON as the web UI). Returns false if it didn't go through.
pub fn command(cmd: &Value) -> bool {
    request("POST", "/api/command", &cmd.to_string(), Duration::from_secs(10)).is_some()
}
