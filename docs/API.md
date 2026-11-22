# HTTP API v1

外部程序可通过 TelePost 提交文件、复用 Telegram `file_id`，或向审核群发送状态通知。
自动化投稿固定进入审核，人工批准后才发布；Mini App 使用独立的审核策略。
Polling 与 Webhook 模式提供同一套 API。

## 地址

| 部署 | 根地址 |
|---|---|
| 单 Bot | `/api/v1` |
| 多 Bot | `/api/botN/v1` |

单 Bot 无论用源码、Docker 还是 Fly.io，路径都是 `/api/v1`。只有配置
`BOT1_TOKEN`、`BOT2_TOKEN` 等多 Bot 变量时，才使用 `/api/botN/v1`。

## Token

使用配置为 `OWNER_ID` 的 Telegram 账号生成 Token：

```text
/gen_token pixivflow
```

明文只显示一次。服务端只保存 SHA-256 哈希；用 `/tokens` 查看编号，
`/revoke_token <编号>` 吊销。健康、版本与计划状态端点无需认证；其他端点使用：

```http
Authorization: Bearer tp_xxxxxxxx
```

不要把 Token 放进 URL、日志、仓库或普通配置文件；部署时使用 Secrets。

## 健康检查

```http
GET /api/v1/health
```

无需认证，返回 API 版本、Bot 版本（真实 release 版本）和两类审核开关。

## 版本诊断（只读，无需认证）

```http
GET /api/v1/version                  # 单 Bot
GET /api/bot1/v1/version             # 多 Bot 父路由：bot1
GET /api/bot2/v1/version             # 多 Bot 父路由：bot2
```

每个 botN 子进程报告**自己的** bot 标识与真实 release 身份（与父路由
`/version`、`/health` 同源的 `release_info()`），用于双 Bot 生产的版本一致性
验收（Bot Version Matrix）。下面响应中的示例值用于说明 JSON 结构，
实际版本号以当前 Release 为准（形如 `2.x.y`）：

```json
{
  "ok": true,
  "data": {
    "bot": "bot1",
    "service": "telepost",
    "version": "<current release>",
    "commit": "…",
    "build_date": "…"
  }
}
```

## 计划状态（只读，无需认证）

```http
GET /api/v1/schedule/status          # 单 Bot
GET /api/bot1/v1/schedule/status     # 多 Bot 父路由
```

返回每个 schedule 最近一次终态通知的时间和 status，供状态页/频道置顶随时查询，
不用等下一个发布时点才知道「有没有更新过」：

```json
{
  "ok": true,
  "data": {
    "schedules": [
      {"schedule_id": "bot1-daily", "last_sent_at": 1789415370.33,
       "last_sent_at_iso": "2026-09-14T19:49:30+00:00", "last_status": "partial"}
    ]
  }
}
```

多 Bot 部署下公共可读的纯文本状态页在 `<host>/status`（由父路由汇总各 Bot
子服务），适合运营置顶/收藏。

## 身份与限额

```http
GET /api/bot1/v1/me
Authorization: Bearer tp_xxxx
```

返回 Token 归属、最近一小时用量和 `SUBMIT_LIMIT_PER_HOUR`。

## 文件投稿

```bash
curl -X POST 'https://example.com/api/bot1/v1/submissions' \
  -H 'Authorization: Bearer tp_xxxx' \
  -F 'files=@cover.jpg' \
  -F 'files=@novel.txt' \
  -F 'tags=Pixiv,推荐' \
  -F 'title=标题' \
  -F 'note=简介' \
  -F 'link=https://example.com/source' \
  -F 'anonymous=true' \
  -F 'spoiler=false' \
  -F 'idempotency_key=source:123' \
  -F 'target_id=daily-pixiv'
```

`Content-Type` 必须是 `multipart/form-data`。

| 字段 | 必填 | 限制 |
|---|---|---|
| `files` | 是 | 可重复；最多 100 个，单个 50 MiB，合计 500 MiB |
| `tags` | 是 | 逗号分隔，最多 `ALLOWED_TAGS`（默认 30） |
| `title` | 否 | 最长 100 字符 |
| `note` | 否 | 最长 600 字符；接受真实换行和字面 `\\n` |
| `link` | 否 | 必须以 `http://` 或 `https://` 开头 |
| `anonymous` | 否 | `true`、`1`、`yes` 为真 |
| `spoiler` | 否 | 同上 |
| `idempotency_key` | 强烈建议 | 最长 240；审核模式防重复入队，直发模式防重复发帖（ACK 丢失重试安全） |
| `target_id` | 否 | 最长 120；审核模式标识自动化来源，供定向重抓 |
| `work_type` | 否 | `illustration` / `novel` / 空；作品类型，参与同作品去重 |
| `work_id` | 否 | 最长 32；来源中立的作品 ID（规范字段），参与同作品去重；两字段同发时以它为准 |
| `pixiv_id` | 否 | 已废弃：`work_id` 的兼容别名，仅为旧调用方保留 |
| `source_label` | 否 | 最长 80；人类可读来源标签（如 `PixivFlow · 每日推荐`）。审核控制卡上展示；TelePost 不解析其含义，缺省不显示 |
| `source_ref` | 否 | 最长 160；机器可读、稳定的来源引用（如上游 job/execution id）。仅存档/排查，TelePost 不解释其结构 |
| `scheduled_at` | 否 | 最长 40；计划时间（ISO-8601）。仅来源展示/排查，TelePost 不据此调度 |

> `source_label` / `source_ref` / `scheduled_at` 是**通用、可选、有界**的来源字段，任何 API
> 客户端都可发送；不传时行为完全不变（向后兼容）。TelePost 不知道也不依赖任何上游的调度/
> Slot 状态机。字段按单行纯文本处理（去除控制字符），只出现在纯文本审核控制卡，不进入
> HTML 频道正文。

自动化 API 投稿固定进入审核，`API_REVIEW_REQUIRED=false` 不能关闭它。未配置
`REVIEW_CHAT_ID` 时，投稿在解析正文与暂存媒体之前返回
`409 review_chat_not_configured`，不创建审核记录、不直接发布。Mini App 真人投稿
独立遵循 `MINIAPP_REVIEW_REQUIRED`，需要审核时使用同一配置检查。

上传按 64 KiB 流式写入 `data/api_uploads/<request>`，正常返回和错误都会清理；异常中断
遗留目录由后台清扫。父路由同样流式转发，不会把 500 MiB 请求整体读入内存。

## `file_id` 投稿

已有由同一个 Bot 获得的 Telegram `file_id` 时，可复用媒体提交审核，省去文件重传：

```bash
curl -X POST 'https://example.com/api/bot1/v1/submissions' \
  -H 'Authorization: Bearer tp_xxxx' \
  -H 'Content-Type: application/json' \
  -d '{
    "media": [
      {"type": "photo", "file_id": "AAA"},
      {"type": "video", "file_id": "BBB"}
    ],
    "documents": [{"file_id": "CCC", "filename": "novel.txt"}],
    "tags": "Pixiv,推荐",
    "title": "标题",
    "note": "简介",
    "link": "https://example.com/source",
    "anonymous": true,
    "spoiler": false,
    "idempotency_key": "source:123",
    "target_id": "daily-pixiv"
  }'
```

`media[].type` 只接受 `photo`、`video`、`animation`、`audio`；`documents[]` 必须有
`file_id`。两组至少一项，总数最多 100。当前 JSON 路径允许空标签，但调用方仍应提供
标签，保持与聊天投稿和 multipart 行为一致。`file_id` 与 Bot 绑定，不能跨 Bot 使用。


### 交付资产契约（可选 `media_assets`，Step 10）

`file_id` 投稿还支持可选的 `media_assets` 数组：TelePost 只保存「最小交付契约」
（`asset_id` + `kind` + `source_url` + 可选 `mime_type`），不解析或保存上游 domain
对象的其他字段。

```bash
curl -X POST 'https://example.com/api/bot1/v1/submissions' \
  -H 'Authorization: Bearer tp_xxxx' \
  -H 'Content-Type: application/json' \
  -d '{
    "media": [{"type": "photo", "file_id": "AAA"}],
    "media_assets": [
      {"asset_id": "pixiv-001", "kind": "image",
       "source_url": "https://i.pximg.net/001.jpg", "mime_type": "image/jpeg"}
    ],
    "tags": "Pixiv"
  }'
```

- 每项必须为对象，`asset_id` 非空、`kind` 只支持 `image`、`source_url` 必须
  `http(s)`；重复 `asset_id` 会被拒绝。
- JSON 与 multipart 路径都支持：multipart 客户端把同一个数组序列化为
  `media_assets` 字段里的 JSON 字符串；本地 `files` 上传仍然是主媒体。
- `media_assets` 按 `review_chain_id` 落库到 `media_asset_refs`，可通过
  `GET /api/v1/reviews/{id}` 读回；空数组等价于不传。
- 该字段向后兼容：不传时行为与之前完全一致，本地 `file_id` 仍走原有
  `media_json`/`documents_json` 路径。
- **小说封面（`<work>:novelcover`）也会进审核群预览**：带真实封面的小说，审核群预览与
  频道发布同形——先发封面照片（取该资产的 `source_url`，经媒体代理），再发 TXT document。
  这条封面是审核预览用的**一次性消息**：它不会写入 `media_json`/`documents_json`，发布侧
  仍从 canonical asset 自建频道 root，因此审核记录里的媒体数量不变（小说仍是 `media=0`、
  `documents=1`）。资产缺失或字段不合法时静默跳过，绝不影响投稿成败。见
  [配置说明](CONFIGURATION.md) 的「小说封面在审核群里同样可见」一节。

### 投递计划（只读，Step 11）

`GET /api/v1/reviews/{id}/delivery-plan` 返回本次审核稿的「怎么把媒体送到
Telegram」计划，TelePost 自己决定策略，不把上游 domain 判断透传给客户端。

```json
{
  "ok": true,
  "data": {
    "review_id": 7,
    "strategy": "mixed",
    "media_assets": [],
    "entries": [
      {"index": 0, "kind": "photo", "strategy": "telegram_file_id",
       "asset_id": "pixiv-001", "file_id": "AAA", "mime_type": "image/jpeg"},
      {"index": 1, "kind": "photo", "strategy": "remote_url",
       "asset_id": "pixiv-002", "source_url": "https://proxy.example/pixiv/2.jpg"}
    ]
  }
}
```

- `strategy`：`telegram_file_id`（全部有本地 file_id）、`remote_url`（全部走 URL）、
  `mixed`、`empty`。
- 有本地 `file_id` 时始终优先 `telegram_file_id`（零重传）；只有 canonical
  `source_url` 时回退 `remote_url`。
- 该端点只读，不改变投递行为；实际发布仍由既有 PublicationService 决定。

### TelegramMediaCache（Step 12，复用同一行）

投递缓存不新增独立表：`media_asset_refs` 同一行承载确认送达后的
`file_id` / `file_unique_id`（bot 作用域，各 bot 独立 SQLite 数据库）。

- `GET /api/v1/reviews/{id}` 的 `media_assets[]` 会多返回 `file_id` / `file_unique_id`
  （未送达为空字符串）。
- `GET /api/v1/reviews/{id}/delivery-plan` 在缓存已有 `file_id` 时直接采用
  `telegram_file_id`，即使 `media_json` 为空（复用 Telegram 零重传素材）。
- 记录动作由确认送达后的投递链路调用；API 调用方无需手动填写这两个字段。

## 审核群通知

```bash
curl -X POST 'https://example.com/api/bot1/v1/notifications' \
  -H 'Authorization: Bearer tp_xxxx' \
  -H 'Content-Type: application/json' \
  -d '{
    "text": "本次没有符合条件的候选",
    "idempotency_key": "pixivflow:no-match:2026-09-04"
  }'
```

`REVIEW_CHAT_ID` 必须已配置。`text` 最长 2000 字符；同一 Telegram 用户下重复的
`idempotency_key` 有已发送回执时返回 HTTP 201 和 `duplicate`。发送尚未完成时返回
HTTP 503 和 `notification_pending`，调用方应使用同一个键重试。发送失败会释放占位。

## 响应

### 直发模式（仅 Mini App 在 `MINIAPP_REVIEW_REQUIRED=false` 时；API token 固定进入审核）

首次发布成功（HTTP 200）：

```json
{
  "ok": true,
  "data": {
    "status": "published",
    "reused": false,
    "message_id": 123,
    "link": "https://t.me/channel/123",
    "media_count": 1,
    "document_count": 1
  }
}
```

上游在收到响应前超时/断连时，应**用同一个 `idempotency_key` 原样重试**。此时不会产生
第二条频道消息，响应为 HTTP 200 且：

```json
{
  "ok": true,
  "data": {
    "status": "published",
    "reused": true,
    "reuse_reason": "idempotent_replay",
    "matched_idempotency_key": "source:123",
    "message_id": 123
  }
}
```

`reuse_reason` 有两种语义，上游都应按成功处理、**不得再次补发**：

| reuse_reason | 含义 |
|---|---|
| `idempotent_replay` | 同一个 `idempotency_key` 的重试（典型：ACK 丢失）。返回的 `message_id` 就是第一次发布的那条，频道里只有一条消息。 |
| `duplicate_existing` | `idempotency_key` 不同（新的 slot/触发），但同一作品（target + work_type + work_id，即原 pixiv_id）在去重窗口内已由**另一次意图**发布过。不创建新消息，`matched_idempotency_key` 指向先发布的那条。 |

### 审核模式（API token 固定；Mini App 在 `MINIAPP_REVIEW_REQUIRED=true`）

成功响应为 `201`，`status` 是 `pending_review`，并包含 `review_id` 和 `reused`。
`reused=true` 时同样带 `reuse_reason`（`idempotent_replay` / `duplicate_existing`）
与 `matched_idempotency_key`；TelePost 会补齐缺失的 `target_id` 并在审核群发送复用提示。
只有审核群上传和 SQLite 记录都成功后才返回 201；上游收到非 2xx 时应保留任务并用同一
`idempotency_key` 重试。

同一 `idempotency_key` 命中待审核、失败或 7 天内已发布记录时，不重复上传媒体或
创建审核记录，但会在当前审核群发送一条提示，引用原审核编号并显示状态。因此每次
成功投递都有可见反馈，同时仍避免重复发布。

错误统一为：

```json
{"ok": false, "error": {"code": "invalid_token", "message": "…"}}
```

| HTTP | 常见 code |
|---|---|
| 400 | `invalid_content_type`、`invalid_multipart`、`invalid_json`、`invalid_media`、`invalid_media_asset`、`missing_files`、`missing_media`、`too_many_files`、`invalid_tags`、`invalid_link` |
| 401 | `invalid_token` |
| 409 | `review_chat_not_configured` |
| 413 | `file_too_large`、`request_too_large` |
| 429 | `rate_limited` |
| 502 | `notification_failed` |
| 503 | `notification_state_failed`，以及投稿投递的 `retryable_failure`（见下） |

### 投稿业务 ACK

投稿端点在 `data.business_status` 中给出正式业务状态：

| business_status | HTTP | 含义 |
|---|---|---|
| `accepted` | 201 | 本次发布成功（或已进入审核队列） |
| `idempotent_replay` | 200 | 同一 `idempotency_key` 已完成，返回首次结果 |
| `duplicate_existing` | 200 | 另一 key 在 7 天窗口内已发布同一作品 |
| `retryable_failure` | 503 | 网络/超时：Telegram 是否收到未知，服务端绝不自动重发；先查 `GET /api/v1/deliveries/lookup` 再决定 |
| `permanent_failure` | 400 | 确定性拒绝（参数/媒体不合法等），原样重发无意义 |

超时/网络失败时 `ok=false`、`data` 形如
`{"business_status":"retryable_failure","reason":"…"}`。完整契约见
仓库规范 [api/openapi.yaml](https://github.com/redtidev1918/TelePost/blob/main/api/openapi.yaml)。

## 审核管理 API（MCP/内部工具）

审核管理端点仅供专用 review token 或 owner token 使用；普通投稿 token 只有读取权限。
MCP sidecar 推荐设置 `TELEPOST_MCP_REVIEW_TOKEN`，并可通过
`TELEPOST_REVIEW_API_MODE=readonly` 禁止 **API token / MCP** 的 HTTP 写操作（无人值守自动化的
安全兜底）。Mini App 里的**人工审核**（reviewer/admin 通过签名会话 approve/reject/refetch）
不受该开关限制——那是明确的人工动作，仍受 RBAC 约束。完整配置见 [MCP 投稿审核](MCP_REVIEW.md)。

- `GET /api/v1/reviews`：待审核摘要列表，支持 `limit`、`cursor`
- `GET /api/v1/reviews/history`：审核历史（终态：published/rejected/failed/expired/superseded），
  按决定时间倒序、`updated_at` keyset 分页（`limit`、`cursor`）；与待审核队列共用同一个
  `ReviewService` 与持久化审核状态，仅供 reviewer/admin（Mini App「审核历史」页走同一路由）
- `GET /api/v1/reviews/{id}`：完整文本元数据和媒体索引
- `GET /api/v1/reviews/{id}/media/{index}?variant=preview`：受限图片预览
- `GET /api/v1/reviews/{id}/delivery-plan`：只读投递计划（Step 11：TelePost 自定媒体源策略）
- `GET /api/v1/reviews/policy`：管理员维护的 Markdown 审核规则
- `POST /api/v1/reviews/{id}/approve`：审核通过并发布（需人工明确确认）
- `POST /api/v1/reviews/{id}/reject`：拒绝，可附带有界 `reason`
- `PATCH /api/v1/reviews/{id}/spoiler`：发布前设置 spoiler

这些端点与 Telegram 审核按钮调用同一个 `ReviewService`，使用同一条条件 claim、
发布失败回退和幂等状态转换；OpenAPI 片段见 [`openapi.yaml`](openapi.yaml)。

## 审核状态

```text
pending ──批准──▶ publishing ──▶ published ──删帖──▶ deleted
   ├─拒绝────────────────────────▶ rejected
   ├─发布失败────────────────────▶ failed
   └─超时────────────────────────▶ expired
```

重抓替换成功时，旧稿进入 `superseded`，新稿成为同一审核链的 `pending` 链头。
旧稿的审核与编辑操作返回 `review_superseded` / `editorial_stale`，不会通知投稿人“已拒绝”。

批准/拒绝使用条件更新原子抢占，重复点击不会重复发布。管理员可在审核群切换剧透；
带 `target_id` 的 Pixiv 来源审核稿还可触发目标级重抓。TelePost 将请求发到独立 PixivFlow 的受认证手动入口；按钮返回“提交中”后，以审核群通知确认是否已受理。受理不等于下载或投稿成功，新稿到达时会再次进入审核队列。

## 发布布局

频道发布和审核预览共用同一布局：图片/视频相册 → GIF/音频 → 文档组；每组最多 10
个，caption 只在首条。大于 10 MiB 的本地图片会先压缩，失败才改按文档发送。
相册被明确拒绝时停止该批次，不再自动拆成单图；已确认批次保留，超时或网络错误须先核验是否已送达。
`CHANNEL_ALBUM_REPLY=discussion` 时，频道 root 保留首组图片 + 首组文件（图片在
前、文件在后），溢出图片/文件分别进入关联讨论组的图片串/文件串。小说投稿只把 TXT
document 作为下载附件，主贴优先使用真实封面、其次使用 fallback 卡片，生成失败时回退 TXT。
正文内嵌图片只渲染在 Telegraph 在线阅读页。

### 投稿文件类型限制

Bot、API 与 Mini App 使用相同的类型黑名单。命中扩展名或 MIME 的文件返回 HTTP 400 `blocked_file_type`；声明为图片或音频不能绕过检查。启用黑名单或白名单时，JSON `documents` 每项必须带 `filename`，缺失返回 `file_metadata_required`；既有 file_id 客户端应补齐文件名。类型检查不扫描文件内容，也不保证放行文件无病毒。
