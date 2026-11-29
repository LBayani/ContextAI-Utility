use crate::tools;
use regex::Regex;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::windows::process::CommandExt;
use std::path::Path;
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::{LazyLock, Mutex};
use std::time::Duration;

const CREATE_NO_WINDOW: u32 = 0x08000000;
pub const MAX_ACTIVE_TOOLS: usize = 8;

#[derive(Clone)]
struct SkillTool {
    file_path: String,
    func_name: String,
    description: String,
    parameters: Value,
}

struct McpStdioSession {
    child: Child,
    stdin: ChildStdin,
    stdout: BufReader<ChildStdout>,
    next_id: u64,
}

enum McpTransport {
    Stdio(Mutex<McpStdioSession>),
    Http {
        url: String,
        headers: HashMap<String, String>,
    },
}

#[derive(Clone)]
struct McpToolInfo {
    server_name: String,
    original_name: String,
    description: String,
    schema: Value,
}

static SKILL_TOOLS: LazyLock<Mutex<HashMap<String, SkillTool>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));
static MCP_TOOLS: LazyLock<Mutex<HashMap<String, McpToolInfo>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));
static MCP_SESSIONS: LazyLock<Mutex<HashMap<String, McpTransport>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

pub fn compute_sha256(path: &Path) -> Result<String, String> {
    let bytes = fs::read(path).map_err(|e| e.to_string())?;
    let mut hasher = Sha256::new();
    hasher.update(&bytes);
    Ok(format!("{:x}", hasher.finalize()))
}

fn map_py_type(py_type: &str) -> &'static str {
    let t = py_type.trim();
    if t == "int" {
        "integer"
    } else if t == "float" {
        "number"
    } else if t == "bool" {
        "boolean"
    } else if t.starts_with("list") {
        "array"
    } else if t.starts_with("dict") {
        "object"
    } else {
        "string"
    }
}

pub fn load_skill(
    path: &Path,
    confirmed_hashes: &HashMap<String, String>,
) -> (bool, String, Vec<Value>) {
    let resolved = tools::resolve_path(&path.to_string_lossy());
    let Ok(sha) = compute_sha256(&resolved) else {
        return (false, String::new(), Vec::new());
    };
    let key = resolved.to_string_lossy().to_string();
    if confirmed_hashes.get(&key) != Some(&sha) {
        return (false, sha, Vec::new());
    }
    let ext = resolved
        .extension()
        .map(|e| e.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    if ext == "md" {
        return (true, sha, Vec::new());
    }
    let Ok(content) = fs::read_to_string(&resolved) else {
        return (false, sha, Vec::new());
    };

    let stem = resolved
        .file_stem()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| "skill".to_string());

    // Парсим функции верхнего уровня с docstring: def name(args...) -> ...:\n    """doc"""
    let re = Regex::new(
        r#"(?ms)^def\s+([A-Za-z][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*(?:->[^:]+)?:\s*(?:"""(.*?)"""|'''(.*?)''')"#,
    )
    .unwrap();

    let mut schemas = Vec::new();
    if let Ok(mut guard) = SKILL_TOOLS.lock() {
        let prefix = format!("skill_{}_", stem);
        guard.retain(|k, _| !k.starts_with(&prefix));

        for cap in re.captures_iter(&content) {
            let fn_name = cap.get(1).map(|m| m.as_str()).unwrap_or("");
            if fn_name.starts_with('_') || fn_name.is_empty() {
                continue;
            }
            let args_raw = cap.get(2).map(|m| m.as_str()).unwrap_or("");
            let doc = cap
                .get(3)
                .or_else(|| cap.get(4))
                .map(|m| m.as_str().trim())
                .unwrap_or("");
            if doc.is_empty() {
                continue;
            }

            let mut props = serde_json::Map::new();
            let mut required = Vec::new();
            for part in args_raw.split(',') {
                let part = part.trim();
                if part.is_empty() || part.starts_with('*') {
                    continue;
                }
                let (name_type, has_default) = match part.split_once('=') {
                    Some((nt, _)) => (nt.trim(), true),
                    None => (part, false),
                };
                let (pname, ptype) = match name_type.split_once(':') {
                    Some((n, t)) => (n.trim(), map_py_type(t)),
                    None => (name_type.trim(), "string"),
                };
                if !pname.is_empty() {
                    props.insert(pname.to_string(), json!({"type": ptype}));
                    if !has_default {
                        required.push(Value::String(pname.to_string()));
                    }
                }
            }

            let tool_name = format!("skill_{}_{}", stem, fn_name);
            let params = json!({
                "type": "object",
                "properties": Value::Object(props),
                "required": required
            });
            guard.insert(
                tool_name.clone(),
                SkillTool {
                    file_path: key.clone(),
                    func_name: fn_name.to_string(),
                    description: doc.to_string(),
                    parameters: params.clone(),
                },
            );
            schemas.push(json!({
                "name": tool_name,
                "description": doc,
                "parameters": params
            }));
        }
    }

    (true, sha, schemas)
}

pub fn unload_skill(file_name: &str) {
    let stem = Path::new(file_name)
        .file_stem()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| file_name.to_string());
    let prefix = format!("skill_{}_", stem);
    if let Ok(mut guard) = SKILL_TOOLS.lock() {
        guard.retain(|k, _| !k.starts_with(&prefix));
    }
}

pub fn execute_skill(name: &str, arguments: &Value) -> Value {
    let tool = SKILL_TOOLS
        .lock()
        .ok()
        .and_then(|g| g.get(name).cloned());
    let Some(tool) = tool else {
        return json!({"ok": false, "data": format!("Скил-инструмент не найден: {}", name)});
    };

    // Встроенное нативное исполнение математического калькулятора (для мгновенной работы без Python)
    if tool.func_name == "calculate" {
        if let Some(expr) = arguments.get("expression").and_then(|v| v.as_str()) {
            if let Some(res) = eval_simple_math(expr) {
                return json!({"ok": true, "data": res});
            }
        }
    }

    // Запуск произвольного .py скила через python.exe (если установлен)
    let py_script = format!(
        "import importlib.util, json, sys\nspec = importlib.util.spec_from_file_location('s', sys.argv[1])\nm = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(m)\nfn = getattr(m, sys.argv[2])\nargs = json.loads(sys.argv[3])\nres = fn(**args)\nprint(json.dumps({{'ok': True, 'data': res}}, ensure_ascii=False))"
    );
    let args_str = serde_json::to_string(arguments).unwrap_or_else(|_| "{}".to_string());
    for py_cmd in ["python", "py"] {
        if let Ok(out) = Command::new(py_cmd)
            .args(["-c", &py_script, &tool.file_path, &tool.func_name, &args_str])
            .creation_flags(CREATE_NO_WINDOW)
            .output()
        {
            if out.status.success() {
                let text = String::from_utf8_lossy(&out.stdout);
                if let Some(last_line) = text.lines().rev().find(|l| !l.trim().is_empty()) {
                    if let Ok(val) = serde_json::from_str::<Value>(last_line) {
                        return val;
                    }
                }
                return json!({"ok": true, "data": text.trim()});
            } else {
                let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
                return json!({"ok": false, "data": err});
            }
        }
    }

    json!({"ok": false, "data": "Не удалось выполнить Python-скил: интерпретатор Python не найден"})
}

fn eval_simple_math(expr: &str) -> Option<String> {
    let s = expr.replace(' ', "");
    if s.chars()
        .all(|c| c.is_ascii_digit() || matches!(c, '+' | '-' | '*' | '/' | '.'))
    {
        // Простая проверка для базовых выражений
        if let Some((a, b)) = s.split_once('+') {
            return Some((a.parse::<f64>().ok()? + b.parse::<f64>().ok()?).to_string());
        }
        if let Some((a, b)) = s.split_once('*') {
            return Some((a.parse::<f64>().ok()? * b.parse::<f64>().ok()?).to_string());
        }
        if let Some((a, b)) = s.split_once('/') {
            let denom = b.parse::<f64>().ok()?;
            if denom != 0.0 {
                return Some((a.parse::<f64>().ok()? / denom).to_string());
            }
        }
    }
    None
}

fn stdio_rpc(session: &mut McpStdioSession, method: &str, params: Value) -> Result<Value, String> {
    session.next_id += 1;
    let id = session.next_id;
    let req = json!({
        "jsonrpc": "2.0",
        "id": id,
        "method": method,
        "params": params
    });
    let mut line = serde_json::to_string(&req).map_err(|e| e.to_string())?;
    line.push('\n');
    session
        .stdin
        .write_all(line.as_bytes())
        .map_err(|e| e.to_string())?;
    session.stdin.flush().map_err(|e| e.to_string())?;

    let mut buf = String::new();
    for _ in 0..50 {
        buf.clear();
        let n = session
            .stdout
            .read_line(&mut buf)
            .map_err(|e| e.to_string())?;
        if n == 0 {
            return Err("MCP stdio сервер закрыл соединение".to_string());
        }
        let Ok(resp) = serde_json::from_str::<Value>(buf.trim()) else {
            continue;
        };
        if resp.get("id").and_then(|v| v.as_u64()) == Some(id) {
            if let Some(err) = resp.get("error") {
                return Err(err.to_string());
            }
            return Ok(resp.get("result").cloned().unwrap_or(Value::Null));
        }
    }
    Err("Превышено число сообщений при ожидании ответа MCP".to_string())
}

fn http_rpc(
    url: &str,
    headers: &HashMap<String, String>,
    method: &str,
    params: Value,
) -> Result<Value, String> {
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(20))
        .build()
        .map_err(|e| e.to_string())?;
    let mut req = client.post(url).json(&json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params
    }));
    for (k, v) in headers {
        req = req.header(k, v);
    }
    let resp = req.send().map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if let Some(err) = val.get("error") {
        return Err(err.to_string());
    }
    Ok(val.get("result").cloned().unwrap_or(Value::Null))
}

pub fn connect_mcp_server(server_cfg: &Value) -> Value {
    let name = server_cfg
        .get("name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let command = server_cfg
        .get("command")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let url = server_cfg
        .get("url")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let args: Vec<String> = match server_cfg.get("args").and_then(|v| v.as_array()) {
        Some(arr) => {
            if !arr.iter().all(|x| x.is_string()) {
                return json!({"ok": false, "error": "Некорректные параметры MCP-сервера"});
            }
            arr.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()
        }
        None => Vec::new(),
    };

    if name.is_empty()
        || (url.is_empty() && command.is_empty())
        || (!url.is_empty()
            && !url.to_lowercase().starts_with("http://")
            && !url.to_lowercase().starts_with("https://"))
    {
        return json!({"ok": false, "error": "Некорректные параметры MCP-сервера"});
    }

    disconnect_mcp_server(&name);

    let init_params = json!({
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "ContextAI", "version": "2.2.0"}
    });

    if !url.is_empty() {
        let mut headers = HashMap::new();
        if let Some(hobj) = server_cfg.get("headers").and_then(|v| v.as_object()) {
            for (k, v) in hobj {
                if let Some(s) = v.as_str() {
                    headers.insert(k.clone(), s.to_string());
                }
            }
        }
        if let Err(e) = http_rpc(&url, &headers, "initialize", init_params) {
            return json!({"ok": false, "error": e});
        }
        let listed = match http_rpc(&url, &headers, "tools/list", json!({})) {
            Ok(v) => v,
            Err(e) => return json!({"ok": false, "error": e}),
        };
        let count = register_mcp_tools(&name, &listed);
        if let Ok(mut guard) = MCP_SESSIONS.lock() {
            guard.insert(name, McpTransport::Http { url, headers });
        }
        return json!({"ok": true, "tools": count});
    }

    let mut cmd = Command::new(&command);
    cmd.args(&args)
        .creation_flags(CREATE_NO_WINDOW)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    if let Some(env_obj) = server_cfg.get("env").and_then(|v| v.as_object()) {
        for (k, v) in env_obj {
            if let Some(s) = v.as_str() {
                cmd.env(k, s);
            }
        }
    }

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return json!({"ok": false, "error": e.to_string()}),
    };
    let Some(stdin) = child.stdin.take() else {
        let _ = child.kill();
        return json!({"ok": false, "error": "Не удалось открыть stdin MCP"});
    };
    let Some(stdout) = child.stdout.take() else {
        let _ = child.kill();
        return json!({"ok": false, "error": "Не удалось открыть stdout MCP"});
    };

    let mut session = McpStdioSession {
        child,
        stdin,
        stdout: BufReader::new(stdout),
        next_id: 0,
    };

    if let Err(e) = stdio_rpc(&mut session, "initialize", init_params) {
        let _ = session.child.kill();
        return json!({"ok": false, "error": e});
    }
    let _ = session
        .stdin
        .write_all(b"{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}\n");
    let listed = match stdio_rpc(&mut session, "tools/list", json!({})) {
        Ok(v) => v,
        Err(e) => {
            let _ = session.child.kill();
            return json!({"ok": false, "error": e});
        }
    };

    let count = register_mcp_tools(&name, &listed);
    if let Ok(mut guard) = MCP_SESSIONS.lock() {
        guard.insert(name, McpTransport::Stdio(Mutex::new(session)));
    }
    json!({"ok": true, "tools": count})
}

fn register_mcp_tools(server_name: &str, listed: &Value) -> usize {
    let mut count = 0;
    if let Some(tools) = listed.get("tools").and_then(|t| t.as_array()) {
        if let Ok(mut guard) = MCP_TOOLS.lock() {
            for t in tools {
                let Some(orig_name) = t.get("name").and_then(|n| n.as_str()) else {
                    continue;
                };
                let public_name = format!("mcp_{}_{}", server_name, orig_name);
                let desc = t
                    .get("description")
                    .and_then(|d| d.as_str())
                    .unwrap_or("")
                    .to_string();
                let schema = t
                    .get("inputSchema")
                    .or_else(|| t.get("input_schema"))
                    .cloned()
                    .unwrap_or_else(|| json!({"type": "object", "properties": {}}));
                guard.insert(
                    public_name,
                    McpToolInfo {
                        server_name: server_name.to_string(),
                        original_name: orig_name.to_string(),
                        description: desc,
                        schema,
                    },
                );
                count += 1;
            }
        }
    }
    count
}

pub fn disconnect_mcp_server(name: &str) {
    if let Ok(mut t_guard) = MCP_TOOLS.lock() {
        t_guard.retain(|_, info| info.server_name != name);
    }
    if let Ok(mut s_guard) = MCP_SESSIONS.lock() {
        if let Some(McpTransport::Stdio(mutex)) = s_guard.remove(name) {
            if let Ok(mut sess) = mutex.into_inner() {
                let _ = sess.child.kill();
                let _ = sess.child.wait();
            }
        }
    }
}

pub fn shutdown_extensions() {
    let names: Vec<String> = MCP_SESSIONS
        .lock()
        .map(|g| g.keys().cloned().collect())
        .unwrap_or_default();
    for name in names {
        disconnect_mcp_server(&name);
    }
}

pub fn execute_mcp(name: &str, arguments: &Value) -> Value {
    let info = MCP_TOOLS.lock().ok().and_then(|g| g.get(name).cloned());
    let Some(info) = info else {
        return json!({"ok": false, "data": format!("MCP-инструмент не найден: {}", name)});
    };

    let call_params = json!({
        "name": info.original_name,
        "arguments": arguments
    });

    let res = if let Ok(guard) = MCP_SESSIONS.lock() {
        match guard.get(&info.server_name) {
            Some(McpTransport::Stdio(m)) => {
                if let Ok(mut sess) = m.lock() {
                    stdio_rpc(&mut sess, "tools/call", call_params)
                } else {
                    Err("Ошибка блокировки сессии MCP".to_string())
                }
            }
            Some(McpTransport::Http { url, headers }) => {
                http_rpc(url, headers, "tools/call", call_params)
            }
            None => Err("Сессия MCP не активна".to_string()),
        }
    } else {
        Err("Ошибка доступа к сессиям MCP".to_string())
    };

    match res {
        Ok(val) => {
            let is_err = val
                .get("isError")
                .or_else(|| val.get("is_error"))
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let mut texts = Vec::new();
            if let Some(arr) = val.get("content").and_then(|c| c.as_array()) {
                for item in arr {
                    if let Some(t) = item.get("text").and_then(|x| x.as_str()) {
                        texts.push(t.to_string());
                    } else {
                        texts.push(item.to_string());
                    }
                }
            }
            let data = if texts.is_empty() {
                if is_err {
                    "MCP-сервер вернул ошибку".to_string()
                } else {
                    "Операция выполнена".to_string()
                }
            } else {
                texts.join("\n")
            };
            json!({"ok": !is_err, "data": data})
        }
        Err(e) => json!({"ok": false, "data": e}),
    }
}

pub fn execute_extension_tool(name: &str, arguments: &Value) -> Value {
    if name.starts_with("skill_") {
        return execute_skill(name, arguments);
    }
    if name.starts_with("mcp_") {
        return execute_mcp(name, arguments);
    }
    json!({"ok": false, "data": format!("Расширение не найдено: {}", name)})
}

pub fn get_all_extension_schemas() -> Vec<Value> {
    let mut schemas = Vec::new();
    if let Ok(s_guard) = SKILL_TOOLS.lock() {
        for (name, tool) in s_guard.iter() {
            schemas.push(json!({
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.description,
                    "parameters": tool.parameters
                }
            }));
        }
    }
    if let Ok(m_guard) = MCP_TOOLS.lock() {
        for (name, info) in m_guard.iter() {
            schemas.push(json!({
                "type": "function",
                "function": {
                    "name": name,
                    "description": info.description,
                    "parameters": info.schema
                }
            }));
        }
    }
    schemas.truncate(MAX_ACTIVE_TOOLS);
    schemas
}

pub fn get_extension_status() -> Value {
    let skill_count = SKILL_TOOLS.lock().map(|g| g.len()).unwrap_or(0);
    let mcp_count = MCP_TOOLS.lock().map(|g| g.len()).unwrap_or(0);
    let connected: Vec<String> = MCP_SESSIONS
        .lock()
        .map(|g| g.keys().cloned().collect())
        .unwrap_or_default();
    let total = skill_count + mcp_count;
    json!({
        "active_tools": total.min(MAX_ACTIVE_TOOLS),
        "available_tools": total,
        "tool_limit": MAX_ACTIVE_TOOLS,
        "connected_mcp": connected
    })
}

pub fn load_configured_extensions(cfg: &Value, skills_dir: &Path) {
    let resolved_dir = tools::resolve_path(&skills_dir.to_string_lossy());
    if let Some(skills) = cfg.get("skills").and_then(|v| v.as_array()) {
        for item in skills {
            if !item.get("enabled").and_then(|v| v.as_bool()).unwrap_or(true) {
                continue;
            }
            let file = item.get("file").and_then(|v| v.as_str()).unwrap_or("");
            if file.is_empty() {
                continue;
            }
            let path = tools::resolve_path(&resolved_dir.join(file).to_string_lossy());
            if path.parent() != Some(resolved_dir.as_path()) || !path.is_file() {
                continue;
            }
            let sha = item
                .get("sha256")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let mut confirmed = HashMap::new();
            confirmed.insert(path.to_string_lossy().to_string(), sha);
            let _ = load_skill(&path, &confirmed);
        }
    }
    if let Some(servers) = cfg.get("mcp_servers").and_then(|v| v.as_array()) {
        for server in servers {
            if server.get("enabled").and_then(|v| v.as_bool()).unwrap_or(true) {
                let _ = connect_mcp_server(server);
            }
        }
    }
}
