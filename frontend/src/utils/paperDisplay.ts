const paperTimeFormat = (showSeconds: boolean) => new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: showSeconds ? '2-digit' : undefined,
  hourCycle: 'h23'
});

const minuteFormat = paperTimeFormat(false);
const secondFormat = paperTimeFormat(true);

export const paperTimestamp = (value: unknown) =>
  typeof value === 'number' && value > 0 && Number.isFinite(new Date(value).getTime()) ? value : null;

export const formatPaperTime = (value: unknown, showSeconds = false) => {
  const time = paperTimestamp(value);
  return time === null ? '—' : (showSeconds ? secondFormat : minuteFormat).format(time);
};

export const paperAmount = (value: unknown) => {
  if (typeof value === 'number' || typeof value === 'string') {
    const text = String(value).trim();
    if (text && Number.isFinite(Number(text))) return text;
  }
  return null;
};

export const paperMoney = new Intl.NumberFormat('zh-CN', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2
});
