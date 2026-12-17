# 点指接入 Lexmount：媒体账号托管与多平台发布

用 Lexmount 云浏览器和 Browser Agent，在自己的产品里为企业客户实现「扫码绑定媒体账号、代发内容、拿到发布结果」。本仓库包含：

- **解决方案文档**：[`docs/solution.html`](docs/solution.html)（下载后用浏览器打开），也可在线查看 https://yours.lexmount.com/artifact-site/s/KVKhos293WHu 。包括接入方案、测试方法、参考平台、分工与合作约定。
- **参考实现**：下面的代码，对应文档中的每一步，可直接对照改造。

## 参考实现

本目录对应文档「媒体账号托管与多平台发布：接入解决方案」，演示如何在自己的产品里用 Lexmount 云浏览器托管客户的媒体账号登录态，再用 Browser Agent 代发稿件。它是参考代码，不是可直接上线的服务：没有用户体系、数据库和任务队列，这些由接入方按自己的架构实现。

Python 3.10+。

## 环境变量

| 变量 | 用途 | 默认值 |
| --- | --- | --- |
| `LEXMOUNT_API_KEY` | 项目 API Key（SDK 与 Browser Agent 共用） | 必填 |
| `LEXMOUNT_PROJECT_ID` | 项目 ID | 必填 |
| `LEXMOUNT_BASE_URL` | 云浏览器服务地址；SDK 的 `base_url`，也作为 Browser Agent 请求头 `BASE-URL` | `https://api-beijing.lexmount.cn` |
| `BROWSER_AGENT_URL` | Browser Agent 网关，代码会补上 `/v2/browser-agent` | `https://api.lexmount.cn` |
| `BROWSER_AGENT_TIMEOUT` | 每次网络读写的超时秒数（可选） | `15` |

密钥只放在服务端环境里，不要写进代码或下发给前端。

```bash
pip install -r requirements.txt
python3 -m playwright install chromium   # 只用于 connect_over_cdp，不在本地启动浏览器
```

## 文件与文档步骤对应

| 步骤 | 文件 | 说明 |
| --- | --- | --- |
| 1. 为每个客户的每个平台建一个 Context | `contexts.py` | `create_context(customer, platform)` 创建 Context 并写入 metadata `customer`、`platform`；`delete_context` 删除（解绑账号时用）；`wait_context_available` 等待写锁释放 |
| 2. 扫码登录 | `contexts.py`、`login_relay.py`、`login_relay.html`、`login_relay.js` | `open_login_session` 开读写会话，`open_login_page` 打开平台登录页；`login_relay.py` 把画面转发给客户、把客户的点击/拖动/按键回传；客户点「登录完成」后关闭会话，登录态存进 Context |
| 3. 判断是否已登录 | `login_check.py` | 按 `platforms.json` 里的规则只读判定，返回 `logged_in` 或 `unknown` |
| 4. 发布 | `publish.py` | 构造发布指令，`POST /v2/browser-agent/runs`（无图 JSON，有图 multipart），支持「只填不发」 |
| 5. 结果与人工验证 | `publish.py` | 轮询 `GET /runs/{id}`、解析回执、提取作品链接、`interventions/{id}/complete`、`cancel` |
| 平台规则 | `platforms.json`、`platforms.py` | 12 个平台的登录入口、已登录判定规则、发布页、发布指引；`platforms.py` 负责加载和校验 |

## 运行

### 1. 创建 Context

```python
import contexts
context_id = contexts.create_context('customer-001', 'weibo')   # 自行保存 (customer, platform) -> context_id
```

同一个 Context 同一时间只能有一个读写会话。登录会话关闭后、发布开始前，先调 `contexts.wait_context_available(context_id)`，否则 Browser Agent 会因为拿不到写锁返回 `context_locked`。

### 2. 扫码登录窗口

```bash
python3 login_relay.py --platform weibo --context <context_id>
# 输出 Login window: http://127.0.0.1:8765/view/<token>/
```

把这个地址给客户打开（正式环境请放在自己的登录态和 HTTPS 后面，见「限制」）。页面行为：

- 画面：默认每约 0.65 秒拉一张 JPEG 截图（`/frame`）。如果浏览器支持 WebCodecs（`VideoDecoder`）并且页面运行在安全上下文（HTTPS 或 `localhost`），会尝试 H.264 实时画面（`/stream`，云端 `Lexmount.startScreencast`），失败或不支持时自动回到截图。
- 操作：点击、滚轮、拖动（按客户自己的轨迹和时间重放，用于滑块等需要人手完成的验证）、文字输入、Enter/Tab/Backspace/Escape，通过 `Input.dispatchMouseEvent` / `Input.dispatchKeyEvent` / `Input.insertText` 回传。一次只发一个操作，失败不自动重发。
- 只显示平台域名下的 https 标签页；CDP 地址只在服务端，接口只返回图片和标签页标题。
- 点「登录完成」：服务端先按规则只读判断是否已登录，再关闭会话（登录态写入 Context），然后等待 Context 可用，返回 `{"login": "logged_in"|"unknown", "saved": true|false}`。窗口 20 分钟后自动关闭。

先用一个公开页面试通转发（不需要 Context）：

```bash
python3 login_relay.py --demo-url https://example.com
```

### 3. 判断登录

```python
import login_check
state = login_check.known_login_state('weibo', session_id)   # 'logged_in' 或 'unknown'
```

只读：只连接已经打开的标签页执行规则，不点击、不导航、不读 Cookie。`unknown` 不等于掉线，可能只是页面没加载完。百家号、网易号、简书、易车号目前没有元素规则，总是返回 `unknown`；可以传入 `vision=` 回调接自己的视觉模型做兜底（默认关闭；截图会先遮住输入框和二维码）。

### 4–5. 发布

```bash
python3 publish.py --platform weibo --context <context_id> --title "标题" --body "正文"
python3 publish.py --platform xiaohongshu --context <context_id> --title "标题" --body "正文" --image 1.jpg --image 2.png
python3 publish.py --platform toutiao --context <context_id> --title "标题" --body "正文" --fill-only   # 填完停止，不点发布
```

代码调用：

```python
import publish
agent = publish.BrowserAgent()
key = publish.new_idempotency_key()          # 先和稿件一起存好，再发请求
run_id = agent.create_run('weibo', context_id, '标题', '正文', key, images=[('1.jpg', 'image/jpeg', data)])
result = agent.wait(run_id, on_intervention=lambda i: notify_user(i['url']))
```

请求格式：

- 请求头：`Project-Id`、`API-Key`、`BASE-URL`、`Idempotency-Key`（`[A-Za-z0-9._:-]{8,128}`）。
- 无图：`Content-Type: application/json`。
- 有图：`multipart/form-data`，字段 `request`（JSON）后跟按顺序排列的多个 `files`。每篇最多 20 张，单张不超过 5 MB，只接受 PNG/JPEG（按文件头校验）。

`result['status']` 的含义：

| 状态 | 含义 | 接入方应做什么 |
| --- | --- | --- |
| `published` / `submitted` | 拿到平台回执（`receipt`），`submitted` 表示平台已接收或审核中 | 记录回执；`post_url` 是从回执中识别出的作品链接，可能为空 |
| `filled` | 只填不发模式填好了 | 让客户在平台上自行检查并发布 |
| `waiting_for_human` | 平台要求扫码或验证码 | 把 `intervention.url` 给客户处理，完成后调 `complete_intervention` |
| `failed` | 确认没有提交；`detail` 有原因（未登录、需要配图、账号需先完成设置、Context 被锁等） | 按原因处理后可重新发起（新的稿件记录、新的 Idempotency-Key） |
| `unknown` | 结果不确定，可能已经提交 | **不要重发**；去平台作品管理页（`platforms.json` 里的 `works_url`）核实 |

幂等规则：

- 只有拿到回执才算成功。点过提交按钮后失败的任务一律报 `unknown`。
- `create_run` 抛 `MutationUncertain`（超时、5xx、408、响应缺 run ID）时，请求可能已生效：用**同一个** Idempotency-Key 和完全相同的请求体重放（网关在 7 天内会返回同一个 run），或者用已知的 run ID 继续轮询。不要换新 Key 重发。
- 其它 4xx 抛 `GatewayError`，说明请求被拒绝、未生效。
- `cancel` 和 `complete_intervention` 的 Key 由路径计算得出，重试是安全的。

## 测试

```bash
python3 -m unittest
```

全部使用 mock，不访问网络：multipart 编码、图片限制、幂等键校验、请求头、结果解析（含「提交后失败 → unknown」）、只填不发、作品链接识别、平台规则加载与越界校验、拖动/点击/按键转换、H.264 协商与帧头解析、中转 HTTP 接口（不泄露会话信息、拒绝非 JSON 和跨源 POST）。

## 限制

- `login_relay.py` 是演示用的单进程服务：窗口登记在内存里，默认只监听 `127.0.0.1`，没有用户鉴权。正式接入时需要放到自己的登录体系和 HTTPS 后面，并把窗口与客户、Context 绑定；访问地址里的 token 是唯一凭证，不要写进日志。
- H.264 画面依赖浏览器 WebCodecs 和安全上下文（HTTPS 或 localhost），以及云浏览器侧提供 `Lexmount.getCapabilities` / `startScreencast`；任一不满足就只用截图。中间经过 nginx 等反向代理时需要关闭缓冲（服务端已发送 `X-Accel-Buffering: no`）。
- 已登录判定规则和发布指引是 2026-12 的观察结果，平台改版后可能失效；`platforms.json` 是数据，可以直接更新，`platforms.py` 会校验所有地址仍在平台域名内。百家号、网易号、简书、易车号的发布指引尚未用真实账号验证过。
- 内容审核：稿件或结果未通过审核时，目前对外返回 `error.code=internal_error`（结果被拦时 `stop_reason=blocked`，提交内容被拦时 `error.details.internal_code=runtime_rejected`），应按「内容未通过审核」处理，修改内容后再提交，不要原样重试；同时兼容 `content_moderation_blocked`、`moderation_unavailable`。
- 登录判定只是辅助：真正发布时 Browser Agent 会在发布页再确认一次登录（指令里的 preflight），确认不了就停止并返回 `login_unconfirmed`。
- 本实现不包含任何绕过平台风控的手段：不修改设备指纹、不切换 IP 或 UA、不自动识别验证码、不调用平台私有接口。扫码和验证码一律交给客户本人在转发窗口或人工处理窗口里完成。
- 发布会话的 Browser Agent 托管版目前不接受 `model`、`recording_persistent` 等字段，本实现不发送它们。有图请求已在 cn 环境实测：20 张、单张接近 5 MB 可以全部按顺序上传。平台会按上传顺序把文件重命名为 `1.png`、`2.png`……，不要依赖原文件名。

## 许可

本项目以 [Apache License 2.0](LICENSE) 开源。
