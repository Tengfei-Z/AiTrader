# 策略运行看板

React、TypeScript 和 Vite 构建的 BTC-USDT-SWAP 策略看板，默认策略为满帆。首屏集中展示 runner 状态、行情延迟、纸面权益和仓位快照。运行时间线支持按交易、风控和异常筛选，档位切换与杠杆规则在页面底部的「策略设置」中。页面时间使用北京时间，满帆的月度杠杆规则以 UTC 月为准。

## 启动

```bash
cd frontend
npm install
npm run dev
```

开发服务器默认监听 `http://localhost:5173`，通过 Vite 代理把 `/api` 转发到 `http://localhost:3000`。代理配置在 `vite.config.ts`。

## 数据来源

- `GET /api/paper/status` 返回期望档位和 runner 最近一次写入的纸面快照。实际运行档位由当前 runner 的快照确认。旧版快照仍可显示纸面权益和分钟线进度。
- `GET /api/paper/events?profile=manfan` 返回带满帆档位标记的事件。时间线用 `signal_ms` 串起同一信号的记录。纸面成交来自本地回放，OKX 委托受理来自镜像回执。
- `POST /api/paper/strategy` 保存期望档位。runner 自检后退出，由 launchd 拉起，再通过新快照确认生效。

前端会读取仓库根目录 `.env` 中的 `VITE_APP_BRAND_NAME` 和 `VITE_APP_BRAND_TAGLINE`。修改后重新启动开发服务器即可更新页眉。
