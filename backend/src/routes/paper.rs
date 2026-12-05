//! ICT Tide 模拟盘实测状态与策略切换。

use axum::{
    extract::{Json, Query},
    response::IntoResponse,
    routing::{get, post},
    Router,
};
use serde::{Deserialize, Serialize};
use std::process::Command;

/// 模拟盘工作目录（runner 的 state/events/monitor 留痕均在此）。
const PAPER_DIR: &str = "log/ict-tide-paper";
/// launchd 服务标签。
const LAUNCHD_LABEL: &str = "com.aitrader.ict-tide-runner";
/// 合法策略档位（与 agent/scripts/ict_tide_paper.py 的 STRATEGY_PROFILES 对齐）。
const PROFILES: [&str; 3] = ["ict-tide", "manfan", "neon-star-guarded"];

#[derive(Debug, Serialize)]
pub struct PaperStatus {
    /// runner 进程是否存活
    pub runner_alive: bool,
    /// 策略档位（期望值，来自 desired_profile.json）
    pub profile: String,
    /// 最后处理的分钟线时间（ms）
    pub last_bar_ms: Option<u64>,
    /// 纸面权益（USDT）
    pub paper_equity: Option<f64>,
    /// 最近一次快照时间（ms）
    pub snapshot_ms: Option<u64>,
    /// 最近事件条数
    pub event_count: u64,
}

#[derive(Debug, Deserialize)]
pub struct PaperEventsQuery {
    pub limit: Option<usize>,
}

#[derive(Debug, Serialize)]
pub struct PaperEvent {
    pub raw: serde_json::Value,
}

#[derive(Debug, Deserialize)]
pub struct SelectStrategyRequest {
    pub profile: String,
}

async fn runner_alive() -> bool {
    Command::new("pgrep")
        .args(["-f", "agent.scripts.ict_tide_paper"])
        .output()
        .map(|output| output.status.success())
        .unwrap_or(false)
}

fn read_json_file(path: &str) -> Option<serde_json::Value> {
    let content = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&content).ok()
}

fn desired_profile() -> String {
    read_json_file(&format!("{PAPER_DIR}/desired_profile.json"))
        .and_then(|value| {
            value
                .get("profile")
                .and_then(|profile| profile.as_str().map(str::to_string))
        })
        .unwrap_or_else(|| "manfan".to_string())
}

fn tail_events(limit: usize) -> Vec<serde_json::Value> {
    let content = match std::fs::read_to_string(format!("{PAPER_DIR}/events.jsonl")) {
        Ok(content) => content,
        Err(_) => return Vec::new(),
    };
    let lines: Vec<&str> = content.lines().filter(|line| !line.trim().is_empty()).collect();
    let start = lines.len().saturating_sub(limit);
    lines[start..]
        .iter()
        .filter_map(|line| serde_json::from_str(line).ok())
        .collect()
}

/// GET /api/paper/status
async fn status() -> impl IntoResponse {
    let state = read_json_file(&format!("{PAPER_DIR}/state.json"));
    let (last_bar_ms, paper_equity) = match &state {
        Some(value) => (
            value.get("last_bar_ms").and_then(|v| v.as_u64()),
            value
                .get("equity")
                .and_then(|v| v.as_str())
                .and_then(|text| text.parse::<f64>().ok()),
        ),
        None => (None, None),
    };
    let status = PaperStatus {
        runner_alive: runner_alive().await,
        profile: desired_profile(),
        last_bar_ms,
        paper_equity,
        snapshot_ms: None,
        event_count: tail_events(usize::MAX).len() as u64,
    };
    Json(serde_json::json!({ "code": "0", "data": status }))
}

/// GET /api/paper/events?limit=50
async fn events(query: Query<PaperEventsQuery>) -> impl IntoResponse {
    let limit = query.limit.unwrap_or(50).min(500);
    Json(serde_json::json!({ "code": "0", "data": tail_events(limit) }))
}

/// GET /api/paper/strategy
async fn get_strategy() -> impl IntoResponse {
    Json(serde_json::json!({ "code": "0", "data": { "profile": desired_profile() } }))
}

/// POST /api/paper/strategy —— 切换策略：写入期望档位并重启 launchd runner。
async fn select_strategy(
    Json(payload): Json<SelectStrategyRequest>,
) -> Result<impl IntoResponse, (axum::http::StatusCode, Json<serde_json::Value>)> {
    if !PROFILES.contains(&payload.profile.as_str()) {
        return Err((
            axum::http::StatusCode::BAD_REQUEST,
            Json(serde_json::json!({
                "code": "400", "msg": format!("未知策略档位: {}", payload.profile)
            })),
        ));
    }
    std::fs::create_dir_all(PAPER_DIR).map_err(|error| {
        (
            axum::http::StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "code": "500", "msg": error.to_string() })),
        )
    })?;
    std::fs::write(
        format!("{PAPER_DIR}/desired_profile.json"),
        serde_json::json!({ "profile": payload.profile }).to_string(),
    )
    .map_err(|error| {
        (
            axum::http::StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "code": "500", "msg": error.to_string() })),
        )
    })?;
    // 通过 launchd 重启 runner（KeepAlive 拉起后读取 desired_profile.json）。
    let uid = std::process::Command::new("id")
        .args(["-u"])
        .output()
        .map(|output| String::from_utf8_lossy(&output.stdout).trim().to_string())
        .unwrap_or_else(|_| "501".to_string());
    let restart = Command::new("launchctl")
        .args(["kickstart", "-k", &format!("gui/{uid}"), LAUNCHD_LABEL])
        .output();
    let restarted = restart.map(|output| output.status.success()).unwrap_or(false);
    Ok(Json(serde_json::json!({
        "code": "0",
        "data": { "profile": payload.profile, "restarted": restarted }
    })))
}

pub fn router() -> Router<crate::AppState> {
    Router::new()
        .route("/status", get(status))
        .route("/events", get(events))
        .route("/strategy", get(get_strategy))
        .route("/strategy", post(select_strategy))
}
