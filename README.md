# tg-lurker

Telegram 群聊潜水信息收集器 — 静默监控群消息，AI 每日摘要，Web 管理面板。

## 功能

- **被动监听** — 以 userbot 方式加入群聊，静默收集所有文本消息
- **广告过滤** — hash 精确去重 + trigram 85% 相似度 + 关键词黑名单 + 发送者拉黑
- **Bio 采集** — 低速抓取疑似广告发送者 Bio，按账号合并多群出现记录
- **AI 摘要** — 每日定时调用 LLM 生成按群分组的中文摘要，支持多上游自动切换
- **实时告警** — 关键词命中立即推送，支持按群关键词、冷却时间、普通成员开关和已读状态
- **全文搜索** — SQLite FTS5 trigram 索引，中文子串检索，按日期范围和群组筛选
- **历史问答** — 自然语言提问，先检索再由 LLM 依据原始消息作答并标注来源
- **原始导出** — 按日期范围、群组、发送者导出 Markdown 或 JSON
- **Web 管理** — 左侧分组导航的浅色后台样式，中文界面，群组管理/消息浏览/设置/帮助
- **Docker 部署** — 单容器，volume 持久化

## 快速开始

### 1. 获取 Telegram API 凭证

1. 访问 https://my.telegram.org
2. 登录 → API development tools
3. 获取 `API_ID` 和 `API_HASH`

### 2. 获取 Owner ID

向 Telegram 的 `@userinfobot` 发送任意消息，获取你的数字 User ID。

### 3. 配置

```bash
cp .env.example .env
```

编辑 `.env`，填入必需项：

```env
API_ID=12345678
API_HASH=abcdef1234567890
OWNER_ID=123456789
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-your-key
WEB_PASSWORD=your-password
```

### 4. 首次登录

Telethon 首次运行需要交互式验证：

```bash
# Docker 方式
docker compose run --rm tg-lurker python main.py

# 或本地方式
python main.py
```

按提示输入：
1. 手机号（带国际区号，如 `+8613800138000`）
2. Telegram 发送的验证码
3. 如有两步验证，输入密码

登录成功后 session 文件保存在 `./data/lurker.session`。

### 5. 启动

```bash
# Docker（推荐）
docker compose up -d

# 本地
python main.py
```

### 6. 访问 Web 管理

打开 `http://your-server:8080`，用 `WEB_PASSWORD` 登录。

## Web 管理面板

| 页面 | 功能 |
|------|------|
| 仪表盘 | 机器人状态、今日消息数、摘要任务状态（下次运行、最近成功/失败、重试）、手动触发摘要 |
| 群组 | 查看所有已加入群，toggle 开关监控状态，摘要频率与最近任务，单群告警规则，找回链接与导出进群清单 |
| 消息 | 浏览原始消息（分页，当天第 1 页倒计时自动刷新，各页可手动刷新）、导出 Markdown/JSON、拉黑发送者、手动加入 Bio 队列、管理黑名单 |
| 搜索 | 全文检索原始消息，高亮命中词，跳转到消息所在位置 |
| 问答 | 用自然语言问历史消息，回答附带可跳转的来源消息 |
| 广告Bio | 查看疑似广告发送者 Bio 原文、来源群组和可点击入口 |
| 链接库 | 统一查看摘要和广告 Bio 中收集到的 URL，外链新标签页打开 |
| 摘要 | 按日期查看历史摘要 |
| 设置 | LLM 配置、Prompt 自定义、广告关键词、全局告警关键词与冷却、推送开关、每周记录群资料开关 |
| 帮助 | 完整使用教程 |

## 配置项

| 变量 | 必需 | 默认值 | 说明 |
|------|------|--------|------|
| `API_ID` | 是 | - | Telegram API ID |
| `API_HASH` | 是 | - | Telegram API Hash |
| `OWNER_ID` | 是 | - | 接收推送的用户 ID |
| `LLM_BASE_URL` | 是 | - | LLM API 地址（任何 OpenAI 兼容） |
| `LLM_API_KEY` | 是 | - | LLM API Key |
| `WEB_PASSWORD` | 是 | - | Web 登录密码 |
| `LLM_MODEL` | 否 | `deepseek-chat` | 模型名 |
| `LLM_API_FORMAT` | 否 | `chat` | `chat` 或 `responses` |
| `LLM_PROVIDERS` | 否 | - | 多上游 JSON 配置；存在时可不再设置单组 LLM 变量 |
| `LLM_PROXY_URL` | 否 | - | LLM 调用代理 |
| `SUMMARY_CRON` | 否 | `0 22 * * *` | 摘要时间（Asia/Shanghai） |
| `SUMMARY_RETENTION_DAYS` | 否 | `7` | 摘要和已摘要原始消息保留天数，从摘要生成时算；未摘要消息不自动删除 |
| `DB_PATH` | 否 | `./data/messages.db` | SQLite 路径 |
| `SESSION_PATH` | 否 | `./data/lurker.session` | Session 路径 |
| `PROXY_TYPE` | 否 | - | Telegram 代理类型（socks5/http） |
| `PROXY_HOST` | 否 | - | Telegram 代理地址 |
| `PROXY_PORT` | 否 | - | Telegram 代理端口 |
| `WEB_PORT` | 否 | `8080` | Web UI 端口 |
| `WEB_SESSION_DAYS` | 否 | `30` | Web 登录有效期（天，可在设置页修改） |
| `TG_PUSH_ENABLED` | 否 | `true` | Telegram 推送开关 |
| `TZ` | 否 | `Asia/Shanghai` | 时区 |

## 代理配置

Telegram 代理和 LLM 代理是**独立**的：

```env
# Telegram 连接代理（MTProto）
PROXY_TYPE=socks5
PROXY_HOST=127.0.0.1
PROXY_PORT=1080

# LLM API 调用代理（httpx）
LLM_PROXY_URL=http://127.0.0.1:7897
```

Docker 中访问宿主机代理用 `host.docker.internal`。

## LLM 备用上游与故障切换

在 Web 管理面板的“设置 → LLM 上游与自动切换”中，可添加任意多个上游，并用“上移/下移”调整优先级。每个上游独立配置 Base URL、API Key、模型列表和 API 格式；模型列表每行一个，按填写顺序尝试。每张卡片都可从“测试模型”下拉框选择一个模型并点击“测试连接”；测试会使用当前填写但尚未保存的字段，且不会写入设置。

每次生成摘要时，系统会先按上游从上到下调用，并在同一上游内按模型列表顺序回退：请求异常、模型/密钥不可用或返回空内容时，立即尝试下一项；全部失败才按原有机制保留消息并等待后续重试。页面中的已保存 API Key 只显示末四位；不修改该字段即可在调整顺序时保留原 Key。保存时会保留首个模型到旧的 `model` 字段，已有单模型配置仍可继续使用。

旧的 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL` 和 `LLM_API_FORMAT` 配置完全兼容，会在首次打开设置页时作为优先级 1 显示。无 Web 面板的部署也可以使用 `LLM_PROVIDERS`：

```env
LLM_PROVIDERS=[{"id":"primary","base_url":"https://api.deepseek.com/v1","api_key":"sk-primary","models":["deepseek-chat","deepseek-reasoner"],"api_format":"chat"},{"id":"backup","base_url":"https://dashscope.aliyuncs.com/compatible-mode/v1","api_key":"sk-backup","models":["qwen-plus"],"api_format":"chat"}]
```

## 广告过滤

三层过滤机制：

1. **关键词黑名单** — 命中 ≥2 个关键词的消息直接丢弃（设置页配置）
2. **精确 hash** — 完全相同的消息只保留第一条
3. **相似度** — 与最近 200 条消息 trigram 相似度 ≥85% 的丢弃

另外支持**发送者拉黑**：在消息浏览页点击「拉黑」，该用户所有未来消息自动跳过。

## 实时告警

当**群主或管理员**发送的消息命中告警关键词时，立即通过 Telegram 私聊推送通知。

- 全局规则：设置页 → 实时告警 → 填入关键词（如：抽奖、福利、奖品、口令）和冷却时间
- 单群规则：群组页 → 告警规则，可设置专属关键词（覆盖全局）、冷却时间、允许普通成员触发
- 冷却按「群 + 关键词」计算，冷却期内同一关键词不重复推送；冷却计时保存在内存中，重启后重新开始
- 告警页可按已读/未读和群组筛选，支持单条或全部标为已读

默认普通群员的消息不会触发告警。

## 视频存档

防止视频被撤回：监控群里出现视频时，立即转发一份到自己的 Telegram 收藏夹（Saved Messages）。

- 群组页 → 视频存档，按群开关，默认关闭
- 时间点：逗号分隔，如 `19:30, 21:00, 23:00, 24:00, 01:00`，也接受 `19.30` 和中文逗号；只存每个时间点后 N 分钟（默认 15）内发出的视频，留空为全天
- 单个视频上限默认 2048 MB，超过的跳过
- 只认视频、圆形视频和视频文件，GIF、视频贴纸和链接预览里的视频不存；已拉黑发送者的视频不存
- 已存过的视频记录在 `archived_videos` 表，重启后补收消息不会重复转发
- 群开了「禁止保存内容」时转发会被拒，改为下载到数据目录的临时文件夹再上传到收藏夹，上传后删除；这条路径慢，一次只处理一个
- 转发逐个排队发出，一批视频同时到达时不再并发撞 FLOOD_WAIT 耗尽重试；短的 FLOOD_WAIT 由 Telethon 自动等待
- 除了实时推送，每 60 秒还会按消息 ID 往后拉一次开了视频存档的群的历史，补上推送漏掉的视频；Telethon 遇到 `PersistentTimestampOutdatedError` 时会丢掉缓冲的群更新，光靠推送会漏。补拉找到的视频日志为 `Video found by poll before push`，启动后每群先记一条 `Video poll baseline`，之前的历史不补
- 每个视频的结果（已转发、跳过原因、转发失败、下载/上传失败）都写日志，转发日志里的 `age` 是视频发出到转发完成的秒数，群里定时删除视频时可以用它看余量
- 只能在收到时存，程序离线期间被撤回的视频无法补救
- 群打不开了（被封、被解散、本号被踢）：每 60 秒的补拉连续 3 次失败就判定，断线、超时、Telegram 服务端错误、限流（FLOOD）和账号级错误（掉授权、账号被限制发言）不算；私聊推送一次（带错误类型和留底的找回链接），告警页记一条，群组页的视频存档旁标「打不开了」；之后某次读取成功再推送一次「恢复访问」。状态和当时的补拉位置存在 `monitored_groups.video_lost_at`、`video_lost_cursor`，重启不会重复推送，恢复后从断开前的位置接着补拉；没发出去的推送存在 settings 表 `video_notice_queue`，下一轮补拉或重启后继续发，超过 4000 字的推送截断，完整找回线索在群组页。被 Telegram 按服务条款封掉的群读历史不报错、只返回空，所以读到空页时会再查一次群资料：所有平台都被限制（`restriction_reason` 平台为 `all`）或本号已不在群里，按一次失败计；只限某个平台（如 iOS）的不算。其中因违反 Telegram 服务条款被封（原因 `terms`）的群不会解封，判定后推送一次并**自动关闭它的视频存档**、不再检查，解封后需要到群组页手动重新打开；其他打不开的情况照常每分钟检查、恢复后推送。普通群（非超级群）被踢后接口可能不报错，这种情况检测不到

## 换号找回群

账号被封或掉线后，用新号把群加回来时需要每个群的链接。平时留底，出事时在群组页点「导出进群清单」，每个群一行 CSV。

账号已经失效时 session 未授权，程序启动会退出、Web 打不开，改用离线命令导出同一份清单：

```bash
docker compose run --rm -T tg-lurker python rejoin_export.py data/rejoin-list.csv
```

- 只读打开数据库（不迁移、不改任务状态），不连 Telegram；数据库不存在时报错退出，不会生成空清单；输出路径是数据库本身或它的 `-wal`/`-shm`/`-journal` 时拒绝执行
- 先在目标目录独占新建一个权限 0600 的临时文件，写完才替换 `data/rejoin-list.csv`，失败时旧清单不动、临时文件删掉
- 容器里以 root 运行，宿主机上这个文件属 root、权限 0600，用 root 或 `sudo` 读；要交给别的用户就 `sudo chown 用户 data/rejoin-list.csv`
- 只有一份放在只读介质上的数据库备份时，先复制到可写的私有目录再导出：SQLite 只读打开 WAL 数据库也要能建 `-shm`

- **公开链接**：每次启动、点「刷新群组」、以及下面的任务每天至少一次同步群列表时，顺带记下群的公开用户名和同步时间，不多调接口；群改成私有后会清空，不留可能被别人占用的旧链接。已退出的群不再更新，保留上次的记录和同步时间
- **手动链接**：群组页 → 找回链接，私有群可以把手上的邀请链接、备用群填进去
- **群简介、绑定频道、管理员**：设置页 →「每周记录群简介、绑定频道和管理员」，默认关闭。打开后每小时检查一次，账号还在的每个群（包括在群组页停用了监控的）每 7 天查一次，第一次打开时一小时内开始；按上次检查时间从旧到新排，重启后接着查，不从头来。有到期的群时，群列表超过一天没同步就先同步一次（1～3 个请求），所以新加入或已退出的群最晚一天后生效，不用重启；已退出、已升级为超级群的旧群不发请求。每群调 1～2 次接口（`GetFullChannel`/`GetFullChat`、管理员列表），每次请求前随机等 30～60 秒
- 简介里的 t.me 链接（含 `name.t.me`、`www.t.me`、带参数的链接）和 @用户名按出现顺序单独列出；绑定频道私有时只记名字，拿不到绑定频道信息时保留上次的（页面显示「未知」）；管理员只记管理员列表里有 @用户名 的真人，列表不完整时保留上次的，广播频道不查管理员；简介和管理员各有抓取时间，是各自响应到达的时间
- 某一步失败时，这一步的字段保留上次成功的内容和它自己的抓取时间，只更新检查时间和错误，日志 `Rejoin info failed ... saved=[...]` 写明这次实际存了哪些字段；出错的群也是一周后再查
- 下面这些情况这一轮直接结束，这个群什么都不存、不算检查过，下个小时再试，日志 `Rejoin info interrupted group=...` 和 `Rejoin info pass stopped (...)`：关掉开关；同一请求连续 3 次超过 60 秒的 FloodWait（每次记一条 `Rejoin info FloodWaitError`，前两次按要求等完再试；Telethon 记着这类请求要等到什么时候，期间不会真的发出去）；断网、连接被取消、Telegram 服务端错误、session 失效或被顶掉（`AuthKeyError`/`UnauthorizedError`）、账号被限制（`PeerFloodError`）
- 60 秒以内的 FloodWait 和 Telegram 服务端内部错误由 Telethon 自己等待后重发，最多 5 次（Telethon 1.37 不能按请求关掉），日志 `Sleeping for Ns (...) on ... flood wait`。所以关掉开关后，本程序不再发新请求，但已经交给 Telethon、正在它重试里的那个请求会跑完
- 导出里的时间带时区偏移（如 `2026-12-03T14:00:00+08:00`）；群名、简介、管理员名开头（跳过空白后）是 `= + - @` 或以控制字符开头的单元格前加 `'`，防止 Excel 当公式执行，手动链接原样导出；群组页和导出都不让浏览器缓存

不要拿 Telethon session 文件里的 `entities` 表代替公开链接：Telethon 1.37 断开时会把内存里的实体以不带用户名的 InputPeer 写回（`_save_states_and_entities`），会把缓存里的用户名覆盖成空，公开群也显示成没有用户名。

## LLM 摘要失败处理

- 失败的群消息**不会被清空**，保留在数据库中
- 定时任务自动重试（5 分钟间隔，最多 3 次尝试），任一群 LLM 失败都会触发重试，重试只补跑失败的群
- 每次定时、重试、手动摘要都记录为任务，仪表盘可查看失败原因和下次重试时间
- 仪表盘显示「有未摘要的历史消息」警告
- 可手动选择日期和群组重新生成
- 手动摘要运行中显示正在处理第几个群、已失败的群和已用时间，前面有摘要任务在跑时显示排队中

## 消息保留与搜索

- 原始消息在摘要后继续保留，该群该日的摘要（定时或手动都算）生成满「数据保留天数」（`SUMMARY_RETENTION_DAYS`，默认 7 天）后，删除这份摘要覆盖到的消息；摘要本身同时删除，收藏的除外；想搜索更久的历史，调大这个值
- 补跑旧日期的手动摘要后，摘要和原始消息再保留「数据保留天数」，不会当场删掉；仪表盘「有未摘要的历史消息」只再列出没补过的群，全部补完的日期不再出现，点删除也只删没补过的群
- 首次升级时会为已有消息建立全文索引，之后由触发器自动同步
- 少于 3 个字的关键词（如「减半」）使用逐条匹配；SQLite 低于 3.34 不支持 trigram 时全部退回逐条匹配
- 历史问答会调用两次 LLM：先提取检索关键词，再依据检索到的最多 30 条消息作答；检索不到消息时不生成回答

## 推荐 LLM

| 平台 | Base URL | 模型 | 价格 |
|------|----------|------|------|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` | ¥1/M tokens |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | ¥0.8/M |
| 智谱 AI | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` | 免费额度 |

20 个群每日摘要成本约 ¥0.05。

## 本地开发（Mock 模式）

不需要 Telegram 账号即可预览 Web UI：

```bash
# 创建虚拟环境
uv venv .venv && source .venv/bin/activate
uv pip install -r requirements.txt

# 填充测试数据
python mock/seed_data.py

# 启动 Mock Web（密码: demo）
python mock/run_web.py
```

访问 `http://localhost:8090`。

## 项目结构

```
tg-lurker/
├── main.py              # 入口
├── config.py            # 配置管理
├── database.py          # SQLite 封装
├── bot.py               # Telethon 监听 + 告警
├── dedup.py             # 广告去重引擎
├── summarizer.py        # LLM 摘要生成
├── scheduler.py         # 定时任务
├── web/                 # FastAPI Web UI
│   ├── __init__.py
│   ├── auth.py
│   ├── routes.py
│   └── templates/
├── mock/                # Mock 测试环境
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

## 注意事项

- 使用**备用号**，新号先正常使用几天再运行
- Session 文件等同于登录凭证，妥善保管
- 本工具只做被动监听，不主动发消息（除了推送给 owner）
- 建议部署在稳定网络环境，避免频繁断线重连
