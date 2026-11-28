# 内部设计：聊天投稿状态机

## 状态与入口

`handlers/conversation.py` 注册唯一的 `ConversationHandler`：

```text
私聊发送或转发附件；也可用 /submit 或“开始投稿”
        │
        ▼
UPLOAD ──「预览投稿」或 /done_media ────▶ PREVIEW
  ▲                                      │   │
  └──────────── 补充媒体 ────────────────┘   ├─ 确认 → 发布/审核
                                             └─ 编辑 → EDIT → PREVIEW
```

状态常量在 `models/state.py`；处理器分别位于 `handlers/upload.py`、
`handlers/preview_handlers.py` 和 `handlers/publish.py`。
草稿缺少标签时，「填写标签」从 UPLOAD 直接进入 EDIT，保存标签后显示预览。
在上传、编辑或预览中点底部菜单的「开始投稿」，会恢复原草稿并重新显示继续操作的按钮。
以最近一次回复或预览的按钮为准。旧按钮提示用户重新打开草稿，不能编辑、取消或提交当前草稿。

## 持久化边界

- 投稿字段的真相是 SQLite `submissions` 行；读写集中在 `utils/submission.py`。
- 自动入口在同一个事务内建草稿、追加首个附件、写入简介和标签；以 Telegram
  Update ID 去重。相册各成员和继续发送的附件追加到同一草稿。
- ConversationHandler 状态由 `PicklePersistence` 保存到数据库同目录的
  `persistence.pickle`，正常重启和发版后可以恢复会话。
- `SESSION_TIMEOUT` 到期后会清理过期会话；恢复能力不等于永久保留。
- 多 Bot 为每个 Bot 使用独立的 `data/botN/`，数据库与 persistence 不共享。

## 消息归类与发布

`utils.submission.classify_message()` 是媒体/文档归类的唯一实现。发布与审核预览共用
`handlers.publish.deliver_items_to_chat()`：图片/视频按最多 10 个分组，GIF、音频和
文档按类型发送，后续消息回复上一段，caption 只放在首条。

## 审核发布与失败恢复

`pending_reviews` 状态机（聊天投稿确认、API/PixivFlow 投稿都汇入）：

```text
pending ──点「发布」──▶ publishing ──成功──▶ published
   ▲                       │
   │                       └──失败──▶ failed ──点「重试发布」──▶ publishing
   └──────────────── pending/failed 都可被 approve 重新认领
```

- 认领用一条 `UPDATE ... WHERE id=? AND status IN ('pending','failed')` 完成，
  并发点击只有一个能抢到。
- **僵尸解锁**：发布中途进程崩溃会把行卡在 `publishing`。approve 的认领 SQL 额外
  允许 `status='publishing' AND now-updated_at > PUBLISHING_STALE_SECONDS`
  （默认 300s）被重新认领，重启后点「重试发布」即可恢复，无需手改数据库。
- 发布失败时控制消息重挂键盘，主按钮标为「🔄 重试发布」（callback 仍是
  `review_approve`，对 `failed` 行可重入）。

## `discussion` 多图发布编排

`CHANNEL_ALBUM_REPLY=discussion` 时，`deliver_items_to_chat()` 进入
`_deliver_discussion()`（委托给共享 `DiscussionStrategy`），分阶段，**每一步发出的
消息都登记，root 失败重试，overflow 失败保留 root**：

1. **频道 root**：首组图片 + 首组文件（图片在前、文件在后，文件回复最后一张图）。
2. **等自动转发锚点**：分别等待图片 root 与文件 root 的自动转发（Webhook 入队前
   `capture_discussion_forward()` 抓 `is_automatic_forward` 更新）。Telegram 把
   讨论线程锚定在每个根 media group 的**首条消息**，因此等待的是首条而非成员末条。
3. **分族 overflow**：溢出图片回复图片锚点，溢出文件回复文件锚点。

失败语义（`DiscussionPublishError`）：

- **root 未确认失败**（发送失败 / 响应丢失且反查不到自动转发）：按已确认消息保守
  处理并允许**自动重试一次**；响应丢失时会先查 `_recent_forwards` 确认是否已落地。
- **overflow 失败/响应丢失**（`uncertain=True`）：保留已确认的频道 root（不删除），
  也**不整组重跑**；overflow 按可确定部分回滚，提示人工核对对应评论串。只有这种
  情况需要人看。

回滚删除容忍「消息已不存在」（视为成功）；删不净则升级为 `uncertain` 交人工。

## 修改规则

改状态机时至少跑：

```bash
./.venv/bin/python -m pytest -q --no-cov -o log_cli=false \
  tests/test_conversation_flow.py tests/test_run_mode.py tests/test_shutdown.py
```

## 私聊投稿 UX 约定

以下文案/交互约定有测试锚定（`tests/test_upload.py`、
`tests/test_preview_pagination.py`），改动时同步更新：

- 私聊收到支持的媒体或文件时，自动建草稿。回执显示草稿中的附件数量，引导用户发完后点「填写标签」或「预览投稿」。
- 附件说明在简介为空时自动填入。Telegram 标记的 `#标签` 与现有标签合并并去重。
  标题、简介和链接可在预览中修改或留空。提交至少需要一个附件和一个标签。
- 预览文字与真实频道 caption 同源（`channel_caption()`）；文档文件名不再另造列表。
  操作按钮与 `chat_disposition()`（直发 vs 先审核）一致，直发显示「确认发布」，
  需审核显示「提交审核」。
- 提交后的回执分别进入「审核队列」或「发布成功」，并在私聊中提示
  「请留意私信通知 / 欢迎再次光临」。

## 聊天 vs Mini App 预览的边界

- **聊天（私聊）预览是本机器人的真实渠道预览**：首次进入预览时，
  机器人会把已传的媒体/文件**以真实 Telegram 媒体**再次发进私聊（照片合并成相册、
  video/animation/audio/document 单独发送），随后附一条文字+按钮的控制消息。
  每次投稿只发一次（`preview_media_sent` 标记），后续编辑刷新只改文字控制消息，
  不会重复叠加媒体。
- **Mini App 附件预览是浏览器端本地预览**（`URL.createObjectURL` + `SubmissionMedia`），
  不产生任何 Telegram 消息；caption 由服务端 `/submissions/preview` 用 `channel_caption()`
  生成，前端原样渲染，不再另拼字段。
- 两者是**两个独立入口、两种预览实现**，业务/审核走同一条
  `submissions`/`pending_reviews` 管道；不要在聊天预览里搬运 Mini App 状态，也不要在
  Mini App 里伪装成聊天预览。
