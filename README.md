# doubao2api

> 豆包工作模式 / 网页协议网关 — 多账号号池、OpenAI / Anthropic / Responses 协议兼容、工具调用桥、图片识图、内置 MCP Server、豆包 CLI 本地执行，单进程自带管理控制台。

> **目录**：[项目简介](#-项目简介) · [最近更新](#-最近更新) · [目录结构](#-目录结构) · [快速开始](#-快速开始) · [模型清单](#-模型清单) · [协议与端点](#-协议与端点) · [协议增强](#-协议与增强) · [本地执行](#-本地执行) · [浏览器链路](#-浏览器链路) · [配置说明](#-配置说明) · [控制台](#-控制台) · [保活与签到](#-cookie-保活与每日签到) · [常见问题](#-常见问题) · [注意事项](#-注意事项)

## 🧭 项目简介

一个本地运行的 FastAPI 网关：把豆包的对话接口封装成标准 OpenAI / Anthropic 兼容 API，单进程同时提供 **号池对话**、**协议兼容层**、**豆包 CLI 本地执行**、**浏览器多模态反代** 和 **管理控制台**。

> **定位与边界（重要）**：本网关是豆包网页端协议桥，不是官方 API，也不是本地模型。模型推理、会话存储都在豆包云端；`/v1/local/*` 只是把本机 `doubao` CLI 当执行器（**工具执行在本机**，模型仍在云端）。
>
> - `work_mode=false`（示例默认）：豆包**普通网页对话**（`conversation_mode=0 / agent_mode=0`，不下发 `mode_id`），不会显示成工作模式 / 云电脑；
> - `work_mode=true`：豆包**工作模式（Agent）**，默认运行环境是豆包「云电脑」，客户端里会显示为工作 / 云电脑；
> - 豆包网页后端没有隐藏的 `system` / `tools` 通道：工具协议、压平的历史消息、工具返回文本都会出现在豆包对话记录里，这是提示词工具桥的固有现象，无法在保持工具调用的同时隐藏。

**核心能力：**

- **多账号号池**：对话请求按会话粘性调度，支持冷却、鉴权失败停用、大请求预算与多号故障转移
- **两种模式共用同一账号**：网页对话与工作模式（`work_mode`）共用一份 Cookie，按请求切换
- **协议兼容**：OpenAI Chat Completions、Anthropic `/v1/messages`、OpenAI Responses `/v1/responses`
- **工具调用桥**：把豆包模型输出的工具调用解析为 OpenAI `tool_calls` / Anthropic `tool_use`（提示词协议 + 流式拦截）
- **图片识图**：自动抓取 / 校验 / 上传豆包 ImageX 并注册附件，支持 `image_url`、Anthropic 图片块、data URI、远程链接
- **本地执行（CLI）**：把官方 [豆包 CLI](https://www.npmjs.com/package/@bytedance/doubao-cli) 包装成 `/v1/local/*`，让其他 agent 直接调用模型在本机工作区读写文件、执行命令
- **内置 MCP Server**：`/mcp` 提供 `Bash` / `Read` / `Write` / `List`，可接 IDE 或豆包「个人 Connector」
- **浏览器多模态**：豆包网页对话（`doubao` / `doubao-pro` / `doubao-think` / `doubao-expert`）与图片 / 视频 / 音乐 / 文件生成
- **控制台**：账号入池（Cookie 脚本 / cURL / 手机号登录）、号池状态、密钥与网关、模型管理、测试台、多模态、日志、设置
- **Cookie 保活 & 每日签到**：后台线程自动续期 Cookie，定时调用签到接口并记录结果

> 项目只专注豆包：浏览器链路里原本附带的通义千问（Qianwen / QwenClient）代码与模型名已移除；模型清单里的 `qwen-4-max` / `qwen-3.8-*` 是豆包工作模式托管的模型 key，属于豆包号池模型。

## 🆕 最近更新

| 功能 | 说明 |
|---|---|
| **本地执行 `/v1/local/*`** | 封装本机豆包 CLI（`doubao -p`），无需桌面客户端、无需 MCP 即可真实操作本地文件 / 执行命令；详见 [本地执行](#-本地执行) |
| **Anthropic / Responses** | `/v1/messages`、`/v1/responses`（别名 `/responses`）流式 / 非流式，支持 thinking 与工具调用 |
| **工具调用桥** | OpenAI `tools` / Anthropic `tools` → `<doubao_tool_call>` 协议，多轮 `role=tool` 回传 |
| **图片上传识图** | 四步 ImageX 上传协议（AWS4 签名）+ base64 / URL / Anthropic 图片块 |
| **模型后缀** | `-nothink` / `-think` / `-low` / `-medium` / `-high` / `-xhigh` / `-max` / `-auto` 映射思考强度 |
| **标准 `/v1` 归一** | `/v1/models` 返回号池模型清单；`/v1/chat/completions` 对号池模型自动走号池，其余模型交给浏览器链路 |
| **密钥与网关页** | 控制台「密钥」升级为「密钥与网关」，按 号池 · Work / 豆包网页 Chat / 本地 CLI 切换展示端点与复制按钮 |
| **新目录结构** | 重构为 `doubao2api/` 包（`core/` `gateway/` `browser/`）+ `web/`，移除 Qwen 支持 |

## 📁 目录结构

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
├── docs/images/local-cli-opencode.jpg   # README 实测截图
└── requirements.txt
```

## 📸 实测截图

豆包「本地电脑（MacBook Pro）」在线执行 + OpenCode 通过网关调用本地 CLI 端点：

![doubao2api 本地 CLI + OpenCode](docs/images/local-cli-opencode.jpg)

## 🚀 安装与启动

```bash
python3 -m pip install -r requirements.txt
cp config.example.json config.json      # 按需修改
python3 main.py -config config.json     # 监听 127.0.0.1:8800
```

打开 <http://127.0.0.1:8800/> 进入控制台，按以下顺序使用：

1. 「密钥与网关」页生成一个 `sk-...` 密钥；
2. 「账号」页把豆包账号入池（控制台脚本 / Copy as cURL / 手机号登录）；
3. 用密钥调用 `/v1`（或 `/v1/pool`、`/v1/local`）端点。

> macOS 上如果 Python 默认 CA 路径缺失（Homebrew Python 常见），`main.py` 会自动回退到 `/etc/ssl/cert.pem`；也可以手动 `export SSL_CERT_FILE=/etc/ssl/cert.pem`。

## ⚡ 快速开始

### 1. 调用号池（OpenAI 兼容）

```bash
curl -s http://127.0.0.1:8800/v1/chat/completions \
  -H 'Authorization: Bearer <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","messages":[{"role":"user","content":"你好"}]}'
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8800/v1", api_key="<你的密钥>")
resp = client.chat.completions.create(
    model="deepseek-v4-flash",
    messages=[{"role": "user", "content": "你好"}],
    extra_body={"work_mode": False},   # 不传则用 config 默认值
)
print(resp.choices[0].message.content)
```

Base URL 可以填 `http://127.0.0.1:8800/v1` 或 `http://127.0.0.1:8800/v1/pool`：

- `/v1/models` 返回号池模型（22 个，与控制台「模型」页一致，已对齐豆包上游最新模型清单）；
- `/v1/chat/completions` 收到号池模型时自动走号池，支持 `stream`、`work_mode`、`tools`、`reasoning_effort`、图片、`max_tokens`、`stream_options.include_usage`。

### 2. 网页对话 vs 工作模式

| 模式 | `work_mode` | 说明 |
|---|---|---|
| 网页对话 | `false` | 豆包网页版普通对话 |
| 工作模式 | `true` | 办公 / Agent 模式，带 `bot_id`、`mode_id`、上下文窗口等参数 |

- `work_mode` 可放在请求顶层，或放在 `metadata.work_mode`；不传时取 `config.json` 的 `work_mode.enabled`（示例配置默认 `false` → 普通网页对话；若为 `true`，豆包会把会话当作工作模式，在客户端里显示为「工作 / 云电脑」）。
- 请求里给的 `work_mode` 优先生效，不需要改配置或重启。
- 会话按模式隔离（网页对话与工作模式不共用同一个上游会话 ID）。
- 纯 API 模式下不下发本地桌面任务参数，并在首轮附带约束文本，避免模型去调用豆包内置沙箱而卡住。

### 3. 账号入池（控制台「账号」页）

1. **Chrome 控制台一行**：在已登录的 `doubao.com` 页面按 F12 → Console，粘贴控制台给出的脚本回车，Cookie 自动进剪贴板，回到控制台粘贴保存（`sessionid` 为 HttpOnly 时控制台读不到，请用下一种）。
2. **Copy as cURL**：Chrome Network 右键任一 doubao 请求 → Copy → Copy as cURL，粘贴提取（能带上 HttpOnly 的 `sessionid`，最稳）。
3. **手机号登录**：点「启动 Chrome」→ 在弹窗里完成手机号登录 → 点「检测并抓取」入池。
4. **本机命令**：`curl -s -X POST http://127.0.0.1:8800/api/accounts/from-browser`（需浏览器后端已登录）。

入池后自动补齐脱敏手机号（如 `151****0098`）与昵称。

## 🤖 模型清单

`GET /v1/models`（同 `/v1/pool/models`）返回 `config.json` 的 `models`（含 `context_length` / `max_tokens`，`/v1/models/{id}` 单个查询）。`model_aliases` 把友好名映射到豆包 `model_item_key`，`model_params` 记录显示名、`item_id`、倍率与上下文窗口。

| 名称 | 显示名 | 倍率 | 上下文 |
|---|---|---|---|
| `auto` | 自动 | 免费 | 256k |
| `doubao-2.1-lite` | 豆包 2.1 Lite | 限时 0.01x | 256k |
| `doubao-2.1-pro` | 豆包 2.1 Pro | 0.65x | 256k |
| `doubao-2.1-turbo` | 豆包 2.1 Turbo | — | 256k |
| `deepseek-v4-flash` | DeepSeek V4.1 Flash | 限时 0.01x | 300k |
| `deepseek-v4-pro` | DeepSeek V4 Pro | 0.46x | 300k |
| `kimi-k3` | Kimi K3 | 1.48x | 300k |
| `kimi-k3.2-flash` | Kimi K3.2 Flash | — | 300k |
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

## 🔌 协议与端点

控制台「密钥与网关」页按三种模式展示**按当前访问地址实时生成**的端点和复制按钮；切换只改变页面展示预设，实际路由由请求的模型决定：
号池模型 → 号池；`doubao*` 网页模型 → 浏览器链路；`/v1/local/*` → 本地 CLI。

### 号池与协议兼容（需要 `Authorization: Bearer <密钥>` 或 `x-api-key`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/models`、`/v1/pool/models` | 号池模型列表（含 `context_length` / `max_tokens`）；`/v1/models/{id}` 单个查询 |
| POST | `/v1/chat/completions`、`/v1/pool/chat/completions` | OpenAI 对话（号池模型自动走号池），支持 `stream`、`work_mode`、`tools`、`reasoning_effort`、图片、`max_tokens` |
| POST | `/v1/messages` | Anthropic Messages 兼容（流式 / 非流式 / thinking / tool_use） |
| POST | `/v1/responses`、`/responses` | OpenAI Responses API（流式 / 非流式 / 工具调用） |
| POST/GET | `/mcp` | 内置 MCP Server（JSON-RPC 2.0） |

### 本地 CLI

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/local/status` | CLI 是否可用、版本、工作区、后台服务状态 |
| GET | `/v1/local/models` | 返回与控制台「模型」页一致的友好模型名（`name` 为显示名，`cli_model_id` 为映射到的 CLI 原生 ID，含 `efforts` / `context_length`） |
| POST | `/v1/local/chat/completions` | OpenAI 兼容对话，支持 `stream`、`model`、`reasoning_effort`、`workspace`、`permission_mode` |

### 浏览器链路（多模态）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/browser/models` | 浏览器链路模型清单（`doubao` / `doubao-pro` / `doubao-think` / `doubao-expert` + `doubao-image` / `doubao-music` / `doubao-video`） |
| POST | `/v1/chat/completions` | 非号池模型（`doubao` / `doubao-think` 等）走浏览器链路 |
| POST | `/v1/images/generations`、`/v1/images/upload` | 图片生成与上传 |
| POST | `/v1/video/generations`、`/v1/audio/generations` | 视频 / 音乐 |
| POST | `/v1/files`、`/v1/files/download`、`/v1/chat/completions/with-file` | 文件上传与带文件对话 |
| POST/GET | `/admin/browser/start`、`/admin/browser/stop`、`/admin/browser/status`、`/admin/browser/restart` | 浏览器后端开关与状态 |

### 管理接口（`/api/*`，回环或 `admin_token`）

`/api/overview`、`/api/pool`、`/api/accounts`、`/api/keys`、`/api/models/admin`、`/api/quota`、`/api/checkin`、`/api/keepalive`、`/api/logs`、`/api/settings`、`/api/login/browser/*`。

## 🛠 协议增强

### 思考强度与模型后缀

任意已知模型名后可加后缀（不改配置），也可直接传请求字段 `reasoning_effort`（`none` / `low` / `medium` / `high` / `max` / `auto`）：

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

例如 `deepseek-v4-flash-low`、`kimi-k3-nothink`。配置 `reasoning_mode` 可选 `reasoning_content`（默认）或 `think_tag`。

### Anthropic Messages：`POST /v1/messages`

支持流式 / 非流式文本、`thinking` 块、`max_tokens` 输出上限、`tool_use` / `tool_result` 工具块，鉴权用 `x-api-key` 或 `Authorization: Bearer`。

```bash
curl -s http://127.0.0.1:8800/v1/messages \
  -H 'x-api-key: <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","max_tokens":512,
       "system":"你是助手","messages":[{"role":"user","content":"你好"}]}'
```

流式返回 `message_start` / `content_block_start` / `content_block_delta` / `message_delta` / `message_stop`，`stop_reason` 为 `end_turn` / `max_tokens` / `tool_use`。

### OpenAI Responses API：`POST /v1/responses`（别名 `/responses`）

`input` 支持字符串或消息数组（含 `function_call` / `function_call_output`），支持 `instructions`、`tools`、`tool_choice`、`reasoning.effort`、`max_output_tokens`；支持流式事件（`response.created` / `response.output_text.delta` / `response.output_item.done` / `response.completed` 等）。

```bash
curl -s http://127.0.0.1:8800/v1/responses \
  -H 'Authorization: Bearer <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","input":"你好","max_output_tokens":512}'
```

### 工具调用桥（OpenAI tools / Anthropic tools）

豆包没有原生 function calling，网关采用「提示词协议 + 输出拦截」：

- 请求带 `tools` 时，首轮在输入前注入 `<available_tools>` 协议说明；
- 模型按约定输出 `<doubao_tool_call>{"name":...,"arguments":{...}}</doubao_tool_call>`，网关解析为 OpenAI `tool_calls`（`finish_reason=tool_calls`）或 Anthropic `tool_use` 块；流式模式自动过滤标签、零延迟透传普通文本；
- 把 `role:"tool"` / `tool_result` 的结果回传后，网关继续与模型多轮对话；
- 支持 `tool_choice`：`auto` / `none` / `required` / `tool:<name>`，以及 Anthropic 的 `any` / `tool`。
- JSON 容错：未转义换行、非法反斜杠转义（如 `\s` / `\d`）、**字符串里漏转义的双引号**、尾随逗号、被截断的 JSON（未闭合字符串 / 括号不配对）、标签内混入说明文字等都会自动修复补全再解析，避免工具调用被丢弃或标签泄漏到正文；解析异常 / 孤立代理字符会安全降级，不会抛异常掐断 SSE 流。
- 标签清洗：模型复读的孤立 `</doubao_tool_call>`、空的 `<doubao_tool_call></doubao_tool_call>` 块会自动丢弃，历史消息里泄漏的工具标签也会在压平时清掉，避免出现在正文里；工具结果续轮会附带续接提示。
- 格式兼容：`<doubao_tool_call>` / `<tool_call>` 及标签内空白变体；`arguments` 支持对象 / 字符串 / 代码块、`args`/`input`/`params` 别名；支持嵌套 `{"function": {...}}`、`{"tool_calls": [...]}`、Python 单引号字典，以及非流式下模型漏写标签的纯 JSON 调用。

> **为什么豆包对话页面里能看到 `[API工具调用协议]`、历史压平文本和 `[工具返回]`？**
>
> 豆包的 `/chat/completion` 是网页版聊天/Agent 后端，**没有原生 `tools` / `system` 角色的隐藏通道**：任何系统指令、工具 schema、历史消息都只能拼进用户消息正文里发给上游，因此会原样出现在豆包网页/客户端的对话记录中（且首条消息标题可能变成 `API工具调用协议`）。这是提示词工具桥的固有代价，不是前端展示了多余数据。
>
> 想要「豆包页面里只看到我发的内容」：
> - 纯聊天（不带 `tools`）且 `work_mode=false` 时，不会注入工具协议与工作模式约束；首轮之后的续轮只发本轮 user 消息（前提是会话已绑定，或客户端传 `user`/`metadata.conversation_id`）；
> - 需要真正的本地工具执行又不想在豆包会话里看到协议文本，可用 `/v1/local/*`（官方豆包 CLI 自己执行工具），或使用豆包官方 MCP Connector（由豆包自己调度工具）。

### 图片上传与识图

在消息里带图片即可，网关自动完成「抓取校验 → 上传豆包 ImageX → 注册为资源附件」四步（AWS4 签名）：

```jsonc
{"model":"deepseek-v4-flash","messages":[{"role":"user","content":[
  {"type":"text","text":"这张图是什么颜色？"},
  {"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}
]}]}
```

- 支持 `data:image/...;base64`、Anthropic `image` 块以及 `http(s)` 图片链接；
- 单次最多 10 张、单张不超过 15MB，仅支持 PNG / JPEG / GIF / WebP；
- 远程链接会校验解析 IP，禁止访问本机 / 内网地址。

### 内置 MCP Server：`/mcp`

JSON-RPC 2.0（Streamable HTTP）端点，提供 `Bash` / `Read` / `Write` / `List` 四个工具，根目录为 `work_mode.workspace`（未配置时用临时目录 `doubao-mcp-workspace`），Bash 有超时控制。

- 鉴权：配置 `mcp.token`（或 `DOUBAO2API_MCP_TOKEN`）后需携带 `Authorization: Bearer <token>`、`x-api-key` 或 `?token=`；未配 token 时仅允许本机回环访问（`mcp.allow_public=true` 可放开，**不建议**）。
- 支持方法：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`。
- ⚠️ `Bash` 继承网关进程权限、不隔离文件系统；`Read/Write/List` 路径校验不解析符号链接，请勿将 `/mcp` 暴露到公网。

### CORS

默认对 `/v1/*` 与 `/responses` 开启：自动处理 `OPTIONS` 预检（`204`）、回显允许的 `Origin`，允许 `Authorization` / `Content-Type` / `x-api-key` / `anthropic-version` 等请求头。可用 `cors.enabled=false` 关闭，或 `cors.allow_origins` 限定来源。

## 💻 本地执行

把本机已登录的官方豆包 CLI 包装成 OpenAI 兼容端点，让其他 agent / IDE 通过本网关直接调用模型在本机工作区做事（读写文件、执行命令）。

**前提**：本机安装并登录豆包 CLI：

```bash
npm install -g @bytedance/doubao-cli
doubao login                 # 扫码登录；登录态保存在 ~/Library/Application Support/doubao_cli
doubao auth status --verify
```

**调用**：

```bash
# 非流式：在 /path/to/project 下让本地 agent 干活
curl -s http://127.0.0.1:8800/v1/local/chat/completions \
  -H 'Authorization: Bearer <你的密钥>' -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","workspace":"/path/to/project",
       "messages":[{"role":"user","content":"列出当前目录文件并总结项目结构"}]}'
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8800/v1/local", api_key="<你的密钥>")
r = client.chat.completions.create(
    model="deepseek-v4-flash",
    messages=[{"role": "user", "content": "在当前目录建个 hello.txt 内容 hi"}],
    extra_body={"workspace": "/path/to/project"},
)
```

**参数映射（`doubao2api/gateway/local_cli.py`）**：

| 网关字段 | CLI 参数 |
|---|---|
| `model`（沿用我们的模型名/别名，自动映射为 CLI 模型 ID；`GLM-5.3-Flash` 这类大小写差异也能匹配） | `--model` |
| 模型后缀 / `reasoning_effort`（`none/low/medium/high/xhigh/max`） | `--effort` |
| `workspace`（请求字段 → `local_cli.workspace` → `work_mode.workspace` → 网关当前目录） | `-C` |
| `permission_mode`（默认 `always_allow`） | `--permission-mode` |
| （固定） | `--output-format stream-json` |

> **给其他 Agent / 客户端用**：Base URL 要指向 `http://127.0.0.1:8800/v1/local`（**不是** `/v1`；`/v1` 是号池 + 提示词工具桥）。客户端发来的 `tools` 不会透传给 CLI，由 CLI 自带工具（Bash/Read/Write/Edit 等）在工作区本地执行，返回最终文本与思考过程（非流式响应的 `local_cli.tool_calls` 里有工具调用摘要）。
>
> 工作区获取顺序：请求体 `workspace` → `X-Local-Workspace` 请求头 / `?workspace=` → `local_cli.workspace` → `work_mode.workspace` → 网关当前目录；像 opencode 这类不发送自定义字段的客户端，请把 `local_cli.workspace` 配成项目目录，或通过客户端支持的自定义 Header 传 `X-Local-Workspace`。

**输出事件映射**：

- `stream_event` 的 `content_block_delta.text_delta` → 流式 `delta.content`；`thinking_delta` → `delta.reasoning_content`；
- `assistant` 消息里的 `tool_use`（Bash / Write…）已由 CLI 在本地执行完毕，流式只输出最终回答；非流式额外在 `local_cli.tool_calls` 返回工具名、入参和结果摘要；
- `result` 事件 → `finish_reason=stop` + `[DONE]`；超时、非零退出、无结果都会转成标准 error 事件。

> `/v1/local/models` 返回的 `id` / `name` 已对齐控制台「模型」页（如 `auto` / 自动、`doubao-2.1-pro` / 豆包 2.1 Pro、`doubao-2.2-turbo` / 豆包 2.2 Turbo），不再直接暴露 CLI 的 `4` / `5` / `9` / `seed-*` / `person-*` 原生 ID；对应关系看每项的 `cli_model_id`。已补齐上游新增的 `Kimi K3.2 Flash`（`kimi-k3.2-flash`）与 `豆包 2.1 Turbo`（`doubao-2.1-turbo`），网关/控制台/CLI 三处模型清单现均为 22 个且与 `doubao model list` 一致。

**发给 CLI 的提示词 & 工作区（默认 minimal）**：

- `local_cli.prompt_mode` 默认 `minimal`：只把**本轮最新一条 user 消息**作为 `-p` 提示词交给 CLI，不再把客户端的 system prompt / 完整历史压平塞进去——这样豆包对话页面里看到的就是用户实际发的那句话（首条消息不会被 78KB 的 OpenCode 系统提示占满），多轮上下文由 CLI 自己的 `--resume` 会话维持；需要旧行为可设为 `full`。
- 工作区获取顺序：请求体 `workspace` → `local_cli.workspace` → 从系统提示 `<env> Working directory: ...` 自动识别（OpenCode 会写）→ `work_mode.workspace` → 网关当前目录。
- 流式响应期间后台线程同时读取 CLI 的 stdout/stderr（避免长任务 stderr 管道写满卡死），并每 3 秒（`local_cli.heartbeat_seconds`，默认 3）发送一次 SSE 注释心跳 `: keepalive`，长任务期间客户端不会因长时间无数据判定断流；客户端断开或超时时会先向 CLI 发送 `SIGINT` 触发其取消流程（CLI 会向豆包服务端发送 `im_task_cancelled`，约 1 秒退出），5 秒未退出才强制 kill——避免出现「opencode 已打断但豆包端还在跑」。`local_cli.timeout_seconds` 默认 1800 秒；如果任务超时被网关杀掉，豆包云端任务可能仍会继续跑完，客户端重试会再开一个豆包对话——所以不要在长任务未返回前手动重发，必要时把超时调大。
- 说明：豆包 CLI 的 `--output-format stream-json` 不输出隐藏思考正文（豆包工作模式服务端也仅下发 `cot_ui_style=summary` 的阶段标题，不提供完整 CoT），所以 `/v1/local` 拿不到完整思考内容；需要 `reasoning_content`（阶段标题）时请走 `/v1` 号池工作模式。

**本地 CLI 服务保活（网关自动管理）**：

- 网关内置 `cli-service-keepalive` 后台线程（`local_cli.service_keepalive=true`，默认开启）：每 `service_check_seconds`（默认 60 秒）用 `doubao --service-status` 检查**远程控制服务**是否「已开启」——注意普通 `doubao -p` 任务也会起一个 `--type=service` 共享后端，但此时 `--service-status` 仍是「未开启」，所以不能按 `--type=service` 进程判断（否则长任务运行期间会误以为服务在线，网页「本地电脑」实际不可用并回退云电脑）。未开启时自动拉起 `doubao --service-start`（注意 CLI 不允许 `--service-start` 与 `--permission-mode` 等业务参数同用，必须裸启动）；首次初始化约 30～50 秒，日志写入 `cli_service.log`。
- 控制台「号池 → 本地 CLI 服务（保活）」卡片可查看运行状态、PID、上次检查时间/错误，并可手动「启动 / 停止」；手动停止会暂停自动保活，直到再次点击启动。
- 对应管理接口（仅回环或管理令牌）：`GET /api/local-cli/service`、`POST /api/local-cli/service/start`、`POST /api/local-cli/service/stop`；`GET /v1/local/status` 也会附带 `service_keepalive` / `service_running` / `service_pids`。

**避免新会话多建豆包对话（标题请求本地拦截）**：

- OpenCode CLI（system 含 `You are a title generator...`）和 OpenCode Desktop 2.x（system 含 `You name conversations...` / user 含 `<message>...</message>` + `Reply with only the title.`）新建会话后会额外请求一次标题生成；网关会识别这类请求并在本地直接返回从首条消息提取的简短标题，**不启动 CLI、不在豆包新建会话**，因此不会再出现“新开一个对话却在豆包冒出两个对话”。

**会话续接（不重复新建豆包对话）**：

- 之前每次调用都是新的 `doubao -p`，所以每轮都会在豆包里新建对话；现在网关会按对话 key 缓存 CLI 的 `session_id`，后续轮次自动加 `--resume <session_id>` 续接原会话：
  - 对话 key 优先级：客户端会话请求头（OpenCode Desktop 的 `x-opencode-session` / `x-session-id` → `cs:<sessionId>`，最稳定，不受历史压缩/首条消息变化影响）→ `metadata.conversation_id` / `session_id`（顶层同名也可）→ 请求 `user` 字段 → 首条 `user` 消息哈希；新 key 未命中时会回退查找旧的「首条消息哈希」映射并自动迁移，兼容升级前的对话；
  - 续接时只把**本轮最新一条 user 消息**作为 `-p` 提示词（历史已在 CLI 会话中），首次/无映射时仍发送完整压平历史；
  - 旧会话失效（上游返回错误 / 非零退出）时会自动清掉映射并整段重试一次新会话；客户端断开流式连接会杀掉本次 CLI 进程释放会话；
  - 映射写入项目根 `local_cli_sessions.json`（可用 `DOUBAO2API_LOCAL_SESSIONS` 改路径），并在收到 CLI 首个 `system` 事件（拿到 session_id）时**立即双写**（主 key `cs:...` + 首条消息哈希 `h:...` 兜底），即使首轮执行中 bridge 被重启也不会丢失映射、不会在豆包里新开对话；默认 TTL 72 小时；`local_cli.continue_session=false` 可关闭；
  - 如需指定续接某个 CLI 会话，在请求体传 `local_session_id`（或 `resume_session_id`）；非流式响应里的 `local_cli.session_id` / `resumed` 可确认是否续接成功。
  - 注意：若客户端每轮只发一条全新的用户消息（例如把「继续」当新对话发）且不带 `metadata` / `user`，网关无法判断它属于旧会话，只能新建——这时请带上 `user` 或 `metadata.conversation_id`。

**为什么用 CLI 补齐了之前没实现的能力**：

- 豆包工作模式有两种运行时：**云电脑**（`agent_task_param.runtime_type=1`，模型在服务端 Linux 沙箱里闭环执行，工具过程对调用方不可见）和 **本地电脑**（`runtime_type=2`，模型只规划，真正执行要由已登录的「本地执行端」完成：服务端通过 `tool_local` 队列下发 `cmd_call`，客户端执行后再 `upload_tool_call_result` + `msg/complete` 回传）。
- 网关以前只拿 Cookie 直调 `/chat/completion`，没有本地执行端：带 `runtime_type=2` 时模型决定调工具后只会下发 `block_type=10019` 工具块并**挂起等待结果**，不会输出 OpenAI `tool_calls`，也不会改本机文件；浏览器的「工作 · 本地电脑」选项还依赖一台 `is_online=true` 的桌面客户端设备。
- 官方豆包 CLI **自带完整的本地 agent 循环和工具集**（Bash / Read / Write 等），`doubao -p "<任务>" -C <工作区>` 会在本机真实读写文件、执行命令并输出 `stream-json`，登录态持久化在磁盘——网关用 `subprocess` 包装它，就同时实现了「真本地执行 + 工具调用记录」，且不再需要 2.1G 的 `DoubaoWork.app`。
- CLI 的 `doubao --service-start` 还能让本机在 `/alice/dispatch/all_devices_v2` 里显示为在线设备（`app_id=1072024`，`is_online=true`）；不过 `/v1/local/*` 不依赖这个常驻服务（每次请求现拉 `doubao -p`），`--service-stop` 后端点照常可用，只是本机不再出现在在线设备列表。

> ⚠️ `/v1/local/*` 会真实修改本机文件 / 执行命令（默认 `permission_mode=always_allow`），请像保护管理接口一样保护 API Key，不要暴露到公网。

## 🌐 浏览器链路

控制台「多模态」页对应的浏览器网页反代（`doubao2api/browser/`，默认**不自动启动**，在控制台手动开启；设置 `DOUBAO_AUTO_START_BROWSER=true` 可随进程启动）：

- 支持豆包网页对话档位：`doubao`、`doubao-pro`、`doubao-think`、`doubao-expert`；
- 图片 / 视频 / 音乐生成占位模型：`doubao-image`、`doubao-music`、`doubao-video`（`GET /v1/browser/models`，共 7 个）；
- 相关接口：`/v1/chat/completions`（非号池模型）、`/v1/images/generations`、`/v1/images/upload`、`/v1/video/generations`、`/v1/audio/generations`、`/v1/files` 等；
- 浏览器后端默认复用本机 Chrome 调试端口 `http://127.0.0.1:9366`。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DOUBAO_CDP_URL` | `http://127.0.0.1:9366` | 要连接的 Chrome 调试地址，可改端口如 `http://127.0.0.1:9222` |
| `DOUBAO_CDP_AUTOLAUNCH` | `true` | 端口没开时自动用本机 Chrome 拉起 |
| `DOUBAO_CHROME_PROFILE` | `~/.doubao_chrome` | 自动拉起 Chrome 时使用的 profile |
| `DOUBAO_CHROME_BIN` | 自动探测 | 手动指定 Chrome/Chromium 可执行文件 |
| `DOUBAO_ALLOW_BUNDLED` | `true` | 连不上 Chrome 时是否回退内置 Chromium |
| `DOUBAO_AUTO_START_BROWSER` | `false` | 进程启动时是否自动启动浏览器后端 |

说明：连接的是用户自己的 Chrome，断开不会关闭浏览器或标签页；Chrome 136+ 不允许对默认 profile 开调试端口，需带 `--user-data-dir`。纯号池对话、Anthropic / Responses、MCP、本地 CLI 都不依赖浏览器。

## 📊 配置说明

`config.json`（模板见 `config.example.json`，运行时数据文件不入库）的主要配置项：

| 键 | 说明 |
|---|---|
| `listen` | 监听地址，默认 `127.0.0.1:8800` |
| `admin_token` | 管理接口令牌（非回环访问 `/api/*` 时需要） |
| `upstream.query` | 上游查询参数（`pc_version`、`runtime_version` 等），版本过旧可能导致活动/模型被限流 |
| `upstream.user_agent` | 上游 `User-Agent`，需与 `pc_version` 匹配 |
| `upstream.chat_url` | 上游对话地址，默认 `https://www.doubao.com/chat/completion` |
| `upstream.timeout_seconds` / `heartbeat_seconds` | 上游超时与 SSE 心跳间隔 |
| `upstream.flatten_history` | 首轮是否把历史消息压平拼接 |
| `upstream.a_bogus` / `sign_command` | 需要签名时使用（默认留空） |
| `work_mode.enabled` | 默认模式：`false` 网页对话（普通聊天，示例配置默认） / `true` 工作模式（会显示为工作模式/云电脑） |
| `work_mode.bot_id` / `mode_id` / `reasoning_effort` | 工作模式默认参数 |
| `work_mode.memory_profile` / `total_window_size` / `workspace` | 默认上下文窗口与工作区（可被 `model_params` 覆盖） |
| `models` / `model_aliases` / `model_params` | 模型清单、友好名 → 上游 `model_item_key`、展示信息 |
| `pool.*` | 限流冷却、过载冷却、会话粘性、大请求预算 |
| `keepalive.*` | Cookie 保活开关与周期（`enabled` / `interval` / `warmup`） |
| `checkin.*` | 签到开关、时间、场景（`enabled` / `hour` / `scene`） |
| `reasoning_mode` | 思考过程输出：`reasoning_content`（默认）或 `think_tag`（`<think>...</think>` 内联正文） |
| `cors.enabled` / `cors.allow_origins` | `/v1/*` 与 `/responses` 跨域配置，默认开启且允许 `*` |
| `mcp.token` / `mcp.allow_public` / `mcp.exec_timeout_seconds` | 内置 MCP Server：未配 token 仅本机回环；Bash 超时默认 30 秒 |
| `local_cli.enabled` / `local_cli.bin` | 是否开启本地 CLI 端点；CLI 可执行文件（默认 `doubao`，找不到自动搜索 nvm 目录） |
| `local_cli.workspace` | 本地任务默认工作区（空则回退 `work_mode.workspace`，再回退进程当前目录） |
| `local_cli.permission_mode` | CLI 权限模式：`ask_always` / `ask_risky` / `always_allow`（默认） |
| `local_cli.timeout_seconds` / `local_cli.extra_args` | 单次本地任务超时（默认 1800 秒；Agent 长任务建议保持 ≥900）与附加 CLI 参数 |
| `local_cli.continue_session` / `local_cli.session_ttl_hours` | 同一对话自动 `--resume` 续接 CLI 会话（默认开启，映射 TTL 默认 72 小时） |
| `local_cli.prompt_mode` / `local_cli.heartbeat_seconds` | 提示词模式：`minimal`（默认，仅发本轮 user 消息）/ `full`；SSE 心跳间隔（默认 3 秒） |
| `local_cli.service_keepalive` / `local_cli.service_check_seconds` | 网关自动保活本机 CLI 远程控制服务（默认开启，每 60 秒以 `--service-status` 判断并在缺失时执行 `doubao --service-start`） |

## 🖥 控制台

| 页面 | 说明 |
|---|---|
| **概览** | 今日请求 / 消耗 / 延迟、额度、号池状态、两种模式说明与当前默认模式 |
| **账号** | 手机号登录、Cookie 导入（脚本 / cURL / 本机命令）、已配置账号（含脱敏手机号） |
| **号池** | 调度状态、每日签到、Cookie 保活 |
| **密钥与网关** | 创建 / 复制 / 删除密钥；按模式（号池 · Work / 豆包网页 Chat（浏览器）/ 本地 CLI）切换展示当前 origin 下的端点与复制按钮 |
| **模型** | 模型映射与逐个连通性测试 |
| **测试台** | 流式对话，可切模型、思考强度、模式（跟随配置 / 工作模式 / 网页对话） |
| **多模态** | 图片 / 视频 / 音乐 / 文件、浏览器开关 |
| **日志** | 最近请求 |
| **设置** | 运行时配置 |

## 🔄 Cookie 保活与每日签到

**Cookie 保活**（默认开启：`keepalive.enabled=true`）：

- 进程启动约 60 秒后跑第一轮，之后每 6 小时一次（`keepalive.interval`）；
- 用账号 Cookie 访问额度接口续期会话；上游返回新 `Set-Cookie` 时自动合并写回 `accounts.json` 并热重建号池；
- 上游对失效会话返回 HTTP 200 + `code=710012001`，据此判定失效：账号在号池里被标记「停用」并记录原因，不会继续用失效 Cookie 发请求，也不会删除账号；
- 网络 / 5xx 这类可恢复失败会在 10 分钟后重试，最多 3 次；
- 控制台「号池 → Cookie 保活」可查看上次结果并手动触发；`POST /api/keepalive` 可手工执行一轮。

```json
"keepalive": { "enabled": true, "interval": "6h", "warmup": "60s" }
```

**每日签到**：

- `POST /api/checkin` 或控制台手动触发；开启 `checkin.enabled` 后每天 `checkin.hour`（默认 9）点自动签到；
- 网页版登录态（`aid=497858`）调用签到接口上游会返回 `710010702`，与上游实现保持一致：直接跳过并提示「网页版 Cookie 不支持接口自动签到」，不会真的领到积分——需在豆包客户端里手动签到；
- 签到结果保存在控制台「号池 → 签到」卡片（内存记录，进程重启后清空）。

## 🩺 常见问题

### 客户端提示「未找到可用的模型列表端点，请检查 Base URL 或确认供应商是否开放该接口？」

这个报错的意思是：客户端在 `<你的 Base URL>/models` 上拿不到模型列表（通常是 404）。最常见原因是 **Base URL 填错了**——不要填服务根地址、不要带 `/chat/completions`、也不要把不同模式的路径拼在一起。正确填法对照：

| 你的客户端想用哪条链路 | Base URL 填这个 | 客户端实际请求的模型列表 |
|---|---|---|
| 号池对话 / OpenAI·Anthropic·Responses 协议兼容（推荐） | `http://127.0.0.1:8800/v1`（或 `http://127.0.0.1:8800/v1/pool`） | `/v1/models` 或 `/v1/pool/models` → 22 个号池模型 |
| 本地 CLI（官方 `doubao` 执行本地工具） | `http://127.0.0.1:8800/v1/local` | `/v1/local/models` → CLI 的模型列表（依赖 CLI 已登录） |

> 有些客户端会在 Base URL 不是以 `/v1` 结尾时自动拼成 `<Base URL>/v1/models`（例如填 `http://127.0.0.1:8800/v1/local` 会请求 `/v1/local/v1/models`）。网关已内置兼容别名：`/v1/local/v1/*` 与 `/local/v1/*` 等价于 `/v1/local/*`，因此 Base URL 填 `http://127.0.0.1:8800/v1/local` 或 `http://127.0.0.1:8800/v1/local/v1` 都可以；**不要改成 `/v2`**，客户端仍会自动补 `/v1`。

常见错误示例（都会触发该报错）：

- ❌ `http://127.0.0.1:8800` → 客户端会请求 `/models`（404）
- ❌ `http://127.0.0.1:8800/v1/chat/completions` → 客户端会请求 `/v1/chat/completions/models`（404）
- ❌ `http://127.0.0.1:8800/v1/local/chat/completions` → 客户端会请求 `/v1/local/chat/completions/models`（404）
- ❌ `http://127.0.0.1:8800/v1/v1`、`.../v1/pool/v1` 之类的重复前缀
- ❌ 没有带 API Key：模型列表接口需要 `Authorization: Bearer <密钥>`（或 `x-api-key`），未带/密钥错误会 401，客户端也可能显示成“找不到模型列表端点”
- ❌ 用 `/v1/local` 但本机豆包 CLI 没安装或没登录：`/v1/local/models` 会返回空列表或 `error` 字段，先执行 `doubao auth status --verify`，或看 `GET /v1/local/status`
- ❌ 浏览器地址栏直接打开 `/v1/local/models`：会返回 401 `invalid api key`（地址栏无法带 Header）。`/v1/local/*` 用的就是号池同一套 `sk-...` 密钥，必须由客户端发 `Authorization: Bearer <密钥>` 或 `x-api-key: <密钥>`；直接用 curl 或配置了 API Key 的客户端即可。

自查命令（出现报错时先用 curl 确认）：

```bash
# 号池模型列表：应返回 object=list, data 22 个
curl -s http://127.0.0.1:8800/v1/models -H 'Authorization: Bearer <你的密钥>' | head -c 200

# 本地 CLI 模型列表：应返回 object=list，data 与控制台模型页一致（22 个）
curl -s http://127.0.0.1:8800/v1/local/models -H 'Authorization: Bearer <你的密钥>' | head -c 200
```

> 另外注意：opencode 这类客户端如果在其配置里**手动列出了 `models`**，某些版本仍会探测 `/models`；把 Base URL 填成上表对应值即可。像 `/v1/local` 这条链路，客户端的 `tools` 不会透传给 CLI（由 CLI 自带工具在本地执行），工作区请用 `local_cli.workspace` 或 `X-Local-Workspace` 头指定，详见 [本地执行](#-本地执行)。

## ⚠️ 注意事项

- 控制台、`/api/*`、`/admin/*` 接口等同账号控制权，请只监听 `127.0.0.1`，不要直接暴露到公网；`listen` 改成 `0.0.0.0` 时请自行加反向代理鉴权。
- `config.json`、`accounts.json`、`keys.json` 含 Cookie / 密钥，已在 `.gitignore` 排除，请勿提交。
- Cookie 过期后号池会将其停用；在控制台重新登录并「检测并抓取」即可恢复。
- `/mcp` 与 `/v1/local/*` 具备本地命令执行 / 文件读写能力，请保护 API Key / `mcp.token`，不要公网裸奔。
- 本项目仅用于协议学习与技术研究，账号与额度风险自负。
