# Telegram Mini App

Mini App 提供网页投稿、个人投稿历史、内容浏览、审核和管理功能。
它通过 TelePost HTTP API 操作业务，与 Bot 共用应用服务、持久数据、权限与审计。
先完成下面的配置与部署，再从真实 Telegram 入口验证登录和操作。

## 中英文界面

Mini App 默认跟随所属 Bot 的语言：`BOT_LANGUAGE=zh|en`，多 Bot 使用
`BOT1_LANGUAGE`、`BOT2_LANGUAGE` 等独立配置。修改后重启后端并重新打开 Mini App。
首页、投稿、个人历史、审核、编辑与管理界面都支持两种语言；投稿内容保留原文。

服务器在 `POST /api/v1/miniapp/session` 验证 `initData` 后返回非敏感字段
`bot_language`（`zh` / `en`）。旧服务器未返回时网页默认中文，语言不参与鉴权或业务判断。
前端使用 [react-i18next](https://react.i18next.com/latest)；附件管理器使用
[Uppy 官方语言包](https://uppy.io/docs/uppy/#locale)，保留现有 Uppy 上传状态与生命周期。
Bot 采用 [Python gettext](https://docs.python.org/3/library/gettext.html)，运行时无需翻译服务。

```text
Telegram
  ├── Bot      （quick actions / notifications / fallback）
  └── Mini App （rich submission + moderation UI）
          │
          └── TelePost HTTP API (/api/v1)   ← 唯一业务入口
                │
        ReviewQueueService / ReviewService / RefetchService
```

## 业务与认证边界

1. Mini App 是 presentation adapter；业务状态只在 TelePost domain/application/storage。
2. Bot 与 Mini App 共用同一组 command/service；禁止复制业务逻辑到前端或后端第二套。
3. 浏览器永不接触 Bot token、长效 TelePost admin token、PixivFlow service secret。
4. 前端从 `@telegram-apps/sdk` 读取原始 launch `initData`（WebApp bridge 仅兼容后备）；
   服务器用 `init-data-py` 验证，绝不信任 `initDataUnsafe` 身份。
5. 授权只认服务器（RBAC：submitter / reviewer / admin，reviewer 身份复用
   `ADMIN_IDS`/`OWNER_ID`，单一来源）。
6. Mini App deep link（`startapp=review_123`）只表达导航意图，不构成授权。

## 空间与导航（§mine-admin-split, §ia）

用户、审核员和管理员共用一个应用外壳，底部导航最多 5 项。
审核和管理各有自己的工作区。路由与底部导航来源是 `webapp/src/lib/navigation.ts` 的
`navigationForSpace(isReviewer, isAdmin)`，Tab 归属判定是同文件的 `isNavItemActive()`：

- **普通用户**（submitter）：`首页 | 热门 | 投稿 | 我的 | 更多`。
  第 5 项「更多」（`/more`）是账号 + 快捷入口 + 说明页。
- **reviewer**：`首页 | 热门 | 投稿 | 我的 | 审核`。
  「审核」是一个工作区（`/review`），内部用 `待处理 / 历史` 两个 Tab 切换
  （`/review` 与 `/review/history` 是同一页的两个状态），不再是两个一级页面。
  两个列表的附件数量包含媒体和文档。后台刷新遇到临时错误时，列表和详情会保留
  上次加载的内容并提供重试，详情中的审核操作会暂停到状态刷新成功。
  「编辑后发布」可以预览当前表单中的修改，点击「定稿」会先保存当前表单，再定稿该版本。
- **admin**：同样不超过 5 项；管理面板（`/admin`）是**二级工作区**，从「更多」或审核页头部
  的「更多」进入，永不占用第 6 个 Tab。

深层路由的归属：`/mine/:id`、`/mine/:id/editorial` 属于「我的」；`/review/:id`、
`/review/:id/edit`、`/review/history` 属于「审核」；`/post/:id`、`/hotweek` 属于「热门」；
`/admin` 不属于任何 Tab（高亮为空）。同一时刻只可能点亮一个 Tab。

服务端 RBAC 仍是唯一权威；Tabbar/路由只是把非授权表面藏起来，不能替代服务端校验。
新路由必须走 `navigationForSpace`，禁止各页面自拼底部导航。返回行为统一：一级页面用
BottomNav，二级及以下只用 Telegram BackButton，页面内不再重复放「返回」按钮。

管理面板（`/admin`）本身仍是四个分区，对应 `/api/v1/admin/*`：

- 运行状态（`GET /admin/status`，30 秒轮询）
- 运行策略（`PATCH /admin/policy`，仅 `chat_review` / `show_submitter` 两个开关——
  `miniapp_review` 刻意只留 Bot 侧，避免面板把自己锁在外面）
- 角色管理（`/admin/roles` 持久化绑定增删，env 引导的管理员不在此列）
- 黑名单（`/admin/blacklist` 增删）

所有变更均由服务端审计；移除操作可逆（重新授予 / 解除拉黑），故无二次确认弹窗。

### 公开内容浏览（§miniapp-content）

首页与「热门」是轻量内容消费入口，与 Bot 的 `/hot` / `/hotweek` 共用同一个
`telepost/application/hot.py` 的 HotService（Bot 与 Mini App 禁止各自实现热榜查询）：

- 排序 SSOT：`heat_score DESC, publish_time DESC, message_id DESC`；周榜复用
  `telepost.domain.hot.week_start_utc()`；Mini App 分页用 keyset cursor，Bot 分页用 OFFSET。
- 公开 DTO（`hot_post_payload`）永不包含 `file_ids`、`user_id`、`username`、caption；
  `views` / `forwards` 是 Bot API 读不到的字段，界面不展示假指标。
- API（均要求 `kind=user` Mini App 会话，service/API principal 返回 403）：
  `GET /api/v1/posts/hot`、`GET /api/v1/posts/{message_id}`、
  `GET /api/v1/posts/{message_id}/media/{index}?variant=thumbnail|preview|original`。
- 媒体端点只读 `published_posts`（绝不触碰 `pending_reviews`），服务端代理 Telegram 文件并
  受 20MB 下载预算约束；`Cache-Control: private`，浏览器不接触 file_id。
- 开关：`MINIAPP_CONTENT_ENABLED`（默认 `true`）。关闭时内容 API 返回 404，
  前端静默隐藏热门区块，投稿与审核完全不受影响。

### 预览与发送边界（§preview-ux）

- **Mini App 用户空间**：附件与文字先在本端构建附件预览（Uppy 本地媒体预览）。caption
  由服务端真实频道 formatter 生成并原样渲染，预览页提供「返回修改」与「提交审核」两个
  出口——用户确认前可任意增删/改动附件与文案，不产生任何侧写（不上传、不发 Telegram 消息）。
- **私聊预览**：首次进入预览时，把已选素材以真实 Telegram 媒体发送一次，再用
  **同一个频道 caption formatter** 发送文字控制消息（直发按钮「确认发布」、需审核按钮
  「提交审核」）；再次刷新不重复发送媒体。
- 两个入口是两个独立 Attachment Preview 实现，caption 使用同一真相源；业务/审核走同一条
  `submissions` / `pending_reviews` 管道。禁止把 Mini App 状态搬进聊天，也禁止在前端另造
  第二套 caption。

## 配置

| 变量 | 说明 | 示例 |
| --- | --- | --- |
| `MINIAPP_ENABLED` | 是否启用 Mini App surface（不影响 Bot） | `true`（默认启用；仅显式 `false`/`0`/`no`/`off` 关闭） |
| `MINIAPP_SESSION_SECRET` | Mini App session 签名密钥（≥32 字符，独立随机） | 生产 secret |
| `MINIAPP_SESSION_TTL` | session 生命周期秒数（默认 1800，上限 43200） | `1800` |
| `MINIAPP_PUBLIC_URL` | Mini App 公开 URL（chat 菜单按钮 / Inline Web App 按钮 / 频道 footer 的入口）；为空回退 `<WEBHOOK_URL>/app/` | `https://telesubmit.example.com/app/` |

显式 `MINIAPP_ENABLED=false` 只关闭 Mini App surface；Bot 与 API 完全不受影响，
这是上线安全开关（§152-§153）。
注意：Bot 侧入口开关（`config/settings.MINIAPP_ENABLED`）与 session 认证开关
（`telepost/miniapp/auth.init_data_enabled()`）共用同一份契约——**默认启用，仅显式关闭**。
当前投稿界面按审核流程工作；`MINIAPP_REVIEW_REQUIRED` 内置默认即为 `true`，且与 API 审核开关相互独立。

### 入口模型（§miniapp-entries，生产回归 m16459 后）

Mini App 的**认证需求**决定了入口类型：前端必须在 launch `initData` 里拿到
Telegram 用户身份才能创建 session，而不同的 Telegram 入口传递身份的能力不同：

1. **chat 菜单按钮（MenuButtonWebApp）—— 认证可靠入口之一**。
   它是 Bot API 的菜单按钮类型之一；菜单按钮的 WebView 会向 Mini App 注入 launch
   `initData`，前端可据此建 session。`main.py` 的 `setup_bot_commands()` 在
   `MINIAPP_ENABLED && MINIAPP_PUBLIC_URL` 时挂
   `MenuButtonWebApp(text='📱 Mini App', web_app=WebAppInfo(url=_miniapp_url()))`；
   未启用或缺 URL 时回退 `MenuButtonDefault`。
   **边界**：`setChatMenuButton(MenuButtonWebApp)` **并不**创建 Telegram 的
   "Main Mini App"。`t.me/<bot>?startapp=` Deep Link 能否直接启动 app 取决于
   BotFather 单独配置的 Main Mini App（见下节），与本调用无关。
2. **Inline Web App 按钮（键盘按钮 → 回复 / `?start=miniapp`）—— 认证可靠**。
   Inline 消息的 `web_app` 按钮会向 Mini App 注入用户身份。
   私聊主入口这样实现：Reply Keyboard 显示一个**普通文本**「📱 Mini App」按钮
   （`Keyboards.main_menu()`，绝不用 `KeyboardButton.web_app`），点击后由
   `handle_menu_shortcuts` 回复 `Keyboards.miniapp_launch()`（Inline Web App 按钮）。
3. **Reply Keyboard 的 web_app 按钮 —— 禁止用于认证入口**。Reply Keyboard 的
   WebApp 走 `keyboardButtonSimpleWebView`，**不向 Mini App 传递 Telegram 用户身份**，
   前端 `initData` 校验必然失败并显示「请在 Telegram 中打开」。永远不要把
   `KeyboardButton(..., web_app=...)` 作为认证入口。

## 构建

```bash
cd webapp
npm ci
npm run typecheck && npm run lint && npm test
npm run build        # → webapp/dist/
```

`npm run generate:api` 从 `api/openapi.yaml` 重新生成 TypeScript 类型
（`webapp/src/api/generated/schema.d.ts`，作为 prebuild 钩子运行）。

## 部署（同域托管，§68-§69）

镜像构建 `webapp/dist/`，TelePost 在同域 `/app/` 提供静态资源并通过
`/api/botN/v1/` 路由各 Bot API。

1. 构建 `webapp/dist`。
2. 确认镜像包含 dist，`/app/` 与 `/api/botN/v1/health` 可访问。
3. 配置 `MINIAPP_ENABLED=true` + `MINIAPP_PUBLIC_URL`（或设 `WEBHOOK_URL` 以使用 `<WEBHOOK_URL>/app/` 回退）+ `MINIAPP_SESSION_SECRET` + `MINIAPP_SESSION_TTL`。
   `Keyboards._miniapp_url()` 在 `MINIAPP_ENABLED && MINIAPP_PUBLIC_URL` 都成立时才渲染
   入口（`ui/keyboards.py`）；缺 `MINIAPP_PUBLIC_URL` 会静默不出现入口。
4. 私聊主入口：Reply Keyboard 的「📱 Mini App」是**普通文本按钮**（简单 WebView
   不携带用户身份），点击后 Bot 回复一个 Inline Web App 按钮进入 authenticated
   Mini App；命令通过输入 `/` 使用。chat 菜单按钮在启用 Mini App 时挂
   `MenuButtonWebApp`（一个认证可靠的菜单入口，`main.py` 内 `setup_bot_commands`）。
   如需 `?startapp=` 深链直接启动 app，必须在 BotFather 单独配置 Main Mini App。
5. 频道 footer：设置有效的 `CHANNEL_FOOTER_LINK` 并启用 `MINIAPP_SUBMIT_CTA` 后，
   默认使用 `?startapp=miniapp` 直达 Main Mini App，需要先完成 BotFather 配置。
   配置 `MINIAPP_SHORT_NAME` 后使用 `https://t.me/<bot>/<short_name>?startapp=submit`。
6. **Main Mini App（Deep Link 前提）**：`t.me/<bot>?startapp=` 只在 BotFather
   为该 bot 配置了 **Main Mini App** 时才直接启动 app。在 BotFather 的
   `/mybots → <bot> → Mini App/Bot Settings` 设置自己的 HTTPS 应用地址；
   多 Bot 分别使用 `https://<host>/app/?bot=botN`。没有配置 Main Mini App 时，
   使用 Bot 私聊菜单或 Inline Web App 按钮；链接只提供导航，不含会话凭据。
7. 健康检查 `/api/v1/health` 返回 `miniapp_review_required`（`utils/api_server.py`，不是
   `miniapp_enabled`）；`miniapp_enabled` 不单独暴露，运行态仅能从 Telegram 真机菜单实际打开确认。

静态资源 HTTP 200 只是传输检查；上线验收需从真实 Telegram 菜单打开，
确认 session、`/me`、首页、审核队列和一次审核操作。

### CSP（§71）

实现依据为 [W3C CSP](https://www.w3.org/TR/CSP/) 与
[aiohttp middleware](https://docs.aiohttp.org/en/stable/web_advanced.html#middlewares)。
复用既有 aiohttp 响应层，不引入独立代理或第二套静态服务器；保留 TelegramUI 的
内联样式及 Uppy 的 blob 媒体，脚本和 API 请求仅允许同源。

由 `utils/security_headers.py` 的 `security_headers_middleware` 对 webhook / polling 两个
aiohttp 应用统一挂载，`/app` 与 `/app/*` 返回：

```text
default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline';
img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self';
connect-src 'self'; worker-src 'self' blob:; object-src 'none';
base-uri 'none'; form-action 'self';
frame-ancestors 'self' https://*.telegram.org
```

- 不使用 `script-src *`，也不使用 `unsafe-eval`；前端无 inline script、无 `eval`/`new Function`。
- 必须保留 `blob:`（本地预览用 `URL.createObjectURL`）与 `data:`（CSS 内联 SVG），
  否则图片/视频预览会被拦截；`media-src` 不能省略。
- `frame-ancestors` 允许 Telegram Web 客户端继续内嵌；**故意不发** `X-Frame-Options`，
  它无法表达该白名单，`SAMEORIGIN` 会直接破坏 web.telegram.org 内嵌。
- 同一中间件还发送 `X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、
  最小化 `Permissions-Policy`（保留 camera/microphone/display-capture 给自身，Uppy 摄像头与
  屏幕捕获需要）。媒体下载处理器自带的 `Content-Security-Policy: sandbox` 优先，不会被覆盖。
- 回归测试：`pytest tests/test_security_headers.py`（响应头与指令、sandbox 不被覆盖）。
- 浏览器回归：在 `webapp/` 执行 `npm run build` 后运行
  `npx playwright test -c playwright.csp.config.ts`；生产 HTTP wiring 提供构建产物与 CSP，
  Telegram bridge 与 API 使用测试夹具，验证登录引导、本地图片预览、提交及审核导航。
  该测试不替代真实 Telegram WebView 的登录和审核验收。

### 安全要点

- session token 只存在于内存，浏览器刷新后重新 `POST /miniapp/session` 引导（§12, §108）。
- 审核 mutation 全部 `_review_auth`（server-side RBAC），普通用户 curl 获得 403（§14）。
- 投稿内容一律按不可信文本渲染；唯一的 `dangerouslySetInnerHTML` 用于服务端生成的
  Telegram 预览 HTML（`SubmitPage.tsx`），输入来自 TelePost 自己的 caption formatter（§52）。
- 外链仅允许 `http/https`（表单与展示两侧都过滤，§53）。
- 上传继续复用 TelePost 的 size/type/filename 校验与服务端 multipart 流（§54）。
- 所有破坏性操作审计 `surface=mini_app`，与 Bot 的 `surface=telegram_bot` 可区分（§56, §146）。

## 测试

- Python：`pytest tests/test_miniapp_*.py tests/test_refetch.py`（auth tamper、RBAC 矩阵、
  endpoint 契约、refetch 状态机）。
- WebApp：`cd webapp && npm test`（Vitest + Testing Library：AuthProvider、ReviewDetail mutation）。
- Visual：`cd webapp && npx playwright test e2e/visual.spec.ts --project=mobile` 保留五条主路由的
  截图契约；语义 E2E 仍由 `miniapp.spec.ts` 负责。
- 完整回归：`pytest -q`（全量）+ `cd webapp && npm run typecheck && npm run lint && npm test && npm run build`。

## 已知边界

- 大文件/弱网二期再评估 Uppy+Tus resumable；当前 multipart + 幂等键已覆盖
  iOS/Android WebView 常规场景（§21-§23 评估结论：50MB 单文件 / 500MB 累计上限内
  不需要 Tus）。
- 审核队列第一版用 15s polling，不引入 WebSocket/SSE（§37）。
- Attachment Menu 不在本轮上线前置（Bot API 限制），deep link 已覆盖直达入口（§171）。

## 前端组件职责

- Telegram 平台能力（viewport/safe-area/launch data）来自 `@telegram-apps/sdk`；
  TelegramUI 负责通用视觉组件（Tabbar/Section/Cell/Badge…）。
- 附件状态（选择/限制/去重/移除/进度/错误）由 Uppy 通过官方 `@uppy/react`
  integration 负责；TelePost 只保留「一次 multipart + 稳定幂等键」的提交 adapter。
  禁止重回 imperative Dashboard 挂载或自写文件管理器。
- 底部导航不覆盖内容：`.page` 是唯一滚动区，预留运行时测量的 Tabbar 高度
  （`--app-tabbar-reserve`）+ SDK safe area；不硬编码设备偏移。
- `我的投稿` 同时显示审核记录和「直接发布的投稿」。审核记录按审核链合并重抓代际，
  `/me/submissions/{id}` 提供本人详情。直发档案有明确的投稿者归属，或可从发布通知
  中核实归属时，`/me/direct-publications` 返回记录和频道入口。服务稿不出现在个人历史中。
- 隐藏审核历史（`DELETE /me/submissions/{id}`）：仅隐藏自己的已终态审核记录，
  从列表/详情隐藏，不触碰审核队列、已发布频道消息与审计；
  `preparing / pending / publishing` 不允许删除。
