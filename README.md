# doubao2api

把豆包的对话接口封装成 OpenAI 兼容网关：单进程同时提供 **号池对话**（`/v1/pool/*`）、**管理控制台**（`/`）和 **多模态网页反代**（`/v1/*`，图片 / 视频 / 音乐 / 文件）。

- 一个账号的 Cookie 同时支持 **网页对话** 和 **工作模式**（同一端点、同一会话，按请求切换）
- 多账号号池调度（会话粘性、冷却、鉴权失败停用、大请求预算）
- 控制台内完成 Cookie 获取、手机号登录、Cookie 保活、每日签到、模型管理、在线测试
- 浏览器后端默认复用本机 Chrome 的调试端口（`9366`），可改端口，也支持回退内置 Chromium
- 额外协议兼容：Anthropic `/v1/messages`、OpenAI Responses `/v1/responses`、通用工具调用桥（OpenAI / Anthropic tools）、图片识图（`image_url` / base64 / 远程链接）、CORS、思考强度模型后缀（`-nothink` / `-low` / `-medium` / `-high` / `-max` 等）、内置 MCP Server（`/mcp`）
- 本地执行：把本机已登录的 [豆包 CLI](https://www.npmjs.com/package/@bytedance/doubao-cli)（`doubao -p`）包装成 OpenAI 兼容端点 `/v1/local/chat/completions`，其他 agent 可直接调用模型在本机工作区读写文件、执行命令

## 快速开始

```bash
python3 -m pip install -r requirements.txt
cp config.example.json config.json      # 按需修改
python3 main.py -config config.json     # 监听 127.0.0.1:8800
```

打开 <http://127.0.0.1:8800/> 进入控制台：先在「密钥与网关」页生成一个 `sk-...` 密钥，再到「账号」页把豆包账号入池。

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

## 目录结构

```text
doubao2api-py/
├── main.py                  # 启动入口：python3 main.py -config config.json
├── config.json              # 运行配置（不入库，模板见 config.example.json）
├── accounts.json / keys.json / usage.jsonl / keepalive_state.json   # 运行时数据（不入库）
├── web/
│   ├── console.html         # 管理控制台（单文件，实时读盘）
│   └── login.html           # 扫码 / 手机号登录页
├── doubao2api/
│   ├── config.py            # 配置加载与默认值
│   ├── util.py              # 通用工具函数
│   ├── paths.py             # 项目根目录 / web 目录常量
│   ├── core/
│   │   ├── doubao.py        # 豆包 /chat/completion 请求体构造 + SSE 解析
│   │   ├── pool.py          # 多账号号池调度（粘性、冷却、预算）
│   │   ├── vision.py        # 图片提取 / 校验 / 上传 ImageX 识图
│   │   └── server.py        # 调度、密钥 / 签到 / 保活 / 额度、管理数据
│   ├── gateway/
│   │   ├── app.py           # FastAPI 装配与全部 HTTP 路由
│   │   ├── compat.py        # 模型后缀 / 思考强度、工具调用桥、Anthropic、Responses、MCP
│   │   └── local_cli.py     # 豆包 CLI 本地执行端点（/v1/local/*）
│   └── browser/             # 豆包浏览器网页反代（Playwright / Chrome CDP 9366）
│       ├── unified_server.py / browser_client.py / chrome_launcher.py
│       ├── client.py / qr_login.py / captcha_*.py / tool_calling.py ...
│       └── static/          # 浏览器后端自带的 admin 静态页
└── requirements.txt
```

本项目只专注豆包：已移除浏览器链路里原本附带的通义千问（Qianwen / QwenClient）代码与模型名，`/v1/browser/models` 只返回豆包网页对话档位与豆包生成类占位模型。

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
| `reasoning_mode` | 思考过程输出格式：`reasoning_content`（默认）或 `think_tag`（`<think>...</think>` 内联在正文） |
| `cors.enabled` / `cors.allow_origins` | `/v1/*` 与 `/responses` 的跨域配置，默认开启且允许 `*` |
| `mcp.token` / `mcp.allow_public` / `mcp.exec_timeout_seconds` | 内置 MCP Server：未配 token 时仅限本机回环访问；Bash 超时默认 30 秒 |
| `local_cli.enabled` / `local_cli.bin` | 是否开启本地 CLI 端点；CLI 可执行文件（默认 `doubao`，找不到时自动搜索 nvm 目录） |
| `local_cli.workspace` | 本地任务的默认工作区（空则回退 `work_mode.workspace`，再回退进程当前目录） |
| `local_cli.permission_mode` | 传给 CLI 的权限模式：`ask_always` / `ask_risky` / `always_allow`（默认） |
| `local_cli.timeout_seconds` | 单次本地任务超时，默认 600 秒 |

## 兼容协议与增强

### 思考强度模型后缀

任意已知模型名后可加后缀，自动映射为豆包思考强度档位（不改配置）：

| 后缀 | 效果 |
|---|---|
| `-think` / `-thinking` | 强度 5（高），且思考过程以 `<think>` 标签输出 |
| `-nothink` / `-no-think` | 强度 0（关闭思考） |
| `-low` | 强度 3（低） |
| `-medium` | 强度 4（中） |
| `-high` | 强度 5（高） |
| `-xhigh` | 强度 6（极高） |
| `-max` | 强度 7（最高） |
| `-auto` | 强度 8（自动） |

例如 `deepseek-v4-flash-low`、`kimi-k3-nothink`；也可直接传请求字段 `reasoning_effort`：`none` / `low` / `medium` / `high` / `max` / `auto`。

### Anthropic Messages：`POST /v1/messages`

支持流式 / 非流式文本、`thinking` 块、`max_tokens` 输出上限、`tool_use` / `tool_result` 工具块，鉴权用 `x-api-key` 或 `Authorization: Bearer`。

```bash
curl -s http://127.0.0.1:8800/v1/messages \
  -H 'x-api-key: <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","max_tokens":512,
       "system":"你是助手","messages":[{"role":"user","content":"你好"}]}'
```

返回 `message_start` / `content_block_start` / `content_block_delta` / `message_delta` / `message_stop` 等事件（流式），`stop_reason` 为 `end_turn` / `max_tokens` / `tool_use`。

### OpenAI Responses API：`POST /v1/responses`（别名 `/responses`）

`input` 支持字符串或消息数组（含 `function_call` / `function_call_output`），支持 `instructions`、`tools`、`tool_choice`、`reasoning.effort`、`max_output_tokens`；支持流式事件（`response.created` / `response.output_text.delta` / `response.output_item.done` / `response.completed` 等）。

```bash
curl -s http://127.0.0.1:8800/v1/responses \
  -H 'Authorization: Bearer <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","input":"你好","max_output_tokens":512}'
```

### 工具调用桥（OpenAI tools / Anthropic tools）

豆包没有原生 function calling，网关采用「提示词协议 + 输出拦截」：

- 请求带 `tools` 时，首轮会在输入前注入 `<available_tools>` 协议说明；
- 模型按约定的 `<doubao_tool_call>{"name":...,"arguments":{...}}</doubao_tool_call>` 输出，网关解析为 OpenAI `tool_calls`（`finish_reason=tool_calls`）或 Anthropic `tool_use` 块，流式模式下自动过滤标签并零延迟透传普通文本；
- 把 `role:"tool"` / `tool_result` 的结果回传后，网关会继续与模型多轮对话；
- 支持 `tool_choice`：`auto` / `none` / `required` / `tool:<name>` / Anthropic 的 `any` / `tool`。

### 图片上传与识图

在消息里带图片即可，网关会自动完成「抓取校验 → 上传豆包 ImageX → 注册为资源附件」四步：

```jsonc
{"model":"deepseek-v4-flash","messages":[{"role":"user","content":[
  {"type":"text","text":"这张图是什么颜色？"},
  {"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}
]}]}
```

- 支持 `data:image/...;base64`、Anthropic `image` 块以及 `http(s)` 图片链接；
- 单次最多 10 张、单张不超过 15MB，仅支持 PNG / JPEG / GIF / WebP；
- 远程链接会校验解析 IP，禁止访问本机 / 内网地址。

### 内置 MCP Server：`POST /mcp`

JSON-RPC 2.0（Streamable HTTP）端点，提供 `Bash` / `Read` / `Write` / `List` 四个工具，路径限定在 `work_mode.workspace`（未配置时用临时目录 `doubao-mcp-workspace`）内执行，Bash 有超时控制。

- 鉴权：配置 `mcp.token`（或环境变量 `DOUBAO2API_MCP_TOKEN`）后需携带 `Authorization: Bearer <token>`、`x-api-key` 或 `?token=`；未配置 token 时仅允许本机回环访问（除非显式 `mcp.allow_public=true`）。
- 支持方法：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。

### 本地执行（豆包 CLI 封装）：`/v1/local/*`

前提：本机安装并登录豆包 CLI（`npm install -g @bytedance/doubao-cli`，`doubao login`），网关通过 subprocess 调 `doubao -p ... --output-format stream-json` 完成本地任务：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/local/status` | CLI 是否可用、版本、工作区、后台服务状态（需 API Key） |
| GET | `/v1/local/models` | 通过 `doubao model list --json` 获取 CLI 可用模型列表 |
| POST | `/v1/local/chat/completions` | OpenAI 兼容对话，支持 `stream`、`model`、`reasoning_effort`、`workspace`、`permission_mode` |

```bash
# 非流式：在 /path/to/project 下让本地 agent 干活
curl -s http://127.0.0.1:8800/v1/local/chat/completions \
  -H 'Authorization: Bearer <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","workspace":"/path/to/project",
       "messages":[{"role":"user","content":"列出当前目录文件并总结项目结构"}]}'
```

- `model` 沿用我们的模型名/别名（`deepseek-v4-flash` 等，自动映射成 CLI 的模型 ID），支持 `-low`/`-high`/`-nothink` 等后缀映射到 `--effort`；
- `workspace` 缺省取 `local_cli.workspace`；该端点会修改本机文件/执行命令，**请像保护管理接口一样保护 API Key**；
- 非流式响应除标准字段外还带 `local_cli`（`session_id`、`workspace`、`tool_calls` 工具调用记录与结果摘要）；
- 若要在 `Chat` 客户端里直接转发到本地执行，可把 OpenAI Base URL 指向 `http://127.0.0.1:8800/v1/local`。

#### 之前没实现的能力，是怎么用 CLI 补上的

**之前卡在哪**

- 豆包工作模式有两种运行时：**云电脑**（`agent_task_param.runtime_type=1`，模型在服务端 Linux 沙箱里闭环执行，工具过程对调用方不可见）和 **本地电脑**（`runtime_type=2`，模型只做规划，真正的执行要由已登录的「本地执行端」完成：服务端通过 `tool_local` 队列下发 `cmd_call`，客户端执行 Bash / Read / `local.workspace.apply` 等后再 `upload_tool_call_result` + `msg/complete` 回传）。
- 我们的网关之前只拿 Cookie 直调 `/chat/completion`，没有本地执行端：带 `runtime_type=2` 时模型决定调用工具后只会下发 `block_type=10019` 的工具块并**挂起等待结果**，不会输出 OpenAI `tool_calls`，更不会读写本机文件；上游的 `agent_bridge` 也只跑通了 `local.workspace.apply`，Bash/Read 等工具未被模型自动选中。
- 浏览器的「工作 · 本地电脑」选项依赖 `all_devices_v2` 里一台 `is_online=true` 的已登录设备（桌面客户端），离线时点选只会弹出下载客户端的提示。

**CLI 怎么补齐的**

- 官方豆包 CLI（`npm install -g @bytedance/doubao-cli`，`doubao login` 扫码登录，登录态存于 `~/Library/Application Support/doubao_cli`）**自带完整的本地 agent 循环和工具集**（Bash / Read / Write 等）：`doubao -p "<任务>" -C <工作区>` 会在本机真实读写文件、执行命令，并用 `--output-format stream-json` 输出事件流。
- 网关新增 `local_cli.py` 与 `POST /v1/local/chat/completions`，按请求拼参数调用 CLI：
  - `model` → CLI 模型 ID（`--model`，沿用我们的别名表映射）；
  - 模型后缀 / `reasoning_effort`（`low/medium/high/xhigh/max/none`）→ `--effort`；
  - `workspace`（请求字段，缺省 `local_cli.workspace` → `work_mode.workspace` → 网关当前目录）→ `-C`；
  - `permission_mode` → `--permission-mode`（默认 `always_allow`）；固定 `--output-format stream-json`。
- 输出事件映射（`local_cli.py`）：
  - `stream_event` 的 `content_block_delta.text_delta` → OpenAI 流式 `delta.content`；`thinking_delta` → `delta.reasoning_content`；
  - `assistant` 消息里的 `tool_use`（Bash / Write…）已由 CLI 在本地执行完毕，流式对外只输出最终回答；非流式额外在 `local_cli.tool_calls` 返回工具名、入参和结果摘要；
  - `result` 事件 → `finish_reason=stop` + `[DONE]`；超时、非零退出、无结果都会转成标准 error 事件。
- 实测：CLI 直接调用可在工作区创建文件并返回 `tool_calls`；网关 `/v1/local/chat/completions` 的流式、非流式都能在 `/tmp/doubao_cli_test` 下落盘文件并返回文本，`deepseek-v4-flash-low` 后缀也正确映射为 CLI 思考强度。

**额外收获：CLI 还能让本机显示为在线「本地电脑」**

- `doubao --service-start` 后，`/alice/dispatch/all_devices_v2` 中会新增一台在线设备：`app_id=1072024`、`device_id` 等于 `doubao auth status` 打印的设备 ID、`pc_version=2.41.1`、`is_online=true`，供网页 / 手机发起本地任务使用。
- `/v1/local/*` 不依赖这个常驻服务（每次请求现拉 `doubao -p`、用 CLI 保存的登录态），`doubao --service-stop` 后端点照常可用，只是本机不再出现在在线设备列表。
- 本地执行改由 CLI 承担后，不再需要 Electron 桌面客户端（`DoubaoWork.app`，约 2.1G）和它内置的 Chromium；MCP Server 仍然保留（供豆包 Connector / IDE 客户端使用）。

### CORS

默认对 `/v1/*` 和 `/responses` 开启跨域：自动处理 `OPTIONS` 预检（`204`）、回显允许的 `Origin`、允许 `Authorization` / `Content-Type` / `x-api-key` / `anthropic-version` 等请求头。可通过 `cors.enabled=false` 关闭，或用 `cors.allow_origins` 限定来源。

## 接口一览

号池对话（需要 `Authorization: Bearer <密钥>` 或 `x-api-key`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/pool/models`（标准 `/v1/models` 同） | 模型列表（含 `context_length`，即控制台「模型」页里的模型；`/v1/models/{id}` 单个查询） |
| GET | `/v1/browser/models` | 浏览器链路的模型清单（`doubao*` 网页对话档位 / `doubao-image/music/video` 生成占位） |
| POST | `/v1/pool/chat/completions`（标准 `/v1/chat/completions` 对号池模型同） | OpenAI 对话，支持 `stream`、`work_mode`、`tools`、`reasoning_effort`、图片、`max_tokens`、`stream_options.include_usage` |
| POST | `/v1/messages` | Anthropic Messages 兼容（流式 / 非流式 / thinking / tool_use） |
| POST | `/v1/responses`（别名 `/responses`） | OpenAI Responses API（流式 / 非流式 / 工具调用） |
| POST/GET | `/mcp` | 内置 MCP Server（JSON-RPC 2.0） |
| GET | `/v1/local/status` / `/v1/local/models` | 本地 CLI 状态 / 模型列表 |
| POST | `/v1/local/chat/completions` | 把本机 doubao CLI 包装成 OpenAI 对话（本地工作区执行任务） |

浏览器多模态反代（见控制台「多模态」页）：

| 路径 | 说明 |
|---|---|
| `/v1/chat/completions` | 请求模型属于号池（`config.json` 的 `models`）时转号池；其余浏览器网页模型（`doubao` / `doubao-think` 等）走浏览器链路 |
| `/v1/images/generations` `/v1/images/upload` | 图片生成与上传 |
| `/v1/video/generations` `/v1/audio/generations` | 视频 / 音乐 |
| `/v1/files` `/v1/files/download` `/v1/chat/completions/with-file` | 文件上传与带文件对话 |
| `/admin/browser/*` | 浏览器后端启动、停止、状态 |

管理接口（`/api/*`，回环或管理令牌）：`/api/overview`、`/api/pool`、`/api/accounts`、`/api/keys`、`/api/models`、`/api/quota`、`/api/checkin`、`/api/keepalive`、`/api/logs`、`/api/settings`、`/api/login/browser/*`。

## 控制台

- **概览**：今日请求 / 消耗 / 延迟、额度、号池状态、两种模式说明与当前默认模式
- **账号**：手机号登录、Cookie 导入（脚本 / cURL / 本机命令）、已配置账号（含脱敏手机号）
- **号池**：调度状态、每日签到、Cookie 保活
- **密钥与网关**：生成 / 启停 / 删除密钥，按模式（号池 · Work / 豆包网页 Chat（浏览器）/ 本地 CLI）切换展示当前 origin 下的请求端点与复制按钮
- **模型**：模型映射与逐个连通性测试
- **测试台**：流式对话，可切模型、思考强度、模式（跟随配置 / 工作模式 / 网页对话）
- **多模态**：图片 / 视频 / 音乐 / 文件、浏览器开关
- **日志**：最近请求
- **设置**：运行时配置

## 注意事项

- 控制台、`/api/*`、`/admin/*` 接口等同账号控制权，请只监听 `127.0.0.1`，不要直接暴露到公网；`listen` 改成 `0.0.0.0` 时请自行加反向代理鉴权。
- `config.json`、`accounts.json`、`keys.json` 含 Cookie/密钥，已在 `.gitignore` 中忽略，请勿提交。
- Cookie 过期后号池会将其停用；在控制台重新登录并「检测并抓取」即可恢复。
