# doubao2api

把豆包的对话接口封装成 OpenAI 兼容网关：单进程同时提供 **号池对话**（`/v1/pool/*`）、**管理控制台**（`/`）和 **多模态网页反代**（`/v1/*`，图片 / 视频 / 音乐 / 文件）。

- 一个账号的 Cookie 同时支持 **网页对话** 和 **工作模式**（同一端点、同一会话，按请求切换）
- 多账号号池调度（会话粘性、冷却、鉴权失败停用、大请求预算）
- 控制台内完成 Cookie 获取、手机号登录、Cookie 保活、每日签到、模型管理、在线测试
- 浏览器后端默认复用本机 Chrome 的调试端口（`9366`），可改端口，也支持回退内置 Chromium

## 快速开始

```bash
python3 -m pip install -r requirements.txt
cp config.example.json config.json      # 按需修改
python3 main.py -config config.json     # 监听 127.0.0.1:8800
```

打开 <http://127.0.0.1:8800/> 进入控制台：先在「密钥」页生成一个 `sk-...` 密钥，再到「账号」页把豆包账号入池。

### 调用示例

```bash
# 工作模式（config 默认开启 work_mode.enabled=true 时可省略 work_mode）
curl -s http://127.0.0.1:8800/v1/pool/chat/completions \
  -H 'Authorization: Bearer <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","work_mode":true,"messages":[{"role":"user","content":"你好"}]}'

# 网页对话（同一个账号、同一份 Cookie，只多一个字段）
curl -s http://127.0.0.1:8800/v1/pool/chat/completions \
  -H 'Authorization: Bearer <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","work_mode":false,"messages":[{"role":"user","content":"你好"}]}'
```

Python SDK：

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8800/v1/pool", api_key="<你的密钥>")
resp = client.chat.completions.create(
    model="deepseek-v4-flash", messages=[{"role": "user", "content": "你好"}],
    extra_body={"work_mode": False},   # 不传则用配置默认值
)
```

## 两种模式，同一个账号

| 模式 | `work_mode` | 说明 |
|---|---|---|
| 网页对话 | `false` | 豆包网页版普通对话 |
| 工作模式 | `true` | 办公 / Agent 模式，带 `bot_id`、`mode_id`、上下文窗口等参数 |

- `work_mode` 可放在请求顶层，或放在 `metadata.work_mode`；不传时取 `config.json` 的 `work_mode.enabled`。
- 请求里给的 `work_mode` 优先生效，不需要改配置或重启。
- 会话按模式隔离（网页对话与工作模式不共用同一个上游会话 ID）。
- 纯 API 模式下不会下发本地桌面任务参数，并会在首轮附带约束文本，避免模型去调用豆包内置沙箱/本地设备而卡住。

## 模型清单

`/v1/pool/models` 返回 `models` 中的模型（含 `context_length` / `max_tokens`）。`model_aliases` 把友好名称映射到豆包 `model_item_key`，`model_params` 记录显示名、`item_id`、倍率与上下文窗口。

| 名称 | 显示名 | 倍率 | 上下文 |
|---|---|---|---|
| `auto` | 自动 | 免费 | 256k |
| `doubao-2.1-lite` | 豆包 2.1 Lite | 限时 0.01x | 256k |
| `doubao-2.1-pro` | 豆包 2.1 Pro | 0.65x | 256k |
| `deepseek-v4-flash` | DeepSeek V4.1 Flash | 限时 0.01x | 300k |
| `deepseek-v4-pro` | DeepSeek V4 Pro | 0.46x | 300k |
| `kimi-k3` | Kimi K3 | 1.48x | 300k |
| `kimi-k3.1-pro` | Kimi K3.1 Pro | 0.95x | 300k |
| `kimi-k3.1-pro-fast` | Kimi K3.1 Pro 高速 | 1.44x | 300k |
| `glm-5.3` | GLM 5.3 | 0.80x | 300k |
| `glm-5.3-flash` | GLM 5.3 Flash | 0.08x | 300k |
| `doubao-2.2-turbo` | 豆包 2.2 Turbo | 限时 0.05x | 256k |
| `qwen-4-max` | Qwen 4 Max | 0.47x | 300k |
| `glm-5.4` | GLM 5.4 | 0.80x | 300k |
| `qwen-3.8-max` | Qwen 3.8 Max | 0.74x | 300k |
| `qwen-3.8-flash` | Qwen 3.8 Flash | 0.05x | 300k |
| `minimax-m4` | MiniMax M4 | 0.38x | 300k |
| `minimax-m4-fast` | MiniMax M4 高速 | 0.76x | 300k |
| `mimo-v2.6-pro` | MiMo V2.6 Pro | 0.07x | 300k |
| `mimo-v2.6-flash` | MiMo V2.6 Flash | 0.03x | 300k |
| `step-5` | Step 5 | 0.38x | 300k |

模型倍率与上架情况以豆包页面为准，可在 `model_params` 里自行调整。

## 账号入池（控制台「账号」页）

1. **Chrome 控制台一行**：在已登录的 `doubao.com` 页面按 F12 → Console，粘贴控制台给出的脚本并回车，Cookie 自动进剪贴板，回到控制台粘贴保存（`sessionid` 为 HttpOnly 时控制台读不到，请用下一种）。
2. **Copy as cURL**：Chrome Network 里右键任一 doubao 请求 → Copy → Copy as cURL，粘贴提取。能带上 HttpOnly 的 `sessionid`，最稳。
3. **手机号登录**：点「启动 Chrome」→ 在弹出的窗口里选手机号登录并输入验证码（短信由豆包下发，本程序不发短信、不代过验证码）→ 点「检测并抓取」入池。登录态保存在 Chrome profile 中，下次免登。
4. **本机命令**：`curl -s -X POST http://127.0.0.1:8800/api/accounts/from-browser`（需浏览器后端已登录）。

账号入池后会自动补齐脱敏手机号（如 `151****0098`）与昵称，显示在账号页、号池页和概览页。

## 浏览器后端（Chrome 9366）

默认连接本机 Chrome 的调试端口 `http://127.0.0.1:9366`，直接复用现有 Chrome，不额外占用一份 Chromium。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DOUBAO_CDP_URL` | `http://127.0.0.1:9366` | 要连接的 Chrome 调试地址；可改成别的端口，如 `http://127.0.0.1:9222` |
| `DOUBAO_CDP_AUTOLAUNCH` | `true` | 端口没开时，自动用本机 Chrome 以 `--remote-debugging-port` 拉起 |
| `DOUBAO_CHROME_PROFILE` | `~/.doubao_chrome` | 自动拉起 Chrome 时使用的 profile 目录 |
| `DOUBAO_CHROME_BIN` | 自动探测 | 手动指定 Chrome/Chromium 可执行文件路径 |
| `DOUBAO_ALLOW_BUNDLED` | `true` | 连不上 Chrome 时是否回退到内置 Chromium；设为 `false` 关闭回退 |

说明：

- 连接的是用户自己的 Chrome，断开连接时不会关闭浏览器或标签页。
- 如果 Chrome 启动参数里没带调试端口，可这样启动：`google-chrome --remote-debugging-port=9366 --user-data-dir=/path/to/profile`（Chrome 136+ 不允许对默认 profile 开调试端口）。
- 浏览器后端只在「手机号登录 / 扫码 / 多模态」时使用；纯号池对话不依赖浏览器。

## Cookie 保活

- 默认开启：进程启动约 60 秒后跑第一轮，之后每 6 小时一次（`keepalive.interval`）。
- 每轮用账号 Cookie 访问额度接口续期会话；上游返回新的 `Set-Cookie` 时自动合并写回 `accounts.json` 并热重建号池。
- 上游对失效会话返回 HTTP 200 + `code=710012001`，据此判定失效：账号在号池里被标记「停用」并记录原因，不会继续用失效 Cookie 发请求，也不会删除账号。
- 网络 / 5xx 这类可恢复失败会在 10 分钟后重试，最多 3 次。
- 控制台「号池 → Cookie 保活」可查看上次结果并手动触发。

```json
"keepalive": { "enabled": true, "interval": "6h", "warmup": "60s" }
```

## 签到

`POST /api/checkin` 或控制台手动触发，开启 `checkin.enabled` 后每天 `checkin.hour` 点自动签到。

说明：网页版登录态（`aid=497858`）调用签到接口可能返回 `710010702`，表示该账号当前没有可用签到活动，属于上游策略而非请求构造问题；此时可在豆包客户端里手动签到。签到记录会保存在控制台「号池 → 签到」卡片中。

## 配置说明（config.json）

| 键 | 说明 |
|---|---|
| `listen` | 监听地址，默认 `127.0.0.1:8800` |
| `upstream.query` | 上游查询参数（`pc_version`、`runtime_version` 等），版本过旧可能导致活动/模型被限流，更新即可 |
| `upstream.user_agent` | 上游 `User-Agent`，需与 `pc_version` 匹配 |
| `upstream.chat_url` | 上游对话地址，默认 `https://www.doubao.com/chat/completion` |
| `upstream.timeout_seconds` / `heartbeat_seconds` | 上游超时与 SSE 心跳间隔 |
| `upstream.flatten_history` | 首轮是否把历史消息拼成一段 |
| `upstream.a_bogus` / `sign_command` | 需要签名时使用（默认留空） |
| `work_mode.enabled` | 默认模式：`true` 工作模式 / `false` 网页对话 |
| `work_mode.bot_id` / `mode_id` / `reasoning_effort` | 工作模式默认参数 |
| `work_mode.memory_profile` / `total_window_size` | 默认上下文窗口（可被 `model_params` 覆盖） |
| `models` / `model_aliases` / `model_params` | 模型清单、友好名 → 上游 `model_item_key`、展示信息 |
| `pool.*` | 限流冷却、过载冷却、会话粘性、大请求预算 |
| `keepalive.*` | Cookie 保活开关与周期 |
| `checkin.*` | 签到开关、时间、场景 |

## 接口一览

号池对话（需要 `Authorization: Bearer <密钥>` 或 `x-api-key`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/pool/models` | 模型列表（含 `context_length`） |
| POST | `/v1/pool/chat/completions` | 对话，支持 `stream` 与 `work_mode` |

多模态网页反代（laoin，见控制台「多模态」页）：

| 路径 | 说明 |
|---|---|
| `/v1/chat/completions` | 浏览器链路的对话 |
| `/v1/images/generations` `/v1/images/upload` | 图片生成与上传 |
| `/v1/video/generations` `/v1/audio/generations` | 视频 / 音乐 |
| `/v1/files` `/v1/files/download` `/v1/chat/completions/with-file` | 文件上传与带文件对话 |
| `/admin/browser/*` | 浏览器后端启动、停止、状态 |

管理接口（`/api/*`，回环或管理令牌）：`/api/overview`、`/api/pool`、`/api/accounts`、`/api/keys`、`/api/models`、`/api/quota`、`/api/checkin`、`/api/keepalive`、`/api/logs`、`/api/settings`、`/api/login/browser/*`。

## 控制台

- **概览**：今日请求 / 消耗 / 延迟、额度、号池状态、两种模式说明与当前默认模式
- **账号**：手机号登录、Cookie 导入（脚本 / cURL / 本机命令）、已配置账号（含脱敏手机号）
- **号池**：调度状态、每日签到、Cookie 保活
- **密钥**：生成 / 启停 / 删除
- **模型**：模型映射与逐个连通性测试
- **测试台**：流式对话，可切模型、思考强度、模式（跟随配置 / 工作模式 / 网页对话）
- **多模态**：图片 / 视频 / 音乐 / 文件、浏览器开关
- **日志**：最近请求
- **设置**：运行时配置

## 注意事项

- 控制台、`/api/*`、`/admin/*` 接口等同账号控制权，请只监听 `127.0.0.1`，不要直接暴露到公网；`listen` 改成 `0.0.0.0` 时请自行加反向代理鉴权。
- `config.json`、`accounts.json`、`keys.json` 含 Cookie/密钥，已在 `.gitignore` 中忽略，请勿提交。
- Cookie 过期后号池会将其停用；在控制台重新登录并「检测并抓取」即可恢复。
