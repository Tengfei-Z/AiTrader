//! ICT Tide 模拟盘实测状态与策略切换。

use axum::{
    extract::{Json, Query},
    response::IntoResponse,
    routing::{get, post},
    Router,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::VecDeque,
    fs::File,
    io::{BufRead, BufReader},
};
use tokio::process::Command;

/// 模拟盘工作目录（runner 的 state/events/monitor 留痕均在此）。
/// 以仓库根目录为基准解析，避免受启动时的工作目录影响。
const PAPER_DIR: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../log/ict-tide-paper");
/// 合法策略档位（与 agent/scripts/ict_tide_paper.py 的 STRATEGY_PROFILES 对齐）。
const PROFILES: [&str; 3] = ["ict-tide", "manfan", "neon-star-guarded"];

#[derive(Debug, Serialize)]
pub struct PaperStatus {
    /// runner 进程是否存活
    pub runner_alive: bool,
    /// 策略档位（期望值，来自 desired_profile.json）
    pub profile: String,
    pub active_profile: Option<String>,
    /// 最后处理的分钟线时间（ms）
    pub last_bar_ms: Option<u64>,
    /// 纸面权益（USDT）
    pub paper_equity: Option<f64>,
    /// 最近一次快照时间（ms）
    pub snapshot_ms: Option<u64>,
    pub snapshot_profile: Option<String>,
    pub execution_mode: Option<String>,
    pub base_leverage: Option<String>,
    pub exposure: Option<serde_json::Value>,
    /// 累计事件条数，保留给已有调用方。
    pub event_count: u64,
}

#[derive(Debug, Default, Deserialize)]
struct PaperSnapshot {
    last_bar_ms: Option<u64>,
    equity: Option<String>,
    snapshot_ms: Option<u64>,
    runner_pid: Option<u32>,
    profile: Option<String>,
    execution_mode: Option<String>,
    base_leverage: Option<String>,
    exposure: Option<serde_json::Value>,
}

#[derive(Debug, Deserialize)]
pub struct PaperEventsQuery {
    pub limit: Option<usize>,
    pub profile: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct PaperEvent {
    pub raw: serde_json::Value,
}

#[derive(Debug, Deserialize)]
pub struct SelectStrategyRequest {
    pub profile: String,
}

async fn runner_pids() -> Vec<u32> {
    Command::new("pgrep")
        .args(["-f", r"(^| )-m agent\.scripts\.ict_tide_paper( |$)"])
        .output()
        .await
        .ok()
        .filter(|output| output.status.success())
        .map(|output| {
            String::from_utf8_lossy(&output.stdout)
                .lines()
                .filter_map(|line| line.parse().ok())
                .collect()
        })
        .unwrap_or_default()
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
                .and_then(|profile| profile.as_str())
                .filter(|profile| PROFILES.contains(profile))
                .map(str::to_string)
        })
        .unwrap_or_else(|| "manfan".to_string())
}

fn event_log() -> impl Iterator<Item = serde_json::Value> {
    File::open(format!("{PAPER_DIR}/events.jsonl"))
        .into_iter()
        .flat_map(|file| BufReader::new(file).lines().map_while(Result::ok))
        .filter_map(|line| serde_json::from_str(&line).ok())
}

fn tail_events(
    records: impl Iterator<Item = serde_json::Value>,
    limit: usize,
    profile: Option<&str>,
) -> Vec<PaperEvent> {
    let mut tail = VecDeque::with_capacity(limit);
    if limit == 0 {
        return Vec::new();
    }
    for raw in records {
        if let Some(profile) = profile {
            if raw.get("profile").and_then(|v| v.as_str()) != Some(profile)
                || matches!(
                    raw.get("mirror").and_then(|v| v.as_str()),
                    Some("set_leverage" | "stale_skipped")
                )
            {
                continue;
            }
        }
        if tail.len() == limit {
            tail.pop_front();
        }
        tail.push_back(PaperEvent { raw });
    }
    tail.into()
}

/// GET /api/paper/status
async fn status() -> impl IntoResponse {
    let pids = runner_pids().await;
    let snapshot: PaperSnapshot = read_json_file(&format!("{PAPER_DIR}/state.json"))
        .and_then(|value| serde_json::from_value(value).ok())
        .unwrap_or_default();
    let active_profile = snapshot
        .runner_pid
        .filter(|pid| pids.contains(pid))
        .and(snapshot.profile.clone());
    let status = PaperStatus {
        runner_alive: !pids.is_empty(),
        profile: desired_profile(),
        active_profile,
        last_bar_ms: snapshot.last_bar_ms,
        paper_equity: snapshot.equity.and_then(|text| text.parse().ok()),
        snapshot_ms: snapshot.snapshot_ms,
        snapshot_profile: snapshot.profile,
        execution_mode: snapshot.execution_mode,
        base_leverage: snapshot.base_leverage,
        exposure: snapshot.exposure,
        event_count: event_log().count() as u64,
    };
    Json(serde_json::json!({ "code": "0", "data": status }))
}

/// GET /api/paper/events?limit=50
async fn events(query: Query<PaperEventsQuery>) -> impl IntoResponse {
    let limit = query.limit.unwrap_or(50).min(500);
    let events = tail_events(event_log(), limit, query.profile.as_deref());
    Json(serde_json::json!({ "code": "0", "data": events }))
}

/// GET /api/paper/strategy
async fn get_strategy() -> impl IntoResponse {
    Json(serde_json::json!({ "code": "0", "data": { "profile": desired_profile() } }))
}

/// POST /api/paper/strategy —— 写入期望档位，runner 自检后由 launchd 重启。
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
    // runner 每 15 秒自检 desired_profile.json，发现档位变更后自退，
    // 由 launchd KeepAlive 拉起新策略——后端无需操作 launchctl。
    Ok(Json(serde_json::json!({
        "code": "0",
        "data": { "profile": payload.profile, "applied": true, "note": "runner 将在下一轮询自检并经 launchd 重启" }
    })))
}

pub fn router() -> Router<crate::AppState> {
    Router::new()
        .route("/status", get(status))
        .route("/events", get(events))
        .route("/strategy", get(get_strategy))
        .route("/strategy", post(select_strategy))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn legacy_snapshot_keeps_equity_and_minute_progress() {
        let snapshot: PaperSnapshot = serde_json::from_value(json!({
            "last_bar_ms": 1796463000000_u64,
            "equity": "10000"
        }))
        .unwrap();

        assert_eq!(snapshot.last_bar_ms, Some(1796463000000));
        assert_eq!(snapshot.equity.as_deref(), Some("10000"));
        assert!(snapshot.profile.is_none());
        assert!(snapshot.exposure.is_none());
    }

    #[test]
    fn profile_filter_precedes_event_limit() {
        let records = [
            json!({ "profile": "manfan", "mirror": "entry_filled" }),
            json!({ "profile": "ict-tide", "mirror": "exit" }),
            json!({ "mirror": "entry_order" }),
            json!({ "profile": "manfan", "mirror": "set_leverage" }),
        ];

        let scoped = tail_events(records.clone().into_iter(), 1, Some("manfan"));
        assert_eq!(scoped.len(), 1);
        assert_eq!(scoped[0].raw["mirror"], "entry_filled");

        let all = tail_events(records.into_iter(), 1, None);
        assert_eq!(all.len(), 1);
        assert_eq!(all[0].raw["mirror"], "set_leverage");
    }
}
