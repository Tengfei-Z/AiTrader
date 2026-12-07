import { useState } from 'react';
import { formatPaperTime, paperAmount, paperMoney, paperTimestamp } from '@utils/paperDisplay';

const EVENTS = {
  entry_cancelled: { label: '纸面入场撤销', type: 'trade' },
  entry_filled: { label: '纸面入场成交', type: 'trade' },
  exit: { label: '纸面退出', type: 'trade' },
  leverage_scaled: { label: '纸面新单杠杆调整', type: 'risk' },
  win_leverage_disarmed: { label: '当月停止升档', type: 'risk' },
  month_locked: { label: '当月达标，停止新挂单', type: 'risk' },
  month_halted: { label: '触发月度熔断', type: 'risk' },
  censored: { label: '纸面持仓截断', type: 'risk' },
  order_rejected: { label: 'OKX 入场委托失败', type: 'warning' },
  cancel_failed: { label: 'OKX 入场撤单失败', type: 'warning' },
  cancel_sl_failed: { label: 'OKX 止损撤单失败', type: 'warning' },
  sl_failed: { label: 'OKX 止损设置失败', type: 'warning' },
  set_leverage_failed: { label: 'OKX 基座杠杆设置失败', type: 'warning' },
  event_failed: { label: '事件处理失败', type: 'warning' }
} as const;

const REASONS: Record<string, string> = {
  cut: '月度亏损降档',
  win: '月度盈利升档',
  dd_cut: '账户回撤降档',
  target: '止盈',
  stop: '止损',
  time: '到时退出',
  price_invalidation: '价格失效',
  post_only_cross: '限价已被越过',
  order_timeout: '挂单到期',
  entry_expired: '入场窗口结束',
  session_end: '交易时段结束',
  win_loss_rearm: '升档仓净亏损',
  loss_cut: '达到月度亏损线'
};

const FILTERS = [
  { value: 'all', label: '全部' },
  { value: 'trade', label: '交易' },
  { value: 'risk', label: '风控' },
  { value: 'warning', label: '异常' }
] as const;

type Filter = typeof FILTERS[number]['value'];
type EventType = Exclude<Filter, 'all'>;
type Step = { label: string; type: EventType; time: number | null; detail?: string };

type TimelineGroup = {
  key: string;
  signalTime: number | null;
  side?: string;
  lastSeen: number;
  steps: Step[];
};

const getOwn = <T,>(record: Record<string, T>, key: string) =>
  Object.prototype.hasOwnProperty.call(record, key) ? record[key] : undefined;

const eventSteps = (raw: Record<string, unknown>): Step[] => {
  const kind = String(raw.mirror);
  const time = paperTimestamp(raw.ts_ms);
  const signalTime = paperTimestamp(raw.signal_ms);
  const price = paperAmount(raw.px ?? raw.stop);
  const size = paperAmount(raw.sz);

  if (kind === 'entry_order') {
    const orderId = typeof raw.ordId === 'string' && raw.ordId.length > 0;
    const paperSize = paperAmount(raw.paper_contracts);
    const signal: Step = {
      label: '纸面入场信号',
      type: 'trade',
      time: signalTime ?? time,
      detail: [price && `${price} USDT`, paperSize && `${paperSize} 张`].filter(Boolean).join(' · ')
    };
    if (!orderId) return [signal];

    const receipt: Step = {
      label: 'OKX 入场委托已受理',
      type: 'trade',
      time,
      detail: [price && `${price} USDT`, size && `${size} 张`].filter(Boolean).join(' · ')
    };
    return signalTime === null ? [receipt] : [signal, receipt];
  }

  if (kind === 'sl_placed') {
    const accepted = typeof raw.algoId === 'string' && raw.algoId.length > 0;
    return [{
      label: accepted ? 'OKX 止损委托已受理' : 'OKX 止损委托未确认',
      type: accepted ? 'trade' : 'warning',
      time,
      detail: price ? `触发价 ${price} USDT` : undefined
    }];
  }

  const event = getOwn(EVENTS, kind);
  if (!event) return [];

  const reason = typeof raw.reason === 'string' ? getOwn(REASONS, raw.reason) : undefined;
  const pnl = paperAmount(raw.net_pnl_usdt);
  const leverage = paperAmount(raw.leverage);
  return [{
    ...event,
    time,
    detail: [
      reason,
      pnl && `净盈亏 ${paperMoney.format(Number(pnl))} USDT`,
      leverage && `${leverage}×`
    ].filter(Boolean).join(' · ')
  }];
};

const groupEvents = (records: Record<string, unknown>[]) => {
  const groups = new Map<string, TimelineGroup>();

  records.forEach((raw, index) => {
    const steps = eventSteps(raw);
    if (!steps.length) return;

    const time = paperTimestamp(raw.ts_ms);
    const signalTime = paperTimestamp(raw.signal_ms);
    const side = raw.side === 'long' ? '做多' : raw.side === 'short' ? '做空' : undefined;
    const key = signalTime === null ? `record-${time}-${index}` : `signal-${signalTime}`;
    const group = groups.get(key) ?? { key, signalTime, side, lastSeen: 0, steps: [] };
    group.side ??= side;
    group.lastSeen = Math.max(group.lastSeen, time ?? signalTime ?? 0);
    group.steps.push(...steps);
    groups.set(key, group);
  });

  return [...groups.values()]
    .reverse()
    .sort((a, b) => b.lastSeen - a.lastSeen)
    .map((group) => ({
      ...group,
      steps: group.steps.sort((a, b) => (a.time ?? Infinity) - (b.time ?? Infinity))
    }));
};

type Props = {
  records: Record<string, unknown>[];
  profile?: string;
  isPending: boolean;
  isError: boolean;
};

const PaperEventTimeline = ({ records, profile, isPending, isError }: Props) => {
  const [filter, setFilter] = useState<Filter>('all');
  const groups = groupEvents(records);
  const visibleGroups = filter === 'all' ? groups : groups
    .map((group) => ({ ...group, steps: group.steps.filter((step) => step.type === filter) }))
    .filter((group) => group.steps.length);

  let emptyText = '暂无该档位的运行事件';
  if (!profile) emptyText = '等待策略状态';
  else if (isPending) emptyText = '正在读取运行事件';
  else if (groups.length) emptyText = '暂无此类事件';

  return (
    <section className="paper-panel paper-timeline" aria-labelledby="paper-activity">
      <div className="paper-section-heading">
        <div>
          <h2 id="paper-activity">运行时间线</h2>
          <p className="paper-meta">{profile && `${profile} · `}北京时间</p>
        </div>
        {groups.length > 0 && (
          <div className="paper-filters" role="group" aria-label="筛选运行事件">
            {FILTERS.map(({ value, label }) => (
              <button key={value} type="button" aria-pressed={filter === value} onClick={() => setFilter(value)}>
                {label}
              </button>
            ))}
          </div>
        )}
      </div>
      {isError && <p className="paper-error" role="alert">
        {groups.length ? '事件刷新失败，显示上次读取的记录。' : '运行事件读取失败。'}
      </p>}
      {visibleGroups.length > 0 ? (
        <ol className="paper-event-groups">
          {visibleGroups.map(({ key, signalTime, side, steps }) => (
            <li key={key} className="paper-event-group">
              {signalTime !== null && (
                <div className="paper-event-group-title">
                  <strong>{side ? `${side}入场` : '入场记录'}</strong>
                  <span className="paper-meta">信号 {formatPaperTime(signalTime)}</span>
                </div>
              )}
              <ol className="paper-event-steps">
                {steps.map(({ time, label, detail, type }, index) => (
                  <li key={`${time}-${label}-${index}`} data-type={type}>
                    <div className="paper-event-description">
                      <span className="paper-event-label">{label}</span>
                      {detail && <span className="paper-event-detail">{detail}</span>}
                    </div>
                    <span className="paper-event-time">{formatPaperTime(time, true)}</span>
                  </li>
                ))}
              </ol>
            </li>
          ))}
        </ol>
      ) : !isError && <p className="paper-empty" role="status">{emptyText}</p>}
    </section>
  );
};

export default PaperEventTimeline;
