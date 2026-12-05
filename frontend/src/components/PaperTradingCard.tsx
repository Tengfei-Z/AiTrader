import { Badge, Button, Card, Col, List, Row, Statistic, Tag, Typography } from 'antd';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import dayjs from 'dayjs';
import { getPaperEvents, getPaperStatus, selectPaperStrategy } from '@api/paper';

const STRATEGIES = [
  { id: 'ict-tide', label: '潮汐', desc: '基座 10X · 满帆 20X' },
  { id: 'manfan', label: '满帆', desc: '基座 7X · 满帆 30X' },
  { id: 'neon-star-guarded', label: '潮闸·守', desc: '基座 10X · 满帆 30X · 低回撤' }
];

const eventText = (raw: Record<string, unknown>): string => {
  const mirror = String(raw.mirror ?? raw.event ?? '');
  const reason = String(raw.reason ?? '');
  const price = raw.px !== undefined ? ` @ ${raw.px}` : '';
  const size = raw.sz !== undefined ? ` · ${raw.sz} 张` : '';
  return `${mirror}${reason ? `/${reason}` : ''}${price}${size}`;
};

const PaperTradingCard = () => {
  const queryClient = useQueryClient();
  const { data: status } = useQuery({
    queryKey: ['paper-status'],
    queryFn: getPaperStatus,
    refetchInterval: 15_000
  });
  const { data: events } = useQuery({
    queryKey: ['paper-events'],
    queryFn: () => getPaperEvents(30),
    refetchInterval: 15_000
  });

  const handleSelect = async (profile: string) => {
    await selectPaperStrategy(profile);
    await queryClient.invalidateQueries({ queryKey: ['paper-status'] });
  };

  return (
    <Card
      title="ICT 模拟盘实测 · 开仓监察"
      extra={
        <Badge
          status={status?.runnerAlive ? 'success' : 'error'}
          text={status?.runnerAlive ? 'runner 运行中' : 'runner 已停止'}
        />
      }
      className="full-height-card"
    >
      <Row gutter={16}>
        <Col span={8}>
          <Statistic title="纸面权益 (USDT)" value={status?.paperEquity ?? '-'} precision={2} />
        </Col>
        <Col span={8}>
          <Statistic
            title="行情进度"
            value={status?.lastBarMs ? dayjs(status.lastBarMs).format('HH:mm:ss') : '-'}
            suffix="UTC"
          />
        </Col>
        <Col span={8}>
          <Statistic title="累计事件" value={status?.eventCount ?? 0} />
        </Col>
      </Row>

      <Typography.Paragraph style={{ marginTop: 16, marginBottom: 8 }}>
        当前策略：
        <Tag color="blue">{status?.profile ?? '-'}</Tag>
        （切换后自动重启 runner，约 30 秒生效）
      </Typography.Paragraph>
      <Row gutter={12}>
        {STRATEGIES.map((strategy) => (
          <Col key={strategy.id} span={8}>
            <Button
              block
              type={status?.profile === strategy.id ? 'primary' : 'default'}
              onClick={() => handleSelect(strategy.id)}
            >
              {strategy.label}
              <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 0 }}>
                {strategy.desc}
              </Typography.Paragraph>
            </Button>
          </Col>
        ))}
      </Row>

      <Typography.Paragraph style={{ marginTop: 16, marginBottom: 4 }}>最近事件</Typography.Paragraph>
      <List
        size="small"
        dataSource={events ?? []}
        locale={{ emptyText: '暂无事件' }}
        renderItem={(item) => {
          // 兼容裸事件与 { raw: {...} } 包装，避免脏数据导致整页崩溃
          const raw = (item.raw ?? item) as Record<string, unknown>;
          const ts = Number(raw.ts_ms ?? 0);
          return (
            <List.Item style={{ padding: '4px 0' }}>
              <Typography.Text type="secondary" style={{ fontSize: 12, marginRight: 8 }}>
                {ts ? dayjs(ts).format('MM-DD HH:mm') : ''}
              </Typography.Text>
              <Typography.Text style={{ fontSize: 12 }}>{eventText(raw)}</Typography.Text>
            </List.Item>
          );
        }}
      />
    </Card>
  );
};

export default PaperTradingCard;
