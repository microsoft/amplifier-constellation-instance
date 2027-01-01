use agent_instance::{
    acp, auth,
    config::{BackendConfig, ConfigDocument, InstanceConfig, private_dir, write_private},
    state::AppState,
    tool_connections::{self, Connection},
};
use axum::http::HeaderMap;
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::Arc, time::Duration};
use tempfile::TempDir;
use tokio::{sync::mpsc, task::JoinHandle};

struct Fixture {
    dir: TempDir,
    state: Arc<AppState>,
}

#[test]
fn private_token_file_is_bounded_and_never_accepts_shared_or_linked_credentials() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("credential");
    write_private(&path, b"test-scoped-credential\n").unwrap();
    assert_eq!(
        acp::read_token_file(&path).unwrap(),
        "test-scoped-credential"
    );
    assert!(acp::read_token_file(dir.path()).is_err());
    for bytes in [b" \n".to_vec(), b"one\ntwo".to_vec(), vec![b'x'; 8193]] {
        write_private(&path, &bytes).unwrap();
        assert!(acp::read_token_file(&path).is_err());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::{PermissionsExt, symlink};
        write_private(&path, b"test-scoped-credential").unwrap();
        let link = dir.path().join("linked");
        symlink(&path, &link).unwrap();
        assert!(acp::read_token_file(&link).is_err());
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o640)).unwrap();
        assert!(acp::read_token_file(&path).is_err());
    }
}

#[test]
fn explicit_local_enrollment_preserves_launch_identity_without_privileged_fallback() {
    let dir = tempfile::tempdir().unwrap();
    private_dir(&dir.path().join("secrets")).unwrap();
    let scoped = dir.path().join("secrets/acp-token");
    write_private(&dir.path().join("secrets/control-token"), b"management").unwrap();
    assert_eq!(
        acp::attach_credential(dir.path(), None).unwrap(),
        "management"
    );
    write_private(&scoped, b"scoped-acp").unwrap();
    assert_eq!(
        acp::attach_credential(dir.path(), None).unwrap(),
        "scoped-acp"
    );
    assert_eq!(
        acp::attach_credential(dir.path(), Some("explicit".into())).unwrap(),
        "explicit"
    );
    write_private(&scoped, b"").unwrap();
    assert!(acp::attach_credential(dir.path(), None).is_err());
    #[cfg(unix)]
    {
        std::fs::remove_file(&scoped).unwrap();
        std::os::unix::fs::symlink(dir.path().join("missing"), &scoped).unwrap();
        assert!(acp::attach_credential(dir.path(), None).is_err());
    }
}
fn connection() -> Connection {
    Connection {
        optional: false,
        name: "project-tools".into(),
        url: "https://tools.example/mcp".into(),
        header_secrets: BTreeMap::from([("Authorization".into(), "project-auth".into())]),
    }
}
impl Fixture {
    fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        for name in ["work", "profiles", "secrets", "fixture"] {
            private_dir(&dir.path().join(name)).unwrap();
        }
        write_private(
            &dir.path().join("secrets/project-auth"),
            b"Bearer private-mcp-canary",
        )
        .unwrap();
        let mut config = InstanceConfig::blank("Fixture".into(), "owner".into());
        config.setup_complete = true;
        config.enabled = true;
        config.tool_connections = vec![connection()];
        config.backend = Some(BackendConfig {
            command: agent_instance::platform::python().into(),
            args: vec![
                format!(
                    "{}/tests/fixtures/tool_backend.py",
                    env!("CARGO_MANIFEST_DIR")
                ),
                "${AGENT_HOME}/fixture".into(),
            ],
            env: BTreeMap::new(),
            secret_env: BTreeMap::new(),
            working_directory: "${AGENT_HOME}/work".into(),
            allowed_working_roots: vec![],
        });
        config.validate().unwrap();
        write_private(
            &dir.path().join("config.json"),
            &serde_json::to_vec(&ConfigDocument {
                revision: 1,
                config,
            })
            .unwrap(),
        )
        .unwrap();
        let state = Arc::new(AppState::open(dir.path().to_owned()).unwrap());
        Self { dir, state }
    }
    fn token(&self, scopes: &[&str]) -> (HeaderMap, String) {
        let token = auth::issue_token(
            &self.state,
            "fixture",
            &scopes.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
            3600,
        )
        .unwrap();
        let mut headers = HeaderMap::new();
        headers.insert(
            "authorization",
            format!("Bearer {}", token["token"].as_str().unwrap())
                .parse()
                .unwrap(),
        );
        (headers, token["id"].as_str().unwrap().to_owned())
    }
    fn connect(&self, headers: HeaderMap) -> Client {
        let (tx, incoming) = mpsc::channel(16);
        let (outgoing, rx) = mpsc::channel(16);
        let state = self.state.clone();
        let principal = auth::check(&state, &headers, "acp", false).unwrap().actor;
        let task = tokio::spawn(async move {
            acp::relay_authenticated(state, principal, headers, incoming, outgoing).await
        });
        Client {
            tx,
            rx,
            task,
            next: 0,
        }
    }
    fn params(&self, sid: Option<&str>) -> Value {
        let mut p = json!({"cwd":self.dir.path().join("work"),"mcpServers":[]});
        if let Some(sid) = sid {
            p["sessionId"] = json!(sid);
        }
        p
    }
    fn no_leaks(&self) {
        for (table, column) in [("events", "data"), ("records", "value")] {
            let sql = format!("SELECT {column} FROM {table}");
            let db = self.state.db.lock().unwrap();
            let mut query = db.prepare(&sql).unwrap();
            for data in query.query_map([], |r| r.get::<_, String>(0)).unwrap() {
                assert!(!data.unwrap().contains("private-mcp-canary"));
            }
        }
        assert!(
            !serde_json::to_string(&*self.state.config.read().unwrap())
                .unwrap()
                .contains("private-mcp-canary")
        );
    }
}
struct Client {
    tx: mpsc::Sender<Value>,
    rx: mpsc::Receiver<Value>,
    task: JoinHandle<anyhow::Result<()>>,
    next: u64,
}
impl Client {
    async fn request(&mut self, method: &str, params: Value) -> Value {
        self.next += 1;
        self.tx
            .send(json!({"jsonrpc":"2.0","id":self.next,"method":method,"params":params}))
            .await
            .unwrap();
        loop {
            let v = tokio::time::timeout(Duration::from_secs(5), self.rx.recv())
                .await
                .unwrap()
                .unwrap();
            if v["id"] == self.next {
                assert!(!v.to_string().contains("private-mcp-canary"));
                return v;
            }
        }
    }
    async fn init(&mut self) {
        assert!(
            self.request("initialize", json!({"protocolVersion":1}))
                .await
                .get("error")
                .is_none()
        );
    }
    async fn close(self) {
        drop(self.tx);
        assert!(self.task.await.unwrap().is_ok());
    }
    async fn revoked(self) {
        assert!(
            tokio::time::timeout(Duration::from_secs(3), self.task)
                .await
                .unwrap()
                .unwrap()
                .is_err()
        );
    }
}

#[tokio::test]
async fn explicit_scope_injects_on_new_load_resume_without_history_secrets() {
    let f = Fixture::new();
    let (headers, _) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers.clone());
    c.init().await;
    let r = c.request("session/new", f.params(None)).await;
    assert_eq!(
        r["result"]["_meta"]["fixture"],
        json!([{"name":"project-tools","type":"http","url":"https://tools.example/mcp","headers":["Authorization"],"secret_matches":true}])
    );
    let sid = r["result"]["sessionId"].as_str().unwrap().to_owned();
    c.close().await;
    for method in ["session/load", "session/resume"] {
        let mut c = f.connect(headers.clone());
        c.init().await;
        let r = c.request(method, f.params(Some(&sid))).await;
        assert_eq!(r["result"]["_meta"]["fixture"][0]["secret_matches"], true);
        c.close().await;
    }
    f.no_leaks();
}

#[tokio::test]
async fn context_owner_and_admin_do_not_imply_tool_authority_or_load_access() {
    let f = Fixture::new();
    let (tools, _) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(tools);
    c.init().await;
    let sid = c.request("session/new", f.params(None)).await["result"]["sessionId"]
        .as_str()
        .unwrap()
        .to_owned();
    c.close().await;
    for scopes in [vec!["acp"], vec!["acp", "context:owner"], vec!["admin"]] {
        let (headers, _) = f.token(&scopes);
        let mut c = f.connect(headers);
        c.init().await;
        let r = c.request("session/new", f.params(None)).await;
        assert_eq!(r["result"]["_meta"]["fixture"], json!([]));
        assert_eq!(
            c.request("session/load", f.params(Some(&sid))).await["error"]["code"],
            -32002
        );
        c.close().await;
    }
    f.no_leaks();
}

#[tokio::test]
async fn collisions_unsupported_backends_missing_credentials_and_budgets_fail_closed() {
    let f = Fixture::new();
    let (headers, _) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers.clone());
    c.init().await;
    for entry in [
        json!({"name":"project-tools","type":"http","url":"https://other.example/mcp","headers":[]}),
        json!({"name":"different","type":"http","url":"https://tools.example:443/mcp","headers":[]}),
    ] {
        let mut params = f.params(None);
        params["mcpServers"] = json!([entry]);
        assert!(
            c.request("session/new", params)
                .await
                .get("error")
                .is_some()
        );
    }
    std::fs::remove_file(f.dir.path().join("secrets/project-auth")).unwrap();
    assert!(
        c.request("session/new", f.params(None))
            .await
            .get("error")
            .is_some()
    );
    c.close().await;
    f.state
        .config
        .write()
        .unwrap()
        .config
        .backend
        .as_mut()
        .unwrap()
        .env
        .insert("FIXTURE_HTTP".into(), "no".into());
    let mut c = f.connect(headers);
    c.init().await;
    assert!(
        c.request("session/new", f.params(None))
            .await
            .get("error")
            .is_some()
    );
    c.close().await;
    f.no_leaks();
}

#[tokio::test]
async fn token_expiry_revocation_tool_config_and_secret_changes_end_active_connections() {
    for mutation in ["expiry", "revoke", "config", "replace", "secret"] {
        let f = Fixture::new();
        let (headers, id) = f.token(&["acp", "tools:use"]);
        let mut c = f.connect(headers);
        c.init().await;
        assert!(
            c.request("session/new", f.params(None))
                .await
                .get("error")
                .is_none()
        );
        match mutation {
            "expiry" => {
                f.state
                    .db
                    .lock()
                    .unwrap()
                    .execute("UPDATE tokens SET expires_at=0 WHERE id=?1", [&id])
                    .unwrap();
            }
            "revoke" => {
                f.state
                    .db
                    .lock()
                    .unwrap()
                    .execute("DELETE FROM tokens WHERE id=?1", [&id])
                    .unwrap();
            }
            "config" => f
                .state
                .config
                .write()
                .unwrap()
                .config
                .tool_connections
                .clear(),
            "replace" => {
                f.state.config.write().unwrap().config.tool_connections[0].url =
                    "https://replacement.example/mcp".into()
            }
            "secret" => write_private(
                &f.dir.path().join("secrets/project-auth"),
                b"changed-private-canary",
            )
            .unwrap(),
            _ => unreachable!(),
        }
        c.revoked().await;
        f.no_leaks();
    }
}

#[test]
fn endpoint_and_header_validation_is_bounded() {
    let valid = connection();
    for url in [
        "http://127.0.0.1:8123/mcp",
        "http://[::1]:8123/mcp",
        "https://tools.example/mcp",
    ] {
        let mut c = valid.clone();
        c.url = url.into();
        assert!(tool_connections::validate(&[c]).is_ok());
    }
    for url in [
        "http://localhost/mcp",
        "http://192.0.2.1/mcp",
        "file:///mcp",
        "https://user:password@tools.example/mcp",
        "https://tools.example/mcp?token=x",
        "https://tools.example/mcp#fragment",
    ] {
        let mut c = valid.clone();
        c.url = url.into();
        assert!(tool_connections::validate(&[c]).is_err());
    }
    for header in [
        "Host",
        "Content-Length",
        "MCP-Session-ID",
        "MCP-Protocol-Version",
        "Mcp-Method",
        "mcp-method",
        "Mcp-Name",
        "mcp-name",
        "Mcp-Param-Foo",
        "mcp-param-tenant",
        "MCP-PARAM-REGION",
        "mcp-param-",
        "bad\r\nheader",
    ] {
        let mut c = valid.clone();
        c.header_secrets = BTreeMap::from([(header.into(), "secret".into())]);
        assert!(
            tool_connections::validate(&[c]).is_err(),
            "expected header {header:?} to be rejected"
        );
    }
    let mut duplicate = valid.clone();
    duplicate
        .header_secrets
        .insert("authorization".into(), "different".into());
    assert!(tool_connections::validate(&[duplicate]).is_err());
    assert!(tool_connections::validate(&[valid.clone(), valid.clone()]).is_err());
    let mut reserved = valid;
    reserved
        .header_secrets
        .insert("X-Key".into(), "control-token".into());
    assert!(tool_connections::validate(&[reserved]).is_err());
}

#[tokio::test]
async fn resumed_tool_sessions_keep_revocation_even_when_connections_are_removed() {
    let f = Fixture::new();
    let (headers, id) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers.clone());
    c.init().await;
    let sid = c.request("session/new", f.params(None)).await["result"]["sessionId"]
        .as_str()
        .unwrap()
        .to_owned();
    c.close().await;
    f.state
        .config
        .write()
        .unwrap()
        .config
        .tool_connections
        .clear();
    let mut c = f.connect(headers);
    c.init().await;
    assert_eq!(
        c.request("session/resume", f.params(Some(&sid))).await["result"]["_meta"]["fixture"],
        json!([])
    );
    f.state
        .db
        .lock()
        .unwrap()
        .execute("DELETE FROM tokens WHERE id=?1", [id])
        .unwrap();
    c.revoked().await;
    f.no_leaks();
}

#[tokio::test]
async fn installed_tools_preserve_client_servers_and_reject_unsafe_secret_values() {
    let f = Fixture::new();
    let (headers, _) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers.clone());
    c.init().await;
    let mut params = f.params(None);
    params["mcpServers"] = json!([{"type":"http","name":"client-tools","url":"https://client.example/mcp","headers":[]}]);
    let r = c.request("session/new", params).await;
    assert_eq!(r["result"]["_meta"]["fixture"][0]["name"], "client-tools");
    assert_eq!(r["result"]["_meta"]["fixture"][1]["secret_matches"], true);
    c.close().await;
    for secret in [
        "Bearer secret\r\nInjected: bad".to_string(),
        "x".repeat(8193),
    ] {
        write_private(
            &f.dir.path().join("secrets/project-auth"),
            secret.as_bytes(),
        )
        .unwrap();
        let mut c = f.connect(headers.clone());
        c.init().await;
        let result = c.request("session/new", f.params(None)).await;
        assert!(result.get("error").is_some());
        assert!(!result.to_string().contains("Injected"));
        c.close().await;
    }
    f.no_leaks();
}

#[tokio::test]
async fn optional_connection_metadata_survives_new_and_load_without_weakening_tool_scope() {
    let f = Fixture::new();
    f.state.config.write().unwrap().config.tool_connections[0].optional = true;
    let (headers, _) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers.clone());
    c.init().await;
    let r = c.request("session/new", f.params(None)).await;
    assert_eq!(r["result"]["_meta"]["optional"], json!([true]));
    let sid = r["result"]["sessionId"].as_str().unwrap().to_owned();
    c.close().await;
    let mut c = f.connect(headers);
    c.init().await;
    let r = c.request("session/load", f.params(Some(&sid))).await;
    assert_eq!(r["result"]["_meta"]["optional"], json!([true]));
    c.close().await;
    let (plain, _) = f.token(&["acp"]);
    let mut c = f.connect(plain);
    c.init().await;
    let r = c.request("session/new", f.params(None)).await;
    assert_eq!(r["result"]["_meta"]["optional"], json!([]));
    c.close().await;
    f.no_leaks();
}

fn register_reader(f: &Fixture) {
    f.state
        .config
        .write()
        .unwrap()
        .config
        .tool_connections
        .push(Connection {
            name: "public-reader".into(),
            url: "http://127.0.0.1:45855/mcp".into(),
            optional: true,
            header_secrets: BTreeMap::new(),
        });
}

#[tokio::test]
async fn named_credential_gets_exact_descriptor_and_never_reads_unrelated_secrets() {
    let f = Fixture::new();
    register_reader(&f);
    std::fs::remove_file(f.dir.path().join("secrets/project-auth")).unwrap();
    let (h, _) = f.token(&["acp", "tools:use:public-reader"]);
    let mut c = f.connect(h.clone());
    c.init().await;
    let result = c.request("session/new", f.params(None)).await;
    let sid = result["result"]["sessionId"].as_str().unwrap();
    assert_eq!(
        result["result"]["_meta"]["fixture"],
        json!([{"name":"public-reader","type":"http","url":"http://127.0.0.1:45855/mcp","headers":[],"secret_matches":false}])
    );
    f.state.config.write().unwrap().config.tool_connections[0].name = "changed-unrelated".into();
    assert!(
        c.request("session/prompt", json!({"sessionId":sid,"prompt":[]}))
            .await["error"]
            .is_null()
    );
    c.close().await;
    let (different, _) = f.token(&["acp", "tools:use:public-reader"]);
    let mut foreign = f.connect(different);
    foreign.init().await;
    assert!(foreign.request("session/load", f.params(Some(sid))).await["error"].is_object());
    foreign.close().await;
    for (i, method) in ["session/load", "session/resume"].iter().enumerate() {
        let mut c = f.connect(h.clone());
        c.init().await;
        assert_eq!(
            c.request(method, f.params(Some(sid))).await["result"]["_meta"]["fixture"][0]["name"],
            "public-reader",
            "{i}"
        );
        c.close().await;
    }
    f.no_leaks();
}

#[tokio::test]
async fn named_credential_fails_closed_on_descriptor_change_and_token_loss() {
    for change in ["url", "name", "headers", "remove", "revoke", "expiry"] {
        let f = Fixture::new();
        register_reader(&f);
        let (h, id) = f.token(&["acp", "tools:use:public-reader"]);
        let mut c = f.connect(h);
        c.init().await;
        assert!(c.request("session/new", f.params(None)).await["result"].is_object());
        match change {
            "url" => f.state.config.write().unwrap().config.tool_connections[1]
                .url
                .push_str("/other"),
            "name" => f.state.config.write().unwrap().config.tool_connections[1]
                .name
                .push_str("-other"),
            "headers" => {
                f.state.config.write().unwrap().config.tool_connections[1]
                    .header_secrets
                    .insert("Authorization".into(), "project-auth".into());
            }
            "remove" => {
                f.state
                    .config
                    .write()
                    .unwrap()
                    .config
                    .tool_connections
                    .pop();
            }
            "expiry" => {
                f.state
                    .db
                    .lock()
                    .unwrap()
                    .execute("UPDATE tokens SET expires_at=0 WHERE id=?1", [id])
                    .unwrap();
            }
            _ => {
                f.state
                    .db
                    .lock()
                    .unwrap()
                    .execute("DELETE FROM tokens WHERE id=?1", [id])
                    .unwrap();
            }
        }
        c.revoked().await;
    }
}

#[test]
fn owner_can_issue_only_one_registered_credential_free_descriptor() {
    let f = Fixture::new();
    register_reader(&f);
    for scopes in [
        vec!["acp", "tools:use:project-tools"],
        vec!["acp", "tools:use:missing"],
        vec!["tools:use:public-reader"],
        vec!["admin", "tools:use:public-reader"],
        vec!["acp", "tools:use", "tools:use:public-reader"],
        vec!["acp", "tools:use:public-reader", "context:owner"],
        vec!["acp", "tools:bound:forged"],
    ] {
        assert!(
            auth::issue_token(
                &f.state,
                "invalid",
                &scopes.into_iter().map(str::to_owned).collect::<Vec<_>>(),
                300
            )
            .is_err()
        );
    }
}

#[test]
fn incompatible_pending_or_live_attaches_cannot_race_a_session_authority_change() {
    use tool_connections::{Attachment, Authority};
    let f = Fixture::new();
    let single = Authority::Single("tools:bound:one".into());
    let original = Attachment::reserve(&f.state, "previous", &Authority::None).unwrap();
    assert!(Attachment::reserve(&f.state, "previous", &single).is_err());
    drop(original);
    let reserved = Attachment::reserve(&f.state, "previous", &single).unwrap();
    assert!(Attachment::reserve(&f.state, "previous", &Authority::Full).is_err());
    drop(reserved); // Failed attach must not acquire durable authority.
    assert!(
        f.state
            .get_record("session_tool_access", "previous")
            .unwrap()
            .is_none()
    );
    let adopted = Attachment::reserve(&f.state, "previous", &single).unwrap();
    adopted.commit().unwrap();
    drop(adopted);
    assert!(Attachment::reserve(&f.state, "previous", &Authority::None).is_err());
    assert!(Attachment::reserve(&f.state, "previous", &Authority::Single("other".into())).is_err());
    f.state
        .set_record(
            "session_tool_access",
            "historical",
            json!({"tools_required":true}),
        )
        .unwrap();
    assert!(Attachment::reserve(&f.state, "historical", &single).is_err());
    assert!(Attachment::reserve(&f.state, "historical", &Authority::Full).is_ok());
}

#[test]
fn token_discovery_keeps_legacy_scopes_closed_and_requires_the_exact_named_pair() {
    let api = agent_instance::discovery::openapi();
    let body =
        &api["paths"]["/tokens"]["post"]["requestBody"]["content"]["application/json"]["schema"];
    let scopes = &body["properties"]["scopes"];
    let branches = scopes["oneOf"]
        .as_array()
        .expect("distinct scope alternatives");
    assert_eq!(branches.len(), 2);
    let legacy = branches[0]["items"]["enum"].as_array().unwrap();
    assert!(legacy.contains(&json!("tools:use")));
    assert!(
        !legacy
            .iter()
            .any(|v| v.as_str().unwrap().starts_with("tools:bound:"))
    );
    let named = &branches[1];
    assert_eq!(named["minItems"], 2);
    assert_eq!(named["maxItems"], 2);
    assert_eq!(named["uniqueItems"], true);
    assert_eq!(named["contains"], json!({"const":"acp"}));
    assert_eq!(
        named["items"]["oneOf"],
        json!([
            {"const":"acp"}, {"type":"string","pattern":"^tools:use:[A-Za-z0-9_-]{1,80}$"}
        ])
    );
}

#[tokio::test]
async fn required_loopback_wait_rides_through_brief_sidecar_restart() {
    let probe = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = probe.local_addr().unwrap();
    drop(probe);

    let rebind = tokio::spawn(async move {
        tokio::time::sleep(std::time::Duration::from_millis(250)).await;
        let listener = tokio::net::TcpListener::bind(addr).await.unwrap();
        let _ = tokio::time::timeout(Duration::from_secs(3), listener.accept()).await;
    });

    let connections = vec![Connection {
        name: "workiq".into(),
        url: format!("http://{addr}/mcp"),
        header_secrets: BTreeMap::new(),
        optional: false,
    }];
    let started = tokio::time::Instant::now();
    agent_instance::tool_connections::wait_for_required_loopback_ready(
        &connections,
        std::time::Duration::from_secs(3),
    )
    .await;
    let elapsed = started.elapsed();
    assert!(
        elapsed >= std::time::Duration::from_millis(200),
        "expected wait until sidecar rebound (elapsed={elapsed:?})"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(2),
        "expected prompt resume once sidecar rebound (elapsed={elapsed:?})"
    );
    tokio::time::timeout(Duration::from_secs(3), rebind)
        .await
        .unwrap()
        .unwrap();
}

#[tokio::test]
async fn optional_dns_non_loopback_and_dead_waits_stay_bounded() {
    let probe = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = probe.local_addr().unwrap();
    drop(probe);

    // Optional, DNS-named, and non-loopback endpoints are skipped immediately without waiting.
    let skipped = vec![
        Connection {
            name: "opt".into(),
            url: format!("http://{addr}/mcp"),
            header_secrets: BTreeMap::new(),
            optional: true,
        },
        Connection {
            name: "dns".into(),
            url: "https://tools.example/mcp".into(),
            header_secrets: BTreeMap::new(),
            optional: false,
        },
        Connection {
            name: "remote-ip".into(),
            url: "https://192.0.2.1:9999/mcp".into(),
            header_secrets: BTreeMap::new(),
            optional: false,
        },
    ];
    let started = tokio::time::Instant::now();
    agent_instance::tool_connections::wait_for_required_loopback_ready(
        &skipped,
        std::time::Duration::from_secs(3),
    )
    .await;
    assert!(started.elapsed() < std::time::Duration::from_millis(100));

    // Dead required loopback sidecar respects the caller's budget and does not hang.
    let required = vec![Connection {
        name: "req".into(),
        url: format!("http://{addr}/mcp"),
        header_secrets: BTreeMap::new(),
        optional: false,
    }];
    let started = tokio::time::Instant::now();
    agent_instance::tool_connections::wait_for_required_loopback_ready(
        &required,
        std::time::Duration::from_millis(350),
    )
    .await;
    let elapsed = started.elapsed();
    assert!(elapsed >= std::time::Duration::from_millis(250));
    assert!(elapsed < std::time::Duration::from_secs(2));
}

#[tokio::test]
async fn relay_waits_for_required_loopback_sidecar_and_aborts_immediately_on_revocation() {
    let probe = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = probe.local_addr().unwrap();
    drop(probe);

    let f = Fixture::new();
    f.state.config.write().unwrap().config.tool_connections = vec![Connection {
        name: "local-workiq".into(),
        url: format!("http://{addr}/mcp"),
        header_secrets: BTreeMap::from([("Authorization".into(), "project-auth".into())]),
        optional: false,
    }];

    let (headers, token_id) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers);
    c.init().await;

    // 1. session/new rides cleanly through a delayed (~250ms) loopback sidecar bind,
    //    and a positive-control authorized prompt is forwarded and recorded by the backend.
    let rebind = tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(250)).await;
        let listener = tokio::net::TcpListener::bind(addr).await.unwrap();
        // Accept session/new probe and the positive-control session/prompt probe, then stop.
        for _ in 0..2 {
            let _ = tokio::time::timeout(Duration::from_secs(3), listener.accept()).await;
        }
        drop(listener);
    });

    let started = tokio::time::Instant::now();
    let created = c.request("session/new", f.params(None)).await;
    assert!(
        created.get("error").is_none(),
        "unexpected error: {created}"
    );
    assert!(
        started.elapsed() >= Duration::from_millis(200),
        "session/new should have waited for sidecar rebind"
    );
    let sid = created["result"]["sessionId"].as_str().unwrap().to_owned();

    let allowed = c
        .request(
            "session/prompt",
            json!({
                "sessionId": sid,
                "prompt": [{"type": "text", "text": "authorized-control-prompt"}]
            }),
        )
        .await;
    assert!(
        allowed.get("error").is_none(),
        "unexpected error on control prompt: {allowed}"
    );
    tokio::time::timeout(Duration::from_secs(3), rebind)
        .await
        .unwrap()
        .unwrap();

    let prompt_log_path = f.dir.path().join("fixture/prompts.jsonl");
    let control_log = std::fs::read_to_string(&prompt_log_path)
        .expect("fixture must record forwarded session/prompt requests");
    assert!(
        control_log.contains("authorized-control-prompt"),
        "positive control prompt must be recorded in prompts.jsonl"
    );

    // 2. With the sidecar down again, send session/prompt and revoke the ACP token 150ms into the wait.
    //    The relay must close promptly and NEVER forward the revoked prompt to the backend.
    let prompt_id = c.next + 1;
    c.next = prompt_id;
    c.tx.send(json!({
        "jsonrpc": "2.0",
        "id": prompt_id,
        "method": "session/prompt",
        "params": {
            "sessionId": sid,
            "prompt": [{"type": "text", "text": "revoked-mid-wait-canary"}]
        }
    }))
    .await
    .unwrap();

    tokio::time::sleep(Duration::from_millis(150)).await;
    f.state
        .db
        .lock()
        .unwrap()
        .execute("DELETE FROM tokens WHERE id=?1", [&token_id])
        .unwrap();

    let revoke_started = tokio::time::Instant::now();
    c.revoked().await;
    assert!(
        revoke_started.elapsed() < Duration::from_secs(2),
        "relay should abort promptly upon revocation during sidecar wait"
    );

    // Confirm the backend recorded the control prompt and NEVER received the revoked prompt.
    let final_log = std::fs::read_to_string(&prompt_log_path)
        .expect("prompts.jsonl must exist after control prompt");
    assert!(final_log.contains("authorized-control-prompt"));
    assert!(
        !final_log.contains("revoked-mid-wait-canary"),
        "revoked prompt must not be forwarded to backend during sidecar wait"
    );
}

#[tokio::test]
async fn more_than_eight_tool_connections_and_client_servers_are_supported() {
    let many_conns: Vec<_> = (0..12)
        .map(|n| {
            let mut conn = connection();
            conn.name = format!("server-{n}");
            conn.url = format!("https://tools-{n}.example/mcp");
            conn
        })
        .collect();
    assert!(tool_connections::validate(&many_conns).is_ok());

    let f = Fixture::new();
    let (headers, _) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers);
    c.init().await;
    let mut params = f.params(None);
    params["mcpServers"] = json!(
        (0..10)
            .map(|n| json!({"name":format!("client-{n}"),"command":"fixture","args":[],"env":[]}))
            .collect::<Vec<_>>()
    );
    let r = c.request("session/new", params).await;
    assert!(
        r.get("error").is_none(),
        "expected >8 combined MCP servers to succeed, got: {r}"
    );
    assert_eq!(
        r["result"]["_meta"]["fixture"].as_array().unwrap().len(),
        11
    );
    c.close().await;
    f.no_leaks();
}

#[tokio::test]
async fn aggregate_headers_exceeding_32kib_succeed_while_per_header_over_8kib_is_rejected() {
    let f = Fixture::new();
    let big_valid = "v".repeat(6000);
    // 6 connections * 6000 bytes = 36,000 bytes > 32 KiB aggregate, each <= 8 KiB.
    let mut conns = Vec::new();
    for n in 0..6 {
        let secret_name = format!("conn-secret-{n}");
        write_private(
            &f.dir.path().join("secrets").join(&secret_name),
            big_valid.as_bytes(),
        )
        .unwrap();
        conns.push(tool_connections::Connection {
            name: format!("server-{n}"),
            url: format!("https://tools-{n}.example/mcp"),
            header_secrets: BTreeMap::from([("Authorization".into(), secret_name)]),
            optional: false,
        });
    }
    f.state.config.write().unwrap().config.tool_connections = conns;

    let (headers, _) = f.token(&["acp", "tools:use"]);
    let mut c = f.connect(headers.clone());
    c.init().await;
    let r = c.request("session/new", f.params(None)).await;
    assert!(
        r.get("error").is_none(),
        "expected >32 KiB aggregate headers across connections to succeed, got: {r}"
    );
    assert_eq!(r["result"]["_meta"]["fixture"].as_array().unwrap().len(), 6);
    c.close().await;

    // A single header > 8 KiB must still be rejected.
    write_private(
        &f.dir.path().join("secrets/conn-secret-0"),
        "x".repeat(8193).as_bytes(),
    )
    .unwrap();
    let mut c = f.connect(headers);
    c.init().await;
    let err = c.request("session/new", f.params(None)).await;
    assert!(
        err.get("error").is_some(),
        "expected >8 KiB single header to fail"
    );
    c.close().await;
    f.no_leaks();
}
