use crate::report::Report;
use crate::{extensions, requests, tools};
use md5::{Digest as Md5Digest, Md5};
use regex::Regex;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::io::{BufRead, BufReader};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

const MODEL_LOAD_TIMEOUT_SECS: u64 = 600;
const LOOP_TAIL_CHARS: usize = 4000;
pub const SHARED_GPU_KEEP_ALIVE_SECONDS: f64 = 300.0;

pub struct TaggedToolCallBuffer {
    pending: String,
    inside_call: bool,
    close_tag: String,
    call_text: String,
    pub calls: Vec<Value>,
    pub invalid_call: bool,
}

impl Default for TaggedToolCallBuffer {
    fn default() -> Self {
        Self {
            pending: String::new(),
            inside_call: false,
            close_tag: String::new(),
            call_text: String::new(),
            calls: Vec::new(),
            invalid_call: false,
        }
    }
}

impl TaggedToolCallBuffer {
    const OPEN_TAGS: &'static [&'static str] = &["<tool_call>", "<function_call>"];

    pub fn push(&mut self, text: &str) -> String {
        self.pending.push_str(text);
        let mut visible = String::new();

        loop {
            if !self.inside_call {
                let mut best_match: Option<(usize, &str)> = None;
                for &tag in Self::OPEN_TAGS {
                    if let Some(pos) = self.pending.find(tag) {
                        if best_match.map_or(true, |(bpos, _)| pos < bpos) {
                            best_match = Some((pos, tag));
                        }
                    }
                }

                if let Some((marker, open_tag)) = best_match {
                    visible.push_str(&self.pending[..marker]);
                    self.pending = self.pending[marker + open_tag.len()..].to_string();
                    self.close_tag = format!("</{}>", &open_tag[1..open_tag.len() - 1]);
                    self.inside_call = true;
                    continue;
                }

                let mut keep = 0;
                for &open_tag in Self::OPEN_TAGS {
                    let max_sz = self.pending.len().min(open_tag.len() - 1);
                    for size in 1..=max_sz {
                        let start_idx = self.pending.len() - size;
                        if self.pending.is_char_boundary(start_idx)
                            && open_tag.starts_with(&self.pending[start_idx..])
                        {
                            keep = keep.max(size);
                        }
                    }
                }
                if keep > 0 {
                    let split = self.pending.len() - keep;
                    visible.push_str(&self.pending[..split]);
                    self.pending = self.pending[split..].to_string();
                } else {
                    visible.push_str(&self.pending);
                    self.pending.clear();
                }
                break;
            }

            if let Some(marker) = self.pending.find(&self.close_tag) {
                self.call_text.push_str(&self.pending[..marker]);
                let after = marker + self.close_tag.len();
                self.pending = self.pending[after..].to_string();
                self.inside_call = false;
                self.close_tag.clear();

                let raw = self.call_text.trim();
                let mut parsed_ok = false;
                if let Ok(data) = serde_json::from_str::<Value>(raw) {
                    let fn_obj = data.get("function").unwrap_or(&data);
                    if let Some(name) = fn_obj.get("name").and_then(|v| v.as_str()) {
                        let args_val = fn_obj.get("arguments").cloned().unwrap_or_else(|| json!({}));
                        let args_parsed = if let Some(s) = args_val.as_str() {
                            serde_json::from_str::<Value>(s).ok()
                        } else {
                            Some(args_val)
                        };
                        if let Some(args) = args_parsed {
                            if args.is_object() {
                                self.calls.push(json!({
                                    "function": {
                                        "name": name,
                                        "arguments": args
                                    }
                                }));
                                parsed_ok = true;
                            }
                        }
                    }
                } else if let Some(fn_cap) = Regex::new(r"(?s)<function=([A-Za-z0-9_]+)>\s*(.*?)\s*</function>")
                    .ok()
                    .and_then(|re| re.captures(raw))
                {
                    let name = fn_cap.get(1).map(|m| m.as_str().trim()).unwrap_or("");
                    let body = fn_cap.get(2).map(|m| m.as_str()).unwrap_or("");
                    if !name.is_empty() {
                        let mut args_map = serde_json::Map::new();
                        if let Ok(param_re) = Regex::new(r"(?s)<parameter=([A-Za-z0-9_]+)>\s*(.*?)\s*</parameter>") {
                            for p_cap in param_re.captures_iter(body) {
                                let p_name = p_cap.get(1).map(|m| m.as_str().trim()).unwrap_or("");
                                let p_val = p_cap.get(2).map(|m| m.as_str().trim()).unwrap_or("");
                                if !p_name.is_empty() {
                                    let val = if (p_val.starts_with('[') && p_val.ends_with(']'))
                                        || (p_val.starts_with('{') && p_val.ends_with('}'))
                                        || p_val == "true"
                                        || p_val == "false"
                                    {
                                        serde_json::from_str::<Value>(p_val)
                                            .unwrap_or_else(|_| Value::String(p_val.to_string()))
                                    } else {
                                        Value::String(p_val.to_string())
                                    };
                                    args_map.insert(p_name.to_string(), val);
                                }
                            }
                        }
                        self.calls.push(json!({
                            "function": {
                                "name": name,
                                "arguments": Value::Object(args_map)
                            }
                        }));
                        parsed_ok = true;
                    }
                }
                if !parsed_ok {
                    self.invalid_call = true;
                }
                self.call_text.clear();
            } else {
                let mut keep = 0;
                let max_sz = self.pending.len().min(self.close_tag.len() - 1);
                for size in 1..=max_sz {
                    let start_idx = self.pending.len() - size;
                    if self.pending.is_char_boundary(start_idx)
                        && self.close_tag.starts_with(&self.pending[start_idx..])
                    {
                        keep = size;
                    }
                }
                if keep > 0 {
                    let split = self.pending.len() - keep;
                    self.call_text.push_str(&self.pending[..split]);
                    self.pending = self.pending[split..].to_string();
                } else {
                    self.call_text.push_str(&self.pending);
                    self.pending.clear();
                }
                break;
            }
        }
        visible
    }

    pub fn finish(&mut self) -> (String, Vec<Value>, bool) {
        let mut visible = String::new();
        if self.inside_call {
            self.call_text.push_str(&self.pending);
            self.pending.clear();
            self.inside_call = false;
            self.invalid_call = true;
        } else {
            visible = std::mem::take(&mut self.pending);
        }
        (visible, std::mem::take(&mut self.calls), self.invalid_call)
    }
}

fn detect_hallucinated_action(text: &str) -> bool {
    let low = text.to_lowercase();
    let claims = [
        "я переместил",
        "я перенёс",
        "я перенес",
        "я создал папку",
        "я создал файл",
        "я удалил",
        "папка перемещена",
        "файл перемещён",
        "файл перемещен",
        "папки перемещены",
        "успешно перемещ",
        "успешно создан",
    ];
    claims.iter().any(|c| low.contains(c))
}

fn tool_call_hash(name: &str, arguments: &Value) -> String {
    let key = json!({"name": name, "args": arguments}).to_string();
    let mut hasher = Md5::new();
    hasher.update(key.as_bytes());
    format!("{:x}", hasher.finalize())
}

pub fn check_ngram_loop(text: &str, n: usize, threshold: usize) -> bool {
    let chars: Vec<char> = text.chars().collect();
    let start = chars.len().saturating_sub(LOOP_TAIL_CHARS);
    let tail: String = chars[start..].iter().collect();

    let words: Vec<&str> = tail
        .split_whitespace()
        .filter(|w| w.chars().any(|c| c.is_alphanumeric()))
        .collect();
    if words.len() < n * threshold {
        return false;
    }

    for k in 1..=25 {
        let reps = threshold.max((12 + k - 1) / k);
        if words.len() < reps * k {
            continue;
        }
        let unit = &words[words.len() - k..];
        let mut is_loop = true;
        for rep in 1..reps {
            let seg_start = words.len() - (rep + 1) * k;
            let seg_end = words.len() - rep * k;
            if &words[seg_start..seg_end] != unit {
                is_loop = false;
                break;
            }
        }
        if is_loop {
            return true;
        }
    }

    let window_size = (n * threshold * 2).max(60);
    let tail_words = if words.len() > window_size {
        &words[words.len() - window_size..]
    } else {
        &words[..]
    };
    if tail_words.len() >= n * threshold {
        let mut counter: HashMap<String, usize> = HashMap::new();
        for i in 0..=(tail_words.len() - n) {
            let ngram = tail_words[i..i + n].join(" ");
            let c = counter.entry(ngram).or_insert(0);
            *c += 1;
            if *c >= threshold {
                return true;
            }
        }
    }
    false
}

pub fn trim_messages(
    messages: &[Value],
    num_ctx: u64,
    prompt_eval_count: u64,
    max_fraction: f64,
) -> Vec<Value> {
    if (prompt_eval_count as f64) < (num_ctx as f64) * max_fraction || messages.len() <= 2 {
        return messages.to_vec();
    }

    let mut result = messages.to_vec();
    for i in 1..(result.len() - 1) {
        if let Some(obj) = result[i].as_object_mut() {
            obj.remove("images");
            if let Some(arr) = obj.get_mut("content").and_then(|c| c.as_array_mut()) {
                arr.retain(|c| c.get("type").and_then(|t| t.as_str()) != Some("image_url"));
            }
        }
    }

    loop {
        let first_user = (1..result.len())
            .find(|&idx| result[idx].get("role").and_then(|r| r.as_str()) == Some("user"));
        let Some(u1) = first_user else { break };
        let next_user = ((u1 + 1)..result.len())
            .find(|&idx| result[idx].get("role").and_then(|r| r.as_str()) == Some("user"));
        let Some(u2) = next_user else { break };
        result.drain(u1..u2);
        if result.len() <= 3 {
            break;
        }
    }
    result
}

fn duration_seconds(value: &Value) -> Option<f64> {
    if let Some(n) = value.as_f64() {
        return Some(n);
    }
    let text = value.as_str()?.trim().to_lowercase();
    let re = Regex::new(r"^(-?\d+(?:\.\d+)?)([smh]?)$").ok()?;
    let cap = re.captures(&text)?;
    let num: f64 = cap.get(1)?.as_str().parse().ok()?;
    let mult = match cap.get(2).map(|m| m.as_str()).unwrap_or("s") {
        "m" => 60.0,
        "h" => 3600.0,
        _ => 1.0,
    };
    Some(num * mult)
}

pub fn effective_keep_alive(cfg: &Value) -> String {
    let keep_alive = cfg
        .get("profile")
        .and_then(|p| p.get("keep_alive"))
        .or_else(|| cfg.get("keep_alive"))
        .cloned()
        .unwrap_or_else(|| json!("10m"));

    let ka_str = match &keep_alive {
        Value::String(s) => s.clone(),
        v => v.to_string(),
    };

    if !cfg
        .get("share_gpu")
        .and_then(|v| v.as_bool())
        .unwrap_or(true)
    {
        return ka_str;
    }

    match duration_seconds(&keep_alive) {
        Some(s) if s >= 0.0 && s <= SHARED_GPU_KEEP_ALIVE_SECONDS => ka_str,
        _ => format!("{}m", (SHARED_GPU_KEEP_ALIVE_SECONDS as u64) / 60),
    }
}

pub struct Agent {
    pub cfg: Value,
    pub stop_flag: Arc<AtomicBool>,
    pub user_action_in_progress: bool,
}

impl Agent {
    pub fn new(cfg: Value) -> Self {
        Self {
            cfg,
            stop_flag: Arc::new(AtomicBool::new(false)),
            user_action_in_progress: false,
        }
    }

    #[allow(dead_code)]
    pub fn stop(&self) {
        self.stop_flag.store(true, Ordering::SeqCst);
    }

    pub fn is_stopped(&self) -> bool {
        self.stop_flag.load(Ordering::SeqCst)
    }

    pub fn ollama_url(&self) -> String {
        let port = self
            .cfg
            .get("ollama_port")
            .and_then(|v| v.as_u64())
            .unwrap_or(11434);
        format!("http://127.0.0.1:{}", port)
    }

    pub fn warmup(&self, model: Option<&str>) {
        let m = model
            .map(|s| s.to_string())
            .or_else(|| {
                self.cfg
                    .get("model")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string())
            })
            .unwrap_or_else(|| "qwen3-vl:2b".to_string());
        let url = self.ollama_url();
        let ka = effective_keep_alive(&self.cfg);
        if let Ok(client) = reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(5))
            .build()
        {
            let _ = client
                .post(format!("{}/api/generate", url))
                .json(&json!({"model": m, "prompt": "", "keep_alive": ka}))
                .send();
        }
    }

    pub fn stream_chat<FTok, FThink, FTool, FDone, FErr>(
        &mut self,
        messages: Vec<Value>,
        mut on_token: FTok,
        mut on_think: FThink,
        mut on_tool_call: FTool,
        mut on_done: FDone,
        mut on_error: FErr,
    ) where
        FTok: FnMut(&str),
        FThink: FnMut(&str),
        FTool: FnMut(&str, &Value, bool) -> Value,
        FDone: FnMut(Value),
        FErr: FnMut(&str),
    {
        self.stop_flag.store(false, Ordering::SeqCst);

        let ollama_url = self.ollama_url();
        let profile = self.cfg.get("profile").cloned().unwrap_or_else(|| json!({}));
        let model = self
            .cfg
            .get("model")
            .and_then(|v| v.as_str())
            .unwrap_or("qwen3-vl:2b")
            .to_string();
        let max_iter = self
            .cfg
            .get("agent_max_iterations")
            .and_then(|v| v.as_u64())
            .unwrap_or(8) as usize;
        let configured_timeout = self
            .cfg
            .get("agent_timeout")
            .and_then(|v| v.as_u64())
            .unwrap_or(120)
            .max(5);
        let num_ctx = self
            .cfg
            .get("num_ctx")
            .and_then(|v| v.as_u64())
            .unwrap_or(8192);
        let deep_thinking = self
            .cfg
            .get("deep_thinking")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let capabilities = self
            .cfg
            .get("capabilities")
            .cloned()
            .unwrap_or_else(|| json!({}));

        let caps_known = capabilities
            .get("available")
            .and_then(|v| v.as_bool())
            .unwrap_or_else(|| {
                capabilities.get("vision").is_some()
                    || capabilities.get("tools").is_some()
                    || capabilities.get("thinking").is_some()
            });

        let has_images = messages.iter().any(|m| {
            m.get("images")
                .and_then(|i| i.as_array())
                .map_or(false, |a| !a.is_empty())
        });

        if caps_known
            && !capabilities
                .get("vision")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            && has_images
        {
            on_error(&format!(
                "Модель «{}» не поддерживает изображения. Выберите модель с поддержкой vision.",
                model
            ));
            return;
        }

        let mut tool_schemas = tools::get_schema();
        tool_schemas.extend(extensions::get_all_extension_schemas());

        if has_images {
            let fs_tools = [
                "list_dir",
                "read_text_file",
                "file_info",
                "search_files",
                "move_file",
                "delete_to_recycle_bin",
                "open_path",
                "create_folder",
                "create_folders",
                "write_text_file",
                "write_text_files",
                "fill_random_numbers",
                "sort_files_by_content",
            ];
            tool_schemas.retain(|s| {
                let n = s
                    .get("function")
                    .and_then(|f| f.get("name"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                !fs_tools.contains(&n)
            });
        }

        if !self
            .cfg
            .get("tools_modify_enabled")
            .and_then(|v| v.as_bool())
            .unwrap_or(false)
        {
            tool_schemas.retain(|s| {
                let n = s
                    .get("function")
                    .and_then(|f| f.get("name"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                !tools::MODIFY_TOOLS.contains(&n)
            });
        }

        // Модель не видит инструменты, которыми могла бы потерять данные без просьбы.
        let limits = messages
            .iter()
            .rev()
            .find_map(|m| m.get("contextai_limits").cloned())
            .unwrap_or(Value::Null);
        tool_schemas.retain(|s| {
            let name = s["function"]["name"].as_str().unwrap_or("");
            requests::refusal(&limits, name, &Value::Null).is_none()
        });

        let disable_tools = self
            .cfg
            .get("disable_tools")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        if (caps_known
            && !capabilities
                .get("tools")
                .and_then(|v| v.as_bool())
                .unwrap_or(false))
            || disable_tools
        {
            tool_schemas.clear();
        }

        let available_tool_names: HashSet<String> = tool_schemas
            .iter()
            .filter_map(|s| {
                s.get("function")
                    .and_then(|f| f.get("name"))
                    .and_then(|n| n.as_str())
                    .map(|s| s.to_string())
            })
            .collect();

        let mut current_messages = messages;

        let mut report = Report::default();

        // Сортировка, способ которой пользователь назвал явно, выполняется без модели.
        let requested_action = current_messages
            .iter()
            .rev()
            .find_map(|m| m.get("contextai_action").cloned());

        if let Some(act) = requested_action {
            let name = act.get("name").and_then(|v| v.as_str()).unwrap_or("");
            if name == "ask_criterion" {
                on_token(requests::CRITERION_QUESTION);
                on_done(json!({"iterations": 0, "prompt_eval_count": 0, "think_length": 0}));
                return;
            }
            if matches!(name, "sort_files_by_type" | "sort_files_by_content") {
                if self.is_stopped() {
                    return;
                }
                self.user_action_in_progress = true;
                let mut res = on_tool_call(name, &act["args"], true);
                self.user_action_in_progress = false;
                report.add(name, &mut res);
                let text = res
                    .get("data")
                    .and_then(|v| v.as_str())
                    .unwrap_or("неизвестная ошибка");
                if res.get("ok").and_then(|v| v.as_bool()) == Some(true) {
                    on_token(text);
                    // Сортировка по содержимому уже сверила диск и вписала итог в текст.
                    if name == "sort_files_by_type" {
                        if let Some(summary) = report.text(false) {
                            on_token(&format!("\n\n{}", summary));
                        }
                    }
                } else {
                    on_token(&format!("Не удалось выполнить сортировку: {}", text));
                }
                on_done(json!({"iterations": 0, "prompt_eval_count": 0, "think_length": 0}));
                return;
            }
        }

        let mut tool_call_counter: HashMap<String, usize> = HashMap::new();
        let mut iteration = 0usize;
        let mut accumulated_text = String::new();
        let mut accumulated_think = String::new();
        let mut prompt_eval_count = 0u64;
        let mut tokens_per_sec = 0.0f64;

        while iteration < max_iter && !self.is_stopped() {
            iteration += 1;

            let mut options = json!({
                "num_ctx": num_ctx,
                "temperature": self.cfg.get("temperature").and_then(|v| v.as_f64()).unwrap_or(0.7),
                "repeat_penalty": self.cfg.get("repeat_penalty").and_then(|v| v.as_f64()).unwrap_or(1.1),
                "top_p": self.cfg.get("top_p").and_then(|v| v.as_f64()).unwrap_or(0.9),
                "top_k": self.cfg.get("top_k").and_then(|v| v.as_i64()).unwrap_or(40),
                "num_predict": self.cfg.get("num_predict").and_then(|v| v.as_i64()).unwrap_or(-1)
            });

            if let Some(seed) = self.cfg.get("seed").and_then(|v| v.as_i64()) {
                if seed >= 0 {
                    options["seed"] = json!(seed);
                }
            }
            if let Some(ng) = profile.get("num_gpu").filter(|v| !v.is_null()) {
                options["num_gpu"] = ng.clone();
            }
            if let Some(nt) = profile.get("num_thread").and_then(|v| v.as_u64()) {
                if nt > 0 {
                    options["num_thread"] = json!(nt);
                }
            }

            let mut payload = json!({
                "model": model,
                "messages": current_messages,
                "stream": true,
                "options": options,
                "keep_alive": effective_keep_alive(&self.cfg)
            });

            if !tool_schemas.is_empty() {
                payload["tools"] = Value::Array(tool_schemas.clone());
            }

            if caps_known
                && capabilities
                    .get("thinking")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false)
            {
                if let Some(values) = capabilities
                    .get("thinking_values")
                    .and_then(|v| v.as_array())
                {
                    if !values.is_empty() {
                        let bools: Vec<bool> = values.iter().filter_map(|v| v.as_bool()).collect();
                        let strs: Vec<&str> = values.iter().filter_map(|v| v.as_str()).collect();
                        if !bools.is_empty() {
                            if bools.contains(&deep_thinking) {
                                payload["think"] = json!(deep_thinking);
                            }
                        } else if !strs.is_empty() {
                            let preferred: &[&str] = if deep_thinking {
                                &["high", "max"]
                            } else {
                                &["low"]
                            };
                            let selected = preferred
                                .iter()
                                .find_map(|&lvl| strs.iter().find(|&&s| s.eq_ignore_ascii_case(lvl)).copied())
                                .unwrap_or_else(|| {
                                    if deep_thinking {
                                        *strs.last().unwrap()
                                    } else {
                                        strs[0]
                                    }
                                });
                            payload["think"] = json!(selected);
                        }
                    } else {
                        payload["think"] = json!(deep_thinking);
                    }
                } else {
                    payload["think"] = json!(deep_thinking);
                }
            }

            let mut chunk_text = String::new();
            let mut tool_calls_raw: Vec<Value> = Vec::new();
            let mut tagged_calls = TaggedToolCallBuffer::default();

            let timeout_secs = if iteration == 1 {
                configured_timeout.max(MODEL_LOAD_TIMEOUT_SECS)
            } else {
                configured_timeout
            };

            let Ok(client) = reqwest::blocking::Client::builder()
                .connect_timeout(Duration::from_secs(10))
                .timeout(Duration::from_secs(timeout_secs))
                .build()
            else {
                on_error("Внутренняя ошибка инициализации HTTP-клиента");
                return;
            };

            let resp = match client
                .post(format!("{}/api/chat", ollama_url))
                .json(&payload)
                .send()
            {
                Ok(r) => r,
                Err(e) => {
                    if e.is_timeout() {
                        on_error(&format!(
                            "Тайм-аут Ollama при ответе модели «{}» (ожидание до {} с). Модель может загружаться или отвечать дольше обычного.",
                            model, timeout_secs
                        ));
                    } else {
                        on_error(&format!("Ollama не отвечает: {}", e));
                    }
                    return;
                }
            };

            if !resp.status().is_success() {
                let code = resp.status().as_u16();
                let body = resp.text().unwrap_or_default();
                let detail = serde_json::from_str::<Value>(&body)
                    .ok()
                    .and_then(|j| {
                        j.get("error")
                            .and_then(|e| e.as_str())
                            .map(|s| s.to_string())
                    })
                    .unwrap_or(body);
                let short: String = detail.chars().take(600).collect();
                on_error(&format!("Ошибка Ollama API ({}): {}", code, short));
                return;
            }

            let reader = BufReader::new(resp);
            for line_res in reader.lines() {
                if self.is_stopped() {
                    break;
                }
                let Ok(line) = line_res else { break };
                if line.trim().is_empty() {
                    continue;
                }
                let Ok(chunk) = serde_json::from_str::<Value>(&line) else {
                    continue;
                };

                if let Some(pec) = chunk.get("prompt_eval_count").and_then(|v| v.as_u64()) {
                    prompt_eval_count = pec;
                }
                if let (Some(ec), Some(ed)) = (
                    chunk.get("eval_count").and_then(|v| v.as_f64()),
                    chunk.get("eval_duration").and_then(|v| v.as_f64()),
                ) {
                    if ed > 0.0 {
                        tokens_per_sec = ((ec / ed * 1e9) * 10.0).round() / 10.0;
                    }
                }

                if let Some(msg) = chunk.get("message") {
                    if let Some(think_part) = msg.get("thinking").and_then(|v| v.as_str()) {
                        if !think_part.is_empty() {
                            accumulated_think.push_str(think_part);
                            on_think(think_part);
                        }
                    }
                    if let Some(content) = msg.get("content").and_then(|v| v.as_str()) {
                        if !content.is_empty() {
                            let visible = tagged_calls.push(content);
                            if !visible.is_empty() {
                                chunk_text.push_str(&visible);
                                accumulated_text.push_str(&visible);
                                on_token(&visible);
                                if check_ngram_loop(&accumulated_text, 6, 4) {
                                    on_error("Обнаружено зацикливание. Генерация остановлена.");
                                    return;
                                }
                            }
                        }
                    }
                    if let Some(tcs) = msg.get("tool_calls").and_then(|v| v.as_array()) {
                        tool_calls_raw.extend(tcs.iter().cloned());
                    }
                }

                if chunk.get("done").and_then(|v| v.as_bool()) == Some(true) {
                    break;
                }
            }

            let (rem_text, tagged_tcs, invalid_tagged) = tagged_calls.finish();
            if !rem_text.is_empty() {
                chunk_text.push_str(&rem_text);
                accumulated_text.push_str(&rem_text);
                on_token(&rem_text);
            }
            if check_ngram_loop(&accumulated_text, 6, 4) {
                on_error("Обнаружено зацикливание. Генерация остановлена.");
                return;
            }
            if !tagged_tcs.is_empty() {
                tool_calls_raw.extend(tagged_tcs);
            } else if invalid_tagged {
                let warn = "\n[Модель вернула некорректный вызов инструмента.]\n";
                chunk_text.push_str(warn);
                accumulated_text.push_str(warn);
                on_token(warn);
            }

            if self.is_stopped() {
                break;
            }

            if tool_calls_raw.is_empty() {
                // Если маленькая локальная модель на первом шаге написала в тексте «Я переместил...»,
                // но забыла сгенерировать вызов инструмента tool_calls, делаем один корректирующий шаг.
                if iteration == 1
                    && !tool_schemas.is_empty()
                    && detect_hallucinated_action(&chunk_text)
                {
                    let notice = "\n\n*(Проверка выполнения инструмента…)*\n\n";
                    accumulated_text.push_str(notice);
                    on_token(notice);
                    current_messages.push(json!({
                        "role": "assistant",
                        "content": chunk_text
                    }));
                    current_messages.push(json!({
                        "role": "user",
                        "content": "СИСТЕМНАЯ ОШИБКА: Ты НЕ вызвал ни одного инструмента, поэтому на диске ничего не изменилось! Не пиши текст о том, что действие выполнено — немедленно вызови нужный инструмент (write_text_files / fill_random_numbers / sort_files_by_content / move_file / create_folders)."
                    }));
                    continue;
                }
                break;
            }

            current_messages.push(json!({
                "role": "assistant",
                "content": chunk_text,
                "tool_calls": tool_calls_raw
            }));

            let max_tool_chars = self
                .cfg
                .get("max_tool_result_chars")
                .and_then(|v| v.as_u64())
                .unwrap_or(8000) as usize;

            for tc in tool_calls_raw {
                let fn_obj = tc.get("function").cloned().unwrap_or_else(|| json!({}));
                let name = fn_obj
                    .get("name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let raw_args = fn_obj
                    .get("arguments")
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                let args = if let Some(s) = raw_args.as_str() {
                    serde_json::from_str::<Value>(s).unwrap_or_else(|_| json!({}))
                } else {
                    raw_args
                };

                let call_hash = tool_call_hash(&name, &args);
                let count = tool_call_counter.entry(call_hash).or_insert(0);
                *count += 1;
                if *count >= 3 {
                    current_messages.push(json!({
                        "role": "tool",
                        "name": name,
                        "content": "Повторный вызов заблокирован. Измените стратегию."
                    }));
                    continue;
                }

                let mut result = if !available_tool_names.contains(&name) {
                    json!({"ok": false, "data": "Этот инструмент недоступен для текущего запроса."})
                } else if let Some(reason) = requests::refusal(&limits, &name, &args) {
                    json!({"ok": false, "data": reason})
                } else {
                    on_tool_call(&name, &args, false)
                };

                report.add(&name, &mut result);
                let res_str = serde_json::to_string(&result).unwrap_or_default();
                let sliced: String = res_str.chars().take(max_tool_chars).collect();
                current_messages.push(json!({
                    "role": "tool",
                    "name": name,
                    "content": sliced
                }));
            }

            current_messages = trim_messages(&current_messages, num_ctx, prompt_eval_count, 0.8);
            if iteration == max_iter {
                on_token(&format!(
                    "\n\n⚠ Модель исчерпала лимит шагов ({}), задача может быть не закончена.",
                    max_iter
                ));
            }
        }

        // Итог по диску, а не по словам модели.
        let claimed = !tool_schemas.is_empty() && detect_hallucinated_action(&accumulated_text);
        if let Some(summary) = report.text(claimed) {
            on_token(&format!("\n\n---\n\n{}", summary));
        }

        on_done(json!({
            "iterations": iteration,
            "prompt_eval_count": prompt_eval_count,
            "think_length": accumulated_think.chars().count(),
            "tokens_per_sec": tokens_per_sec
        }));
    }
}
