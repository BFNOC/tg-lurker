# web/ — Web UI 模块

> 面包屑: [tg-lurker](../CLAUDE.md) > web/

FastAPI Web 界面，提供 Dashboard、群组管理、摘要查看、消息浏览、设置、告警等页面。

## 结构

```
web/
├── __init__.py      # FastAPI app 工厂，中间件，模板配置
├── auth.py          # Session 认证 + CSRF (itsdangerous)
├── routes.py        # 所有页面路由和 API 端点
├── templates/       # Jinja2 模板 (HTMX 交互)
│   ├── base.html
│   ├── login.html
│   ├── dashboard.html
│   ├── groups.html
│   ├── summaries.html
│   ├── messages.html
│   ├── settings.html
│   ├── alerts.html
│   ├── search.html / qa.html
│   ├── _message_hits.html      # 搜索和问答共用的消息命中列表
│   ├── _summary_status_card.html
│   ├── _qa_result.html
│   └── help.html
└── static/          # 静态资源
```

## 认证机制

- Cookie-based session (`tg_lurker_session`)，itsdangerous 签名，默认 30 天过期，可通过 `/settings` 或 `WEB_SESSION_DAYS` 调整
- CSRF: double-submit cookie pattern (`tg_lurker_csrf`)
- 所有 POST 路由需验证 CSRF token

## 路由

| 方法 | 路径 | 功能 |
|------|------|------|
| GET | `/dashboard` | 首页概览 |
| GET | `/groups` | 群组列表 |
| POST | `/groups/sync` | 同步 Telegram 群组 |
| POST | `/groups/{id}/toggle` | 启用/禁用群组 |
| GET | `/summaries` | 摘要列表 |
| GET | `/messages` | 消息浏览（按时间倒序；列表上方刷新按钮：当天第 1 页、未用 `msg=` 定位时环形倒计时 30 秒自动刷新 `#msg-feed`，滚离顶部或标签页在后台时暂停、切回立即刷新；其他页只手动刷新） |
| GET | `/ad-bios` | 广告 Bio 采集页 |
| GET | `/urls` | 摘要和广告 Bio URL 链接库 |
| POST | `/messages/block-sender` | 拉黑发送者 |
| GET | `/settings` | 设置页 |
| POST | `/settings` | 保存设置 |
| POST | `/summary/trigger` | 手动触发摘要 |
| GET | `/summary/progress` | 手动摘要进度（`id=` 为提交时带的 `progress_id`，跑完后返回 `unknown`） |
| POST | `/summary/debug-curl` | 生成调试 curl |
| GET | `/api/context/{window_id}` | 获取上下文消息 |
| POST | `/api/context/fetch-telegram` | 从 TG 拉取上下文 |
| GET | `/alerts` | 告警列表（`read=all/unread/read`、`group_id` 筛选） |
| POST | `/alerts/{id}/read` | 单条标为已读 |
| POST | `/alerts/read-all` | 全部（或指定群）标为已读 |
| POST | `/groups/{id}/alerts` | 保存单群告警规则 |
| POST | `/groups/{id}/videos` | 保存单群视频存档规则（开关、时间点、窗口分钟、大小上限） |
| POST | `/groups/{id}/links` | 保存单群手动找回链接 |
| GET | `/groups/export` | 导出进群清单 CSV（公开链接、手动链接、绑定频道、简介链接、管理员） |
| GET | `/messages/export` | 原始消息导出（`format=md/json`，日期范围、群组、发送者） |
| GET | `/search` | 全文搜索 |
| GET | `/qa` | 历史问答页 |
| POST | `/qa` | 检索 + LLM 作答，返回 HTMX 片段 |

## 依赖

- `request.app.state.db` — Database 实例
- `request.app.state.bot` — Bot 实例 (可选)
- `request.app.state.scheduler` — SummaryScheduler 实例
- `request.app.state.config` — Config
