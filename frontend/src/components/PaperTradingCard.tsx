import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { getPaperEvents, getPaperStatus, selectPaperStrategy } from '@api/paper';
import type { PaperExposure, PaperStatus } from '@api/paper';
import { formatPaperTime, paperAmount, paperMoney, paperTimestamp } from '@utils/paperDisplay';
import PaperEventTimeline from './PaperEventTimeline';
import './PaperTradingCard.css';

const PROFILES = [
  { value: 'manfan', label: '满帆', base: '7', cutAt: '−10%', winAt: '+8%', win: '30' },
  { value: 'ict-tide', label: '潮汐', base: '10', cutAt: '−10%', winAt: '+20%', win: '20' },
  { value: 'neon-star-guarded', label: '潮闸·守', base: '10', cutAt: '−7%', winAt: '+15%', win: '30' }
];

const EXECUTION_MODES = {
  paper: '仅纸面回放',
  demo: 'OKX 模拟盘镜像',
  live: 'OKX 实盘镜像'
};

const MINUTE_MS = 60_000;
const DELAY_MINUTES = 3;

const profileLabel = (profile?: string | null) =>
  PROFILES.find(({ value }) => profile === value)?.label ?? profile ?? '待确认';

const marketDelay = (lastBarMs: number | null, checkedAtMs: number) =>
  lastBarMs === null ? null : Math.max(0, Math.floor((checkedAtMs - lastBarMs - MINUTE_MS) / MINUTE_MS));

const processStatus = (status: PaperStatus | undefined, failed: boolean, delay: number | null) => {
  if (failed) return { label: '状态获取失败', tone: 'warning' };
  if (!status) return { label: '正在读取状态', tone: 'neutral' };
  if (!status.runner_alive) return { label: '进程已停止', tone: 'error' };
  if (delay === null) return { label: '进程运行中 · 等待行情', tone: 'neutral' };
  if (delay >= DELAY_MINUTES) return { label: `行情延迟 ${delay} 分钟`, tone: 'warning' };
  return { label: '运行中', tone: 'success' };
};

const PaperExposureDetails = ({ exposure, isError }: { exposure?: PaperExposure | null; isError: boolean }) => {
  if (exposure?.kind === 'flat') {
    return <div className="paper-exposure-state">
      <p className="paper-exposure-value">空仓</p>
      <p className="paper-muted">无纸面挂单</p>
    </div>;
  }

  if (exposure?.kind !== 'order' && exposure?.kind !== 'position') {
    return <div className="paper-exposure-state">
      <p className="paper-exposure-value">快照待同步</p>
      <p className="paper-muted">{isError ? '状态接口暂不可用' : '等待 runner 写入仓位状态'}</p>
    </div>;
  }

  const isPosition = exposure.kind === 'position';
  const side = exposure.side === 'long' ? '做多' : exposure.side === 'short' ? '做空' : '方向待确认';

  return (
    <>
      <div className="paper-exposure-state">
        <p className="paper-exposure-value">{isPosition ? '有持仓' : '有挂单'}</p>
        <p className="paper-position">
          {side} · {isPosition ? '剩余' : '委托'} {paperAmount(exposure.contracts) ?? '—'} 张
        </p>
      </div>
      <dl className="paper-prices" aria-label="价格（USDT）">
        <div><dt>入场价</dt><dd>{paperAmount(exposure.entry_price) ?? '—'}</dd></div>
        <div><dt>止损价</dt><dd>{paperAmount(exposure.stop_price) ?? '—'}</dd></div>
        <div><dt>目标价</dt><dd>{paperAmount(exposure.target_price) ?? '—'}</dd></div>
      </dl>
    </>
  );
};

const PaperTradingCard = () => {
  const [selection, setSelection] = useState<string>();
  const queryClient = useQueryClient();
  const statusQuery = useQuery({
    queryKey: ['paper-status'],
    queryFn: getPaperStatus,
    refetchInterval: 15_000
  });
  const status = statusQuery.data;
  const activeProfile = status?.active_profile;
  const desiredProfile = status?.profile;
  const displayedProfile = activeProfile ?? desiredProfile;
  const profile = PROFILES.find(({ value }) => value === displayedProfile);
  const eventsQuery = useQuery({
    queryKey: ['paper-events', displayedProfile],
    queryFn: () => getPaperEvents(displayedProfile ?? ''),
    enabled: Boolean(displayedProfile),
    refetchInterval: 15_000
  });
  const selectionMutation = useMutation({
    mutationFn: selectPaperStrategy,
    onSuccess: async (_, requestedProfile) => {
      queryClient.setQueryData<PaperStatus>(['paper-status'], (current) =>
        current ? { ...current, profile: requestedProfile } : current
      );
      setSelection(undefined);
      await queryClient.invalidateQueries({ queryKey: ['paper-status'] });
    }
  });

  const lastBar = paperTimestamp(status?.last_bar_ms);
  const delay = marketDelay(lastBar, statusQuery.dataUpdatedAt);
  const runtime = processStatus(status, statusQuery.isError, delay);
  const snapshotTime = paperTimestamp(status?.snapshot_ms);
  const hasExposure = status?.exposure?.kind === 'flat' ||
    status?.exposure?.kind === 'order' || status?.exposure?.kind === 'position';
  const snapshotIsStale = !activeProfile || snapshotTime === null || statusQuery.isError ||
    delay === null || delay >= DELAY_MINUTES;
  const equity = status?.paper_equity;
  const equityText = typeof equity === 'number' && Number.isFinite(equity) ? paperMoney.format(equity) : '—';
  const mode = activeProfile && status?.execution_mode && EXECUTION_MODES[status.execution_mode];
  const canSelect = Boolean(status && !statusQuery.isError && !selectionMutation.isPending);

  let switchingText: string | undefined;
  if (activeProfile && desiredProfile && activeProfile !== desiredProfile) {
    switchingText = `等待切换至${profileLabel(desiredProfile)}`;
  } else if (selectionMutation.isSuccess && !activeProfile) {
    switchingText = '档位已保存，等待运行快照确认';
  }

  return (
    <div className="paper-dashboard">
      <header className="paper-heading">
        <h1>{displayedProfile ? `${profileLabel(displayedProfile)}策略看板` : '策略运行看板'}</h1>
        <p>BTC-USDT-SWAP · 全仓策略</p>
      </header>

      <div className="paper-grid">
        <section className="paper-panel paper-runtime" aria-labelledby="paper-runtime">
          <div className="paper-section-heading">
            <h2 id="paper-runtime">策略运行</h2>
            <span className="paper-health" data-state={runtime.tone} role="status">{runtime.label}</span>
          </div>
          <dl className="paper-runtime-metrics">
            <div>
              <dt>{statusQuery.isError && activeProfile ? '上次确认的档位' : '实际运行档位'}</dt>
              <dd>{profileLabel(activeProfile)}</dd>
              {mode && <dd className="paper-meta">{mode}</dd>}
            </div>
            <div>
              <dt>纸面权益</dt>
              <dd>{equityText} {equityText !== '—' && <small>USDT</small>}</dd>
              {equityText !== '—' && snapshotIsStale && <dd className="paper-meta">上次快照</dd>}
            </div>
          </dl>
          <div className="paper-runtime-footer">
            <span>最近处理的分钟线</span>
            <strong>{formatPaperTime(lastBar)}{lastBar !== null && '（开盘 · 北京时间）'}</strong>
          </div>
        </section>

        <section className="paper-panel" aria-labelledby="paper-exposure">
          <div className="paper-section-heading">
            <h2 id="paper-exposure">纸面仓位与挂单</h2>
            {hasExposure && snapshotIsStale && <span className="paper-snapshot-tag">历史快照</span>}
          </div>
          <PaperExposureDetails exposure={status?.exposure} isError={statusQuery.isError} />
          {snapshotTime !== null && hasExposure && (
            <p className="paper-snapshot-time paper-meta">
              {status?.snapshot_profile && status.snapshot_profile !== activeProfile
                ? `${profileLabel(status.snapshot_profile)} · ` : ''}
              {formatPaperTime(snapshotTime, true)} 北京时间
            </p>
          )}
        </section>
      </div>

      <PaperEventTimeline
        records={eventsQuery.data ?? []}
        profile={displayedProfile ? profileLabel(displayedProfile) : undefined}
        isPending={eventsQuery.isPending}
        isError={eventsQuery.isError}
      />

      <details className="paper-panel paper-settings">
        <summary>
          <span>策略设置</span>
          {switchingText && <span className="paper-settings-pending" role="status">{switchingText}</span>}
        </summary>
        <div className="paper-settings-body">
          <label htmlFor="paper-profile">目标档位</label>
          <div className="paper-controls">
            <select
              id="paper-profile"
              value={selection ?? desiredProfile ?? ''}
              disabled={!canSelect}
              onChange={(event) => {
                setSelection(event.target.value);
                selectionMutation.reset();
              }}
            >
              {!desiredProfile && <option value="">等待配置</option>}
              {PROFILES.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
            </select>
            <button
              type="button"
              disabled={!canSelect || !selection || selection === desiredProfile}
              onClick={() => selection && selectionMutation.mutate(selection)}
            >
              {selectionMutation.isPending ? '保存中' : '应用档位'}
            </button>
          </div>
          {selectionMutation.isError && <p className="paper-error" role="alert">策略档位提交失败，请重试。</p>}
          {profile && (
            <div className="paper-rules">
              <h3>{profile.label}杠杆规则</h3>
              <p>
                基座 {activeProfile === profile.value ? paperAmount(status?.base_leverage) ?? profile.base : profile.base}×
                {' · '}{profile.cutAt} → 1×{' · '}{profile.winAt} → {profile.win}×
              </p>
              {profile.value === 'manfan' && <p className="paper-meta">
                按 UTC 月内已实现盈亏调节新单仓位。30× 仓净亏损平仓后暂停升档，下月恢复升档资格。
              </p>}
            </div>
          )}
        </div>
      </details>
    </div>
  );
};

export default PaperTradingCard;
