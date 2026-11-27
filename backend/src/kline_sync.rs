//! K 线数据同步模块
//!
//! 服务启动时及每隔一小时自动从 OKX 下载近三年 1m/5m/15m K 线数据，
//! 幂等写入 PostgreSQL `klines` 表，并清理超出保留期的过期数据。
//!
//! 工作方式：
//! 1. 首次运行（表内无该品种该周期的数据）：从当前时间向回翻页拉取全部
//!    `KLINE_RETENTION_DAYS`（默认 1095 天 = 3 年）的数据；
//! 2. 增量运行：从当前时间向回翻页，直到追上数据库中已有的最新 K 线；
//! 3. 每轮结束统一删除早于保留期的时间戳，保证只保留近 N 天数据。
//!
//! 注意：OKX `history-candles` 只返回已收线的历史 K 线，最新几分钟的
//! 未收线 K 线会在下一轮同步时补齐，对本用途（小时级同步）无影响。

use crate::db::{self, KlineInsert};
use crate::okx::OkxRestClient;
use crate::settings::CONFIG;
use anyhow::Result;
use chrono::{DateTime, Duration, Utc};
use std::time::Duration as StdDuration;
use tracing::{info, warn};

/// OKX `/market/history-candles` 单次最多返回 100 条
const HISTORY_PAGE_LIMIT: i64 = 100;

/// 请求间隔，遵守 OKX 频控（history-candles 限 20 次/2 秒）
const REQUEST_INTERVAL: StdDuration = StdDuration::from_millis(150);

/// 攒批写入数据库的行数阈值（PostgreSQL 每语句参数上限内）
const DB_FLUSH_THRESHOLD: usize = 1000;

/// K 线同步主循环：启动即执行一轮，之后每隔 `KLINE_SYNC_INTERVAL_SECS`（默认 3600 秒）执行一次
pub async fn run_kline_sync_loop(okx_client: OkxRestClient) {
    let interval_secs = CONFIG.kline_sync_interval_secs();
    info!(
        interval_secs,
        bars = %CONFIG.kline_bars().join(","),
        retention_days = CONFIG.kline_retention_days(),
        symbols = %CONFIG.okx_inst_ids().join(","),
        "K线同步循环已启动"
    );

    loop {
        let started = std::time::Instant::now();
        if let Err(err) = run_sync_cycle(&okx_client).await {
            warn!(%err, "本轮K线同步执行失败");
        }
        info!(
            elapsed_secs = started.elapsed().as_secs(),
            "本轮K线同步完成，{} 秒后再次执行",
            interval_secs
        );
        tokio::time::sleep(StdDuration::from_secs(interval_secs)).await;
    }
}

/// 执行一轮完整同步：逐品种逐周期拉取 + 清理过期数据
async fn run_sync_cycle(okx_client: &OkxRestClient) -> Result<()> {
    let retention_days = CONFIG.kline_retention_days() as i64;
    let cutoff = Utc::now() - Duration::days(retention_days);
    let bars = CONFIG.kline_bars();

    for inst_id in CONFIG.okx_inst_ids() {
        for bar in bars {
            if let Err(err) = sync_inst_bar(okx_client, inst_id, bar, cutoff).await {
                warn!(%inst_id, %bar, %err, "K线同步失败，跳过该品种该周期");
            }
        }
    }

    // 清理超出保留期的过期数据
    match db::delete_klines_before(cutoff).await {
        Ok(deleted) if deleted > 0 => {
            info!(deleted, cutoff = %cutoff, "已清理过期K线数据");
        }
        Ok(_) => {}
        Err(err) => warn!(%err, "清理过期K线数据失败"),
    }

    Ok(())
}

/// 同步单个品种单个周期的 K 线
///
/// 从当前时间向回翻页拉取，直到追上数据库已有的最新 K 线或到达保留期下限。
async fn sync_inst_bar(
    okx_client: &OkxRestClient,
    inst_id: &str,
    bar: &str,
    cutoff: DateTime<Utc>,
) -> Result<()> {
    let latest_ts = db::latest_kline_ts(inst_id, bar).await?;

    // 向回拉取的停止边界：已有的最新 K 线时间（首次运行时为保留期起点）
    let stop_before = latest_ts
        .map(|ts| ts.timestamp_millis())
        .unwrap_or_else(|| cutoff.timestamp_millis());

    let mode = if latest_ts.is_some() { "增量" } else { "全量回补" };
    info!(
        inst_id,
        bar,
        mode,
        since = %latest_ts.map(|ts| ts.to_rfc3339()).unwrap_or_else(|| cutoff.to_rfc3339()),
        "开始同步K线数据"
    );

    let mut cursor = Utc::now().timestamp_millis();
    let mut buffer: Vec<KlineInsert> = Vec::new();
    let mut fetched = 0usize;
    let mut inserted = 0u64;
    let mut rounds = 0usize;

    loop {
        rounds += 1;
        let rows = fetch_history_candles_with_retry(
            okx_client,
            inst_id,
            bar,
            Some(cursor),
            HISTORY_PAGE_LIMIT,
        )
        .await?;

        // 响应按时间倒序（最新在前）
        if rows.is_empty() {
            break;
        }

        let mut reached_boundary = false;
        for candle in &rows {
            // 含边界：等于 stop_before 的那根未收线 K 线也会被刷新
            if candle.ts < stop_before {
                reached_boundary = true;
                break;
            }
            buffer.push(KlineInsert {
                inst_id: inst_id.to_string(),
                bar: bar.to_string(),
                ts: DateTime::from_timestamp_millis(candle.ts).unwrap_or_else(Utc::now),
                open: candle.open,
                high: candle.high,
                low: candle.low,
                close: candle.close,
                vol: candle.vol,
                vol_ccy: candle.vol_ccy,
            });
            fetched += 1;

            if candle.ts < cutoff.timestamp_millis() {
                reached_boundary = true;
            }
        }

        let oldest_in_page = rows.last().map(|c| c.ts).unwrap_or(cursor);
        if reached_boundary || oldest_in_page <= stop_before || rows.len() < HISTORY_PAGE_LIMIT as usize
        {
            break;
        }

        cursor = oldest_in_page;

        if buffer.len() >= DB_FLUSH_THRESHOLD {
            inserted += db::insert_klines(&buffer).await?;
            buffer.clear();
        }

        tokio::time::sleep(REQUEST_INTERVAL).await;
    }

    if !buffer.is_empty() {
        inserted += db::insert_klines(&buffer).await?;
    }

    info!(
        inst_id,
        bar,
        fetched,
        inserted,
        requests = rounds,
        "K线数据同步完成"
    );

    Ok(())
}

/// 带重试的历史 K 线拉取
async fn fetch_history_candles_with_retry(
    okx_client: &OkxRestClient,
    inst_id: &str,
    bar: &str,
    after: Option<i64>,
    limit: i64,
) -> Result<Vec<crate::okx::models::Candle>> {
    let max_attempts = CONFIG.okx_http_max_retries().max(1);
    let backoff = CONFIG.okx_http_retry_backoff_secs().max(0.05);

    let mut attempt = 0;
    loop {
        attempt += 1;
        match okx_client.get_history_candles(inst_id, bar, after, limit).await {
            Ok(candles) => return Ok(candles),
            Err(err) => {
                if attempt >= max_attempts {
                    warn!(
                        %inst_id,
                        %bar,
                        attempt,
                        error = %err,
                        "拉取历史K线失败，已达最大重试次数"
                    );
                    return Err(err);
                }
                warn!(
                    %inst_id,
                    %bar,
                    attempt,
                    error = %err,
                    "拉取历史K线失败，稍后重试"
                );
                tokio::time::sleep(StdDuration::from_secs_f64(backoff * attempt as f64)).await;
            }
        }
    }
}
