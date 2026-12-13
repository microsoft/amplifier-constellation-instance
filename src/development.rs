//! Owner setup for development tools. Execution environments remain independent.
use crate::{
    auth,
    config::write_private,
    error::{ApiError, ApiResult},
    state::{AppState, now_ms},
    tool_connections::Connection,
};
use axum::{Json, extract::State, http::HeaderMap};
use rusqlite::{OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::BTreeMap, process::Stdio, sync::Arc, time::Duration};
use tokio::io::AsyncReadExt;

pub const ENDPOINT: &str = "https://api.githubcopilot.com/mcp/";
pub const TOOLS: &str = "get_me,get_file_contents,list_branches,list_commits,get_commit,search_code,search_pull_requests,pull_request_read,create_branch,push_files,create_pull_request";
const MODERN_PROTOCOL_VERSION: &str = "2026-07-28";
const LEGACY_INITIALIZE_VERSION: &str = "2025-11-25";
const CLIENT_NAME: &str = "constellation-development-setup";
const CLIENT_VERSION: &str = "1";
const REQUIRED_TOOLS: [&str; 5] = [
    "get_me",
    "get_file_contents",
    "create_branch",
    "push_files",
    "create_pull_request",
];

#[derive(Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Connect {
    pub expected_revision: u64,
    /// Explicitly authorize this installation's local ACP attach clients.
    #[serde(default)]
    pub enable_local_clients: bool,
    /// Omit to use the owner's already signed-in GitHub CLI account.
    #[serde(default)]
    pub credential: Option<String>,
}
#[derive(Deserialize, schemars::JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Disconnect {
    pub expected_revision: u64,
}

fn github(state: &AppState) -> Option<Connection> {
    state
        .instance_config()
        .tool_connections
        .into_iter()
        .find(|c| c.url == ENDPOINT)
}
fn local_access(state: &AppState) -> bool {
    let Ok(token) = crate::acp::read_token_file(&state.home.join("secrets/acp-token")) else {
        return false;
    };
    let mut headers = HeaderMap::new();
    let Ok(value) = format!("Bearer {token}").parse() else {
        return false;
    };
    headers.insert("authorization", value);
    auth::explicit_scope(state, &headers, "tools:use")
        && auth::check(state, &headers, "acp", false).is_ok()
}

pub fn summary(state: &AppState) -> ApiResult<Value> {
    let configured = github(state).is_some();
    let stored = state.get_record("development", "github")?;
    let verification = stored
        .filter(|v| {
            github(state).is_some_and(|c| {
                c.header_secrets.get("Authorization").is_some_and(|s| {
                    state
                        .read_secret(s)
                        .is_ok_and(|secret| v["credential_digest"] == auth::digest(&secret))
                })
            })
        })
        .map(|mut v| {
            v.as_object_mut().unwrap().remove("credential_digest");
            v
        });
    let native = crate::native_config::installation(state)
        .ok()
        .and_then(|(_, home)| {
            std::fs::read(home.join("runtime.json"))
                .ok()
                .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
        });
    let environment = if let Some(c) = native {
        json!({"kind":"native_isolated_workspace","build_verified":false,"network":c.get("command_network").and_then(Value::as_str).unwrap_or("isolated"), "command_seconds":c["limits"]["command_seconds"],
            "message":"Local files and isolated commands are available. Repository checkout, dependency installation, and a project build have not been verified."})
    } else {
        json!({"kind":"external_acp_backend","build_verified":false,"message":"Execution is provided by the connected agent. A project build has not been verified."})
    };
    Ok(
        json!({"config_revision":state.config.read().unwrap().revision,"github":{"configured":configured,"verification":verification,
        "local_clients_enabled":local_access(state),"credential_boundary":"GitHub access follows the connected credential. Tool selection does not restrict repositories."},
        "environment":environment,"ready_to_develop":false}),
    )
}
pub async fn status(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> ApiResult<Json<Value>> {
    auth::check(&state, &headers, "admin", false)?;
    Ok(Json(summary(&state)?))
}

async fn host_credential() -> ApiResult<String> {
    // No shell, no model-selected executable, no inherited token overrides, and
    // no credential in process arguments or errors. The owner opts in explicitly.
    let mut cmd = tokio::process::Command::new(if cfg!(windows) { "gh.exe" } else { "gh" });
    crate::platform::no_console_window(cmd.as_std_mut());
    cmd.args(["auth", "token", "--hostname", "github.com"])
        .env_clear()
        .env("GH_PROMPT_DISABLED", "1")
        .env("GH_HOST", "github.com")
        .current_dir(std::env::temp_dir())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    for key in [
        "HOME",
        "USERPROFILE",
        "PATH",
        "XDG_CONFIG_HOME",
        "SYSTEMROOT",
        "LOCALAPPDATA",
        "DBUS_SESSION_BUS_ADDRESS",
    ] {
        if let Ok(v) = std::env::var(key) {
            cmd.env(key, v);
        }
    }
    let error = || {
        ApiError::bad(
            "Sign in to GitHub on this computer with gh auth login, or use a GitHub token in the private field.",
        )
    };
    let mut child = cmd.spawn().map_err(|_| error())?;
    let mut output = child.stdout.take().unwrap().take(8193);
    let result = tokio::time::timeout(Duration::from_secs(15), async {
        let mut bytes = Vec::new();
        output.read_to_end(&mut bytes).await?;
        let status = child.wait().await?;
        Ok::<_, std::io::Error>((status.success(), bytes))
    })
    .await
    .map_err(|_| error())?
    .map_err(|_| error())?;
    if !result.0 || result.1.len() > 8192 {
        return Err(error());
    }
    String::from_utf8(result.1).map_err(|_| error())
}

#[derive(Serialize, Deserialize)]
struct Verified {
    checked_at: i64,
    tool_names: Vec<String>,
}

fn modern_meta() -> Value {
    json!({
        "io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
        "io.modelcontextprotocol/clientCapabilities": {}
    })
}

async fn read_bounded(mut r: reqwest::Response) -> ApiResult<Vec<u8>> {
    let mut bytes = Vec::new();
    while let Some(chunk) = r
        .chunk()
        .await
        .map_err(|_| ApiError::bad("GitHub check was interrupted"))?
    {
        if bytes.len() + chunk.len() > 1024 * 1024 {
            return Err(ApiError::bad("GitHub returned an oversized response"));
        }
        bytes.extend_from_slice(&chunk);
    }
    Ok(bytes)
}

fn parse_rpc_message(body: &Value, bytes: Vec<u8>) -> ApiResult<Value> {
    let raw = String::from_utf8(bytes).map_err(|_| ApiError::bad("Invalid GitHub response"))?;
    serde_json::from_str::<Value>(&raw)
        .ok()
        .or_else(|| {
            raw.lines()
                .filter_map(|l| l.strip_prefix("data:"))
                .filter_map(|l| serde_json::from_str::<Value>(l.trim()).ok())
                .find(|v| v["id"] == body["id"])
        })
        .ok_or_else(|| ApiError::bad("Invalid GitHub tool response"))
}

/// Verify the actual tool endpoint, without writing to GitHub. Never return a
/// remote error body: it can contain a credential or organization sign-in data.
async fn verify(authorization: &str) -> ApiResult<Verified> {
    verify_endpoint(ENDPOINT, authorization).await
}

async fn verify_endpoint(endpoint: &str, authorization: &str) -> ApiResult<Verified> {
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(20))
        .build()
        .map_err(|_| ApiError::bad("Unable to check GitHub"))?;
    let mut base_headers = reqwest::header::HeaderMap::new();
    base_headers.insert(
        "authorization",
        authorization
            .parse()
            .map_err(|_| ApiError::bad("Invalid GitHub credential"))?,
    );
    base_headers.insert("x-mcp-tools", TOOLS.parse().unwrap());
    base_headers.insert(
        "accept",
        "application/json, text/event-stream".parse().unwrap(),
    );

    async fn rpc_legacy(
        client: &reqwest::Client,
        endpoint: &str,
        headers: &mut reqwest::header::HeaderMap,
        body: Value,
    ) -> ApiResult<Value> {
        let r = client
            .post(endpoint)
            .headers(headers.clone())
            .json(&body)
            .send()
            .await
            .map_err(|_| {
                ApiError::bad("GitHub could not be reached. Check the connection and try again.")
            })?;
        if !r.status().is_success() {
            return Err(ApiError::bad(
                "GitHub did not accept this connection. Check account access and organization authorization, then reconnect.",
            ));
        }
        if let Some(id) = r.headers().get("mcp-session-id") {
            headers.insert("mcp-session-id", id.clone());
        }
        let bytes = read_bounded(r).await?;
        if body.get("id").is_none() {
            return Ok(Value::Null);
        }
        let value = parse_rpc_message(&body, bytes)?;
        if value.get("error").is_some() || value["result"]["isError"] == true {
            return Err(ApiError::bad(
                "GitHub tools could not verify this account. Reconnect after checking access.",
            ));
        }
        Ok(value["result"].clone())
    }

    async fn rpc_modern(
        client: &reqwest::Client,
        endpoint: &str,
        base_headers: &reqwest::header::HeaderMap,
        method: &str,
        name: Option<&str>,
        body: Value,
    ) -> ApiResult<Value> {
        let mut headers = base_headers.clone();
        headers.insert(
            "mcp-protocol-version",
            MODERN_PROTOCOL_VERSION.parse().unwrap(),
        );
        headers.insert(
            "mcp-method",
            method
                .parse()
                .map_err(|_| ApiError::bad("Invalid tool protocol"))?,
        );
        if let Some(name) = name {
            headers.insert(
                "mcp-name",
                name.parse()
                    .map_err(|_| ApiError::bad("Invalid tool protocol"))?,
            );
        }
        let r = client
            .post(endpoint)
            .headers(headers)
            .json(&body)
            .send()
            .await
            .map_err(|_| {
                ApiError::bad("GitHub could not be reached. Check the connection and try again.")
            })?;
        if !r.status().is_success() {
            return Err(ApiError::bad(
                "GitHub did not accept this connection. Check account access and organization authorization, then reconnect.",
            ));
        }
        let bytes = read_bounded(r).await?;
        let value = parse_rpc_message(&body, bytes)?;
        if value.get("error").is_some()
            || value["result"]["isError"] == true
            || value["result"]
                .get("resultType")
                .and_then(Value::as_str)
                .is_some_and(|t| t != "complete")
        {
            return Err(ApiError::bad(
                "GitHub tools could not verify this account. Reconnect after checking access.",
            ));
        }
        Ok(value["result"].clone())
    }

    // Probe MCP 2026-07-28 stateless discovery first; fall back cleanly on legacy servers.
    let discover_body = json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "server/discover",
        "params": {"_meta": modern_meta()}
    });
    let mut probe_headers = base_headers.clone();
    probe_headers.insert(
        "mcp-protocol-version",
        MODERN_PROTOCOL_VERSION.parse().unwrap(),
    );
    probe_headers.insert("mcp-method", "server/discover".parse().unwrap());
    let probe_response = client
        .post(endpoint)
        .headers(probe_headers)
        .json(&discover_body)
        .send()
        .await
        .map_err(|_| {
            ApiError::bad("GitHub could not be reached. Check the connection and try again.")
        })?;
    let use_modern = match probe_response.status() {
        status if status.is_success() => {
            let bytes = read_bounded(probe_response).await?;
            match parse_rpc_message(&discover_body, bytes) {
                Ok(value) if value.get("error").is_none() => value["result"]["supportedVersions"]
                    .as_array()
                    .is_some_and(|versions| {
                        versions
                            .iter()
                            .any(|v| v.as_str() == Some(MODERN_PROTOCOL_VERSION))
                    }),
                Ok(_) => false,
                Err(_) => false,
            }
        }
        reqwest::StatusCode::BAD_REQUEST | reqwest::StatusCode::UNPROCESSABLE_ENTITY => false,
        _ => {
            return Err(ApiError::bad(
                "GitHub did not accept this connection. Check account access and organization authorization, then reconnect.",
            ));
        }
    };

    let mut legacy_headers = base_headers.clone();
    let list = if use_modern {
        rpc_modern(
            &client,
            endpoint,
            &base_headers,
            "tools/list",
            None,
            json!({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {"_meta": modern_meta()}
            }),
        )
        .await?
    } else {
        let init = rpc_legacy(
            &client,
            endpoint,
            &mut legacy_headers,
            json!({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": LEGACY_INITIALIZE_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION}
                }
            }),
        )
        .await?;
        if let Some(v) = init["protocolVersion"].as_str() {
            legacy_headers.insert(
                "mcp-protocol-version",
                v.parse()
                    .map_err(|_| ApiError::bad("Invalid tool protocol"))?,
            );
        }
        rpc_legacy(
            &client,
            endpoint,
            &mut legacy_headers,
            json!({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
        )
        .await?;
        rpc_legacy(
            &client,
            endpoint,
            &mut legacy_headers,
            json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        )
        .await?
    };

    let names: Vec<String> = list["tools"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|t| t["name"].as_str().map(str::to_owned))
        .collect();
    if !REQUIRED_TOOLS.iter().all(|n| names.iter().any(|x| x == n)) {
        return Err(ApiError::bad(
            "GitHub did not offer the repository and pull-request tools needed for development.",
        ));
    }

    if use_modern {
        rpc_modern(
            &client,
            endpoint,
            &base_headers,
            "tools/call",
            Some("get_me"),
            json!({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_me", "arguments": {}, "_meta": modern_meta()}
            }),
        )
        .await?;
    } else {
        rpc_legacy(
            &client,
            endpoint,
            &mut legacy_headers,
            json!({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_me", "arguments": {}}}),
        )
        .await?;
    }

    Ok(Verified {
        checked_at: now_ms(),
        tool_names: names,
    })
}

/// Add tools to the explicit local attach credential, preserving its identity,
/// audience grants, expiry, and remote client credentials. Never modify admin.
pub fn enable_local(state: &AppState) -> ApiResult<()> {
    let path = state.home.join("secrets/acp-token");
    if path.symlink_metadata().is_ok() {
        let token = crate::acp::read_token_file(&path).map_err(|_| {
            ApiError::bad("The local agent credential needs repair before enabling tools")
        })?;
        let db = state.db.lock().unwrap();
        let raw: Option<String> = db
            .query_row(
                "SELECT scopes FROM tokens WHERE hash=?1 AND expires_at>?2",
                params![auth::digest(&token), now_ms()],
                |r| r.get(0),
            )
            .optional()?;
        let mut scopes: Vec<String> =
            raw.and_then(|s| serde_json::from_str(&s).ok())
                .ok_or_else(|| {
                    ApiError::bad("The local agent credential expired; reconnect the local client")
                })?;
        if !scopes.iter().any(|s| s == "acp") || scopes.iter().any(|s| s == "admin") {
            return Err(ApiError::bad(
                "Use a scoped ACP credential for local agent tools",
            ));
        }
        if scopes.iter().any(|s| s.starts_with("tools:bound:")) {
            return Err(ApiError::bad(
                "A single-server credential cannot be widened to general development tools",
            ));
        }
        if !scopes.iter().any(|s| s == "tools:use") {
            scopes.push("tools:use".into());
            db.execute(
                "UPDATE tokens SET scopes=?1 WHERE hash=?2",
                params![
                    serde_json::to_string(&scopes).unwrap(),
                    auth::digest(&token)
                ],
            )?;
        }
    } else {
        let v = auth::issue_token(
            state,
            "Local development tools",
            &["acp".into(), "context:owner".into(), "tools:use".into()],
            366 * 86400,
        )?;
        if let Err(e) = write_private(&path, v["token"].as_str().unwrap().as_bytes()) {
            state.db.lock().unwrap().execute(
                "DELETE FROM tokens WHERE id=?1",
                [v["id"].as_str().unwrap()],
            )?;
            return Err(e.into());
        }
    }
    Ok(())
}

pub fn install(state: &AppState, expected: u64, authorization: &str, actor: &str) -> ApiResult<()> {
    let mut doc = state.config.read().unwrap().clone();
    if expected != doc.revision {
        return Err(ApiError::conflict(json!({"revision":doc.revision})));
    }
    let suffix = uuid::Uuid::new_v4();
    let auth_name = format!("development-github-auth-{suffix}");
    let tools_name = format!("development-github-tools-{suffix}");
    let name = github(state)
        .map(|c| c.name)
        .unwrap_or_else(|| "project-github".into());
    // Keep unrelated connections, including project/world tools.
    doc.config.tool_connections.retain(|c| c.url != ENDPOINT);
    doc.config.tool_connections.push(Connection {
        optional: false,
        name,
        url: ENDPOINT.into(),
        header_secrets: BTreeMap::from([
            ("Authorization".into(), auth_name.clone()),
            ("X-MCP-Tools".into(), tools_name.clone()),
        ]),
    });
    doc.config
        .validate()
        .map_err(|e| ApiError::bad(e.to_string()))?;
    write_private(
        &state.home.join("secrets").join(&auth_name),
        authorization.as_bytes(),
    )?;
    if let Err(e) = write_private(
        &state.home.join("secrets").join(&tools_name),
        TOOLS.as_bytes(),
    ) {
        let _ = std::fs::remove_file(state.home.join("secrets").join(&auth_name));
        return Err(e.into());
    }
    if let Err(e) = crate::server::replace_config(state, expected, doc.config, actor) {
        let _ = std::fs::remove_file(state.home.join("secrets").join(auth_name));
        let _ = std::fs::remove_file(state.home.join("secrets").join(tools_name));
        return Err(e);
    }
    Ok(())
}

pub async fn connect(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<Connect>,
) -> ApiResult<Json<Value>> {
    let actor = auth::check(&state, &headers, "admin", true)?.actor;
    if state.config.read().unwrap().revision != body.expected_revision {
        return Err(ApiError::conflict(
            json!({"reason":"configuration_changed"}),
        ));
    }
    let credential = match body.credential {
        Some(s) => s,
        None => host_credential().await?,
    };
    let credential = credential.trim();
    if credential.is_empty() || credential.len() > 8192 || credential.contains(['\r', '\n', '\0']) {
        return Err(ApiError::bad("Enter a valid GitHub token"));
    }
    let authorization = format!("Bearer {credential}");
    let verified = verify(&authorization).await?;
    install(&state, body.expected_revision, &authorization, &actor)?;
    let mut receipt = serde_json::to_value(verified).unwrap();
    receipt["credential_digest"] = json!(auth::digest(&authorization));
    state.set_record("development", "github", receipt)?;
    let local_error = if body.enable_local_clients {
        enable_local(&state).err().map(|e| e.1)
    } else {
        None
    };
    state.event(
        "development.github_connected",
        json!({"actor":actor,"local_clients_enabled":local_access(&state)}),
    )?;
    let mut result = summary(&state)?;
    result["local_clients_error"] = json!(local_error);
    Ok(Json(result))
}
pub async fn check(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> ApiResult<Json<Value>> {
    auth::check(&state, &headers, "admin", true)?;
    let c = github(&state).ok_or_else(|| ApiError::bad("Connect GitHub first"))?;
    let secret = c
        .header_secrets
        .get("Authorization")
        .ok_or_else(|| ApiError::bad("Reconnect GitHub to restore its credential"))?;
    let authorization = state
        .read_secret(secret)
        .map_err(|_| ApiError::bad("Reconnect GitHub to restore its credential"))?;
    let verified = verify(&authorization).await;
    match verified {
        Ok(v) => {
            let mut receipt = serde_json::to_value(v).unwrap();
            receipt["credential_digest"] = json!(auth::digest(&authorization));
            state.set_record("development", "github", receipt)?;
        }
        Err(e) => {
            state.set_record("development", "github", Value::Null)?;
            return Err(e);
        }
    }
    Ok(Json(summary(&state)?))
}
pub async fn disconnect(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<Disconnect>,
) -> ApiResult<Json<Value>> {
    let actor = auth::check(&state, &headers, "admin", true)?.actor;
    let mut doc = state.config.read().unwrap().clone();
    doc.config.tool_connections.retain(|c| c.url != ENDPOINT);
    crate::server::replace_config(&state, body.expected_revision, doc.config, &actor)?;
    state.set_record("development", "github", Value::Null)?;
    Ok(Json(summary(&state)?))
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        Router,
        http::{HeaderMap, StatusCode},
        response::{IntoResponse, Response},
        routing::post,
    };
    use std::sync::Mutex;

    fn tool_list_payload() -> Value {
        json!(
            REQUIRED_TOOLS
                .iter()
                .map(|name| json!({"name": name}))
                .collect::<Vec<_>>()
        )
    }

    #[derive(Clone, Copy)]
    enum MockMode {
        ModernJson,
        ModernSse,
        LegacyRejectDiscoverHttp400,
        LegacyRejectDiscoverMethodNotFound,
        LegacyDiscoverNo2026,
        Unauthorized,
    }

    #[derive(Clone)]
    struct MockServer {
        mode: MockMode,
        seen: Arc<Mutex<Vec<String>>>,
    }

    async fn mock_mcp(
        State(server): State<MockServer>,
        headers: HeaderMap,
        Json(body): Json<Value>,
    ) -> Response {
        let method = body["method"].as_str().unwrap_or_default().to_owned();
        let proto = headers
            .get("mcp-protocol-version")
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned);
        let mcp_method = headers
            .get("mcp-method")
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned);
        let mcp_name = headers
            .get("mcp-name")
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned);
        let session_id = headers
            .get("mcp-session-id")
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned);
        server.seen.lock().unwrap().push(method.clone());

        if matches!(server.mode, MockMode::Unauthorized) {
            return StatusCode::UNAUTHORIZED.into_response();
        }

        match server.mode {
            MockMode::ModernJson | MockMode::ModernSse => {
                assert_eq!(proto.as_deref(), Some(MODERN_PROTOCOL_VERSION));
                assert_eq!(mcp_method.as_deref(), Some(method.as_str()));
                assert_eq!(
                    body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"],
                    MODERN_PROTOCOL_VERSION
                );
                assert_eq!(
                    body["params"]["_meta"]["io.modelcontextprotocol/clientInfo"]["name"],
                    CLIENT_NAME
                );
                assert!(
                    body["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
                        .is_object()
                );
                let result = match method.as_str() {
                    "server/discover" => json!({
                        "resultType": "complete",
                        "supportedVersions": ["2025-11-25", "2026-07-28"],
                        "capabilities": {"tools": {"listChanged": false}}
                    }),
                    "tools/list" => json!({
                        "resultType": "complete",
                        "tools": tool_list_payload()
                    }),
                    "tools/call" => {
                        assert_eq!(mcp_name.as_deref(), Some("get_me"));
                        assert_eq!(body["params"]["name"], "get_me");
                        json!({
                            "resultType": "complete",
                            "content": [{"type": "text", "text": "{\"login\":\"octocat\"}"}],
                            "isError": false
                        })
                    }
                    other => panic!("unexpected method in modern mode: {other}"),
                };
                let envelope = json!({"jsonrpc": "2.0", "id": body["id"], "result": result});
                if matches!(server.mode, MockMode::ModernSse) {
                    (
                        StatusCode::OK,
                        [("content-type", "text/event-stream")],
                        format!("data: {envelope}\n\n"),
                    )
                        .into_response()
                } else {
                    Json(envelope).into_response()
                }
            }
            MockMode::LegacyRejectDiscoverHttp400
            | MockMode::LegacyRejectDiscoverMethodNotFound
            | MockMode::LegacyDiscoverNo2026 => match method.as_str() {
                "server/discover" => match server.mode {
                    MockMode::LegacyRejectDiscoverHttp400 => {
                        StatusCode::BAD_REQUEST.into_response()
                    }
                    MockMode::LegacyRejectDiscoverMethodNotFound => Json(json!({
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {"code": -32601, "message": "Method not found"}
                    }))
                    .into_response(),
                    MockMode::LegacyDiscoverNo2026 => Json(json!({
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "supportedVersions": ["2025-03-26", "2025-06-18"],
                            "capabilities": {"tools": {}}
                        }
                    }))
                    .into_response(),
                    _ => unreachable!(),
                },
                "initialize" => {
                    assert!(proto.is_none());
                    assert!(mcp_method.is_none());
                    assert!(mcp_name.is_none());
                    (
                        StatusCode::OK,
                        [("mcp-session-id", "legacy-session-1")],
                        Json(json!({
                            "jsonrpc": "2.0",
                            "id": body["id"],
                            "result": {
                                "protocolVersion": "2025-06-18",
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "legacy-github", "version": "1"}
                            }
                        })),
                    )
                        .into_response()
                }
                "notifications/initialized" => {
                    assert_eq!(proto.as_deref(), Some("2025-06-18"));
                    assert_eq!(session_id.as_deref(), Some("legacy-session-1"));
                    assert!(mcp_method.is_none());
                    StatusCode::ACCEPTED.into_response()
                }
                "tools/list" => {
                    assert_eq!(proto.as_deref(), Some("2025-06-18"));
                    assert_eq!(session_id.as_deref(), Some("legacy-session-1"));
                    assert!(mcp_method.is_none());
                    Json(json!({
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"tools": tool_list_payload()}
                    }))
                    .into_response()
                }
                "tools/call" => {
                    assert_eq!(proto.as_deref(), Some("2025-06-18"));
                    assert_eq!(session_id.as_deref(), Some("legacy-session-1"));
                    assert!(mcp_method.is_none());
                    assert!(mcp_name.is_none());
                    assert_eq!(body["params"]["name"], "get_me");
                    Json(json!({
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "content": [{"type": "text", "text": "{\"login\":\"octocat\"}"}],
                            "isError": false
                        }
                    }))
                    .into_response()
                }
                other => panic!("unexpected method in legacy mode: {other}"),
            },
            MockMode::Unauthorized => unreachable!(),
        }
    }

    async fn spawn_mock(mode: MockMode) -> (String, MockServer, tokio::task::JoinHandle<()>) {
        let server = MockServer {
            mode,
            seen: Arc::new(Mutex::new(Vec::new())),
        };
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/mcp", listener.local_addr().unwrap());
        let router = Router::new()
            .route("/mcp", post(mock_mcp))
            .with_state(server.clone());
        let handle = tokio::spawn(async move {
            axum::serve(listener, router).await.unwrap();
        });
        (url, server, handle)
    }

    #[tokio::test]
    async fn verify_endpoint_uses_stateless_2026_07_28_when_supported() {
        for mode in [MockMode::ModernJson, MockMode::ModernSse] {
            let (url, server, handle) = spawn_mock(mode).await;
            let verified = verify_endpoint(&url, "Bearer test-token").await.unwrap();
            handle.abort();
            assert_eq!(verified.tool_names.len(), REQUIRED_TOOLS.len());
            let methods = server.seen.lock().unwrap().clone();
            assert_eq!(methods, vec!["server/discover", "tools/list", "tools/call"]);
        }
    }

    #[tokio::test]
    async fn verify_endpoint_falls_back_cleanly_to_legacy_handshake() {
        for mode in [
            MockMode::LegacyRejectDiscoverHttp400,
            MockMode::LegacyRejectDiscoverMethodNotFound,
            MockMode::LegacyDiscoverNo2026,
        ] {
            let (url, server, handle) = spawn_mock(mode).await;
            let verified = verify_endpoint(&url, "Bearer test-token").await.unwrap();
            handle.abort();
            assert_eq!(verified.tool_names.len(), REQUIRED_TOOLS.len());
            let methods = server.seen.lock().unwrap().clone();
            assert_eq!(
                methods,
                vec![
                    "server/discover",
                    "initialize",
                    "notifications/initialized",
                    "tools/list",
                    "tools/call"
                ]
            );
        }
    }

    #[tokio::test]
    async fn verify_endpoint_does_not_fallback_on_unauthorized() {
        let (url, server, handle) = spawn_mock(MockMode::Unauthorized).await;
        let result = verify_endpoint(&url, "Bearer bad-token").await;
        handle.abort();
        assert!(result.is_err());
        let methods = server.seen.lock().unwrap().clone();
        assert_eq!(methods, vec!["server/discover"]);
    }
}
