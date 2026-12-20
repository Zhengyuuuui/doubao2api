# -*- coding: utf-8 -*-
"""豆包 CLI 桥：把 `doubao -p` 本地任务包装成 OpenAI 兼容的 chat/completions 端点。

其他 agent / IDE 客户端可以像调用普通 OpenAI 接口一样请求本网关的
`/v1/local/chat/completions`，由本机已登录的豆包 CLI 在指定工作区里完成
本地任务（读写文件、执行命令等），同时仍走本网关的 API Key 鉴权。
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time

from ..util import logf, short_hash, truncate

_EFFORT_TO_CLI = {
    "0": "none",
    "3": "low",
    "4": "medium",
    "5": "high",
    "6": "xhigh",
    "7": "max",
    "8": "",       # auto：交给 CLI 默认
}


def _cfg_cli(cfg):
    return cfg.get("local_cli") or {}


def find_bin(cfg):
    """定位 doubao CLI 可执行文件：配置 bin → PATH → nvm 最新版本目录。"""
    lc = _cfg_cli(cfg)
    name = (lc.get("bin") or "doubao").strip() or "doubao"
    if os.path.sep in name or name.startswith("~"):
        p = os.path.abspath(os.path.expanduser(name))
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
        raise RuntimeError("local_cli.bin 不存在或不可执行: " + name)
    p = shutil.which(name)
    if p:
        return p
    nvm_root = os.path.expanduser("~/.nvm/versions/node")
    cands = []
    if os.path.isdir(nvm_root):
        for v in sorted(os.listdir(nvm_root), reverse=True):
            cand = os.path.join(nvm_root, v, "bin", name)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                cands.append(cand)
    if cands:
        return cands[0]
    raise RuntimeError("未找到 %s CLI，请先 npm install -g @bytedance/doubao-cli" % name)


def _env_for_bin(bin_path):
    env = dict(os.environ)
    d = os.path.dirname(bin_path)
    parts = [d] + [p for p in (env.get("PATH") or "").split(os.pathsep) if p]
    env["PATH"] = os.pathsep.join(parts)
    return env


def resolve_workspace(cfg, req):
    lc = _cfg_cli(cfg)
    ws = ""
    if isinstance(req, dict):
        ws = (req.get("workspace") or "").strip() if isinstance(req.get("workspace"), str) else ""
    if not ws:
        ws = (lc.get("workspace") or "").strip()
    if not ws:
        ws = ((cfg.get("work_mode") or {}).get("workspace") or "").strip()
    if not ws:
        ws = os.getcwd()
    ws = os.path.abspath(os.path.expanduser(ws))
    if not os.path.isdir(ws):
        raise ValueError("本地工作区不存在: " + ws)
    return ws


def _msg_text(m):
    content = m.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict):
                t = p.get("text")
                if isinstance(t, str) and t:
                    out.append(t)
        return "".join(out)
    return ""


def build_prompt(req):
    """把 OpenAI messages 压平成给 CLI 的单条提示词。"""
    msgs = req.get("messages") or []
    if not msgs:
        raise ValueError("messages 不能为空")
    systems, turns = [], []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        text = _msg_text(m).strip()
        if not text:
            continue
        if role in ("system", "developer"):
            systems.append(text)
        elif role == "assistant":
            turns.append(("助手", text))
        elif role == "tool":
            turns.append(("工具返回", text))
        else:
            turns.append(("用户", text))
    if not turns:
        raise ValueError("缺少 user 消息")
    if len(turns) == 1 and turns[0][0] == "用户":
        body = turns[0][1]
    else:
        hist = "\n".join("%s：%s" % (r, t) for r, t in turns[:-1])
        last_role, last_text = turns[-1]
        body = (hist + "\n" if hist else "") + "%s：%s" % (last_role, last_text)
    if systems:
        body = "\n\n".join(systems) + "\n\n" + body
    return body


def _resolve_cli_model(cfg, req):
    from .compat import normalize_effort, parse_model_modifiers
    from ..config import resolve_model
    raw_model = req.get("model") or ""
    mod = parse_model_modifiers(cfg, raw_model)
    base = mod["base_model"]
    model_id = resolve_model(cfg, base) or base
    effort = normalize_effort(req.get("reasoning_effort") or "")
    if not effort:
        effort = mod["effort_override"]
    cli_effort = _EFFORT_TO_CLI.get(effort, "") if effort else ""
    return mod["display_model"] or model_id, model_id, cli_effort


def build_command(cfg, req):
    lc = _cfg_cli(cfg)
    if not lc.get("enabled", True):
        raise ValueError("local_cli 已在配置中禁用")
    bin_path = find_bin(cfg)
    ws = resolve_workspace(cfg, req)
    prompt = build_prompt(req)
    display_model, model_id, effort = _resolve_cli_model(cfg, req)
    pm = (req.get("permission_mode") or lc.get("permission_mode") or "always_allow").strip()
    if pm not in ("ask_always", "ask_risky", "always_allow"):
        pm = "always_allow"
    cmd = [bin_path, "-p", prompt, "-C", ws]
    if model_id:
        cmd += ["--model", model_id]
    if effort:
        cmd += ["--effort", effort]
    cmd += ["--permission-mode", pm, "--output-format", "stream-json"]
    extra = lc.get("extra_args") or []
    if isinstance(extra, list):
        cmd += [str(x) for x in extra]
    return {
        "cmd": cmd, "env": _env_for_bin(bin_path), "workspace": ws,
        "display_model": display_model, "model_id": model_id,
        "permission_mode": pm, "prompt": prompt,
    }


def _iter_cli_events(stdout, timeout, proc):
    """逐行读取 CLI 的 stream-json 事件；超时杀进程。"""
    killer = threading.Timer(timeout, lambda: _kill_quiet(proc))
    killer.daemon = True
    killer.start()
    try:
        for line in stdout:
            line = (line or "").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                yield ev
    finally:
        try:
            killer.cancel()
        except Exception:
            pass


def _kill_quiet(proc):
    try:
        proc.kill()
    except Exception:
        pass


def _extract_assistant_blocks(msg):
    """返回 (text, thinking, tool_calls)。"""
    texts, thinks, tools = [], [], []
    for b in (msg.get("content") or []):
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text" and b.get("text"):
            texts.append(b["text"])
        elif bt == "thinking" and (b.get("thinking") or b.get("text")):
            thinks.append(b.get("thinking") or b.get("text"))
        elif bt == "tool_use":
            tools.append({"id": b.get("id", ""), "name": b.get("name", ""),
                          "input": b.get("input")})
    return "".join(texts), "".join(thinks), tools


def _tool_summary(tools, results):
    out = []
    for t in tools or []:
        item = {"id": t.get("id", ""), "name": t.get("name", ""), "input": t.get("input")}
        res = results.get(t.get("id", ""))
        if res is not None:
            item["result"] = res
        out.append(item)
    return out


def _log_run(srv, key_id, display_model, chars, status, started, workspace, session_id=""):
    lat = int((time.time() - started) * 1000)
    try:
        if srv is not None:
            srv._log("ok acct=local-cli model=%s stream=? status=%d latency=%dms chars=%d ws=%s",
                     display_model, status, lat, chars, workspace)
            srv.record_usage(key_id, display_model, chars, status, lat, "", "local-cli", "")
    except Exception:
        pass
    return lat


def _sse_error(msg):
    return "data: " + json.dumps({"error": {"message": msg, "type": "api_error",
                                            "code": "local_cli_error"}}, ensure_ascii=False) + "\n\n"


def _chunk(chunk_id, created, model, delta, finish=None):
    obj = {"id": chunk_id, "object": "chat.completion.chunk", "created": created,
           "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def stream_chat(cfg, srv, req, key_id):
    """OpenAI SSE 流式生成器（同步 generator）。"""
    started = time.time()
    try:
        info = build_command(cfg, req)
    except Exception as e:
        yield _sse_error(str(e))
        yield "data: [DONE]\n\n"
        return
    display_model = info["display_model"]
    timeout = float(_cfg_cli(cfg).get("timeout_seconds") or 600)
    chunk_id = "chatcmpl-cli-" + short_hash(str(time.time()) + info["workspace"])
    created = int(time.time())
    yield _chunk(chunk_id, created, display_model, {"role": "assistant", "content": ""})

    try:
        proc = subprocess.Popen(info["cmd"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=info["workspace"], env=info["env"])
    except Exception as e:
        yield _sse_error("启动 doubao CLI 失败: %s" % e)
        yield "data: [DONE]\n\n"
        return

    emitted_text = []
    emitted_reason = []
    streamed_msgs = set()
    session_id = ""
    final_text = ""
    finish_reason = "stop"
    saw_result = False
    timed_out = [False]

    def killer():
        timed_out[0] = True
        _kill_quiet(proc)

    timer = threading.Timer(timeout, killer)
    timer.daemon = True
    timer.start()
    try:
        for ev in _iter_cli_events(proc.stdout, timeout, proc):
            t = ev.get("type")
            if t == "system" and ev.get("session_id"):
                session_id = ev["session_id"]
            elif t == "stream_event":
                mid = ev.get("message_id") or ""
                if mid:
                    streamed_msgs.add(mid)
                inner = ev.get("event") or {}
                if inner.get("type") == "content_block_delta":
                    d = inner.get("delta") or {}
                    dt = d.get("type")
                    if dt == "text_delta" and d.get("text"):
                        emitted_text.append(d["text"])
                        yield _chunk(chunk_id, created, display_model, {"content": d["text"]})
                    elif dt == "thinking_delta" and d.get("thinking"):
                        emitted_reason.append(d["thinking"])
                        yield _chunk(chunk_id, created, display_model,
                                     {"reasoning_content": d["thinking"]})
            elif t == "assistant":
                msg = ev.get("message") or {}
                mid = msg.get("id") or ""
                text, think, tools = _extract_assistant_blocks(msg)
                if mid and mid in streamed_msgs:
                    continue
                if text:
                    emitted_text.append(text)
                    yield _chunk(chunk_id, created, display_model, {"content": text})
                if think:
                    emitted_reason.append(think)
                    yield _chunk(chunk_id, created, display_model, {"reasoning_content": think})
            elif t == "result":
                saw_result = True
                if ev.get("session_id"):
                    session_id = ev["session_id"]
                res = ev.get("result") or {}
                content = res.get("content") if isinstance(res, dict) else ""
                if isinstance(content, str):
                    final_text = content
                if ev.get("is_error"):
                    finish_reason = "stop"
                if not emitted_text and final_text:
                    emitted_text.append(final_text)
                    yield _chunk(chunk_id, created, display_model, {"content": final_text})
    except Exception as e:
        yield _sse_error("读取 CLI 输出失败: %s" % e)
        yield "data: [DONE]\n\n"
        return
    finally:
        try:
            timer.cancel()
        except Exception:
            pass
        try:
            stderr = proc.stderr.read() if proc.stderr else ""
        except Exception:
            stderr = ""
        try:
            proc.wait(timeout=5)
        except Exception:
            _kill_quiet(proc)

    if timed_out[0]:
        yield _sse_error("本地任务超时（%ds）" % int(timeout))
        yield "data: [DONE]\n\n"
        return
    if not saw_result and proc.returncode not in (0, None):
        msg = (stderr or "").strip().splitlines()
        yield _sse_error("doubao CLI 退出码 %s: %s" % (proc.returncode, truncate(msg[-1] if msg else "", 200)))
        yield "data: [DONE]\n\n"
        return

    full_text = "".join(emitted_text)
    if not full_text and not emitted_reason and not saw_result:
        yield _sse_error("doubao CLI 没有返回结果" + (": " + truncate(stderr.strip(), 200) if stderr else ""))
        yield "data: [DONE]\n\n"
        return
    yield _chunk(chunk_id, created, display_model, {}, finish_reason)
    yield "data: [DONE]\n\n"
    lat = int((time.time() - started) * 1000)
    try:
        if srv is not None:
            srv._log("ok acct=local-cli model=%s stream=true latency=%dms chars=%d ws=%s session=%s",
                     display_model, lat, len(full_text), info["workspace"], session_id)
            srv.record_usage(key_id, display_model, len(full_text), 200, lat, "", "local-cli", "")
    except Exception:
        pass


def chat_whole(cfg, srv, req, key_id):
    """非流式调用，返回 (payload_dict, err_str)。"""
    started = time.time()
    try:
        info = build_command(cfg, req)
    except Exception as e:
        return None, str(e)
    display_model = info["display_model"]
    timeout = float(_cfg_cli(cfg).get("timeout_seconds") or 600)
    try:
        p = subprocess.run(info["cmd"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, cwd=info["workspace"], env=info["env"])
    except subprocess.TimeoutExpired:
        return None, "本地任务超时（%ds）" % int(timeout)
    except Exception as e:
        return None, "启动 doubao CLI 失败: %s" % e

    events = []
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            events.append(ev)

    text_parts, reason_parts = [], []
    tool_calls_map = {}
    results_map = {}
    final_text = ""
    session_id = ""
    log_id = ""
    message_id = ""
    saw_result = False
    is_error = False
    streamed_msgs = set()
    for ev in events:
        t = ev.get("type")
        if t == "system" and ev.get("session_id"):
            session_id = ev["session_id"]
        elif t == "stream_event":
            if ev.get("message_id"):
                streamed_msgs.add(ev["message_id"])
            inner = ev.get("event") or {}
            if inner.get("type") == "content_block_delta":
                d = inner.get("delta") or {}
                if d.get("type") == "text_delta" and d.get("text"):
                    text_parts.append(d["text"])
                elif d.get("type") == "thinking_delta" and d.get("thinking"):
                    reason_parts.append(d["thinking"])
        elif t == "assistant":
            msg = ev.get("message") or {}
            mid = msg.get("id") or ""
            text, think, tools = _extract_assistant_blocks(msg)
            for tc in tools:
                tool_calls_map[tc.get("id", "")] = tc
            if mid and mid in streamed_msgs:
                continue
            if text:
                text_parts.append(text)
            if think:
                reason_parts.append(think)
        elif t == "user":
            msg = ev.get("message") or {}
            for b in (msg.get("content") or []):
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    texts = []
                    for c in (b.get("content") or []):
                        if isinstance(c, dict) and isinstance(c.get("text"), str):
                            texts.append(c["text"])
                    results_map[b.get("tool_use_id", "")] = {
                        "is_error": bool(b.get("is_error")), "content": "".join(texts)}
        elif t == "result":
            saw_result = True
            if ev.get("session_id"):
                session_id = ev["session_id"]
            if ev.get("log_id"):
                log_id = ev["log_id"]
            if ev.get("message_id"):
                message_id = ev["message_id"]
            is_error = bool(ev.get("is_error"))
            res = ev.get("result") or {}
            if isinstance(res, dict) and isinstance(res.get("content"), str):
                final_text = res["content"]
            for tc in (ev.get("tool_calls") or []):
                if isinstance(tc, dict) and tc.get("id"):
                    tool_calls_map.setdefault(tc["id"], {
                        "id": tc.get("id"), "name": tc.get("name"), "input": tc.get("input")})
    if not saw_result and p.returncode not in (0, None):
        err = (p.stderr or "").strip().splitlines()
        return None, "doubao CLI 退出码 %s: %s" % (p.returncode, truncate(err[-1] if err else "", 200))
    text = "".join(text_parts) or final_text
    reasoning = "".join(reason_parts)
    if not text and not reasoning:
        err = (p.stderr or "").strip()
        return None, "doubao CLI 没有返回内容" + (": " + truncate(err, 200) if err else "")

    prompt_tokens = estimate_prompt_tokens(req)
    comp_tokens = int(len(text + reasoning) / 1.7 + 0.5) or (1 if (text or reasoning) else 0)
    message = {"role": "assistant", "content": text}
    if reasoning:
        message["reasoning_content"] = reasoning
    payload = {
        "id": "chatcmpl-cli-" + short_hash(str(time.time()) + info["workspace"]),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": display_model,
        "system_fingerprint": "fp_doubao2api",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tokens,
                  "total_tokens": prompt_tokens + comp_tokens},
        "local_cli": {
            "workspace": info["workspace"],
            "session_id": session_id,
            "log_id": log_id,
            "message_id": message_id,
            "is_error": is_error,
            "tool_calls": _tool_summary(list(tool_calls_map.values()), results_map),
        },
    }
    lat = int((time.time() - started) * 1000)
    try:
        if srv is not None:
            srv._log("ok acct=local-cli model=%s stream=false latency=%dms chars=%d ws=%s session=%s",
                     display_model, lat, len(text), info["workspace"], session_id)
            srv.record_usage(key_id, display_model, len(text), 200, lat, "", "local-cli", "")
    except Exception:
        pass
    return payload, None


def estimate_prompt_tokens(req):
    total = 0
    for m in req.get("messages") or []:
        if isinstance(m, dict):
            t = _msg_text(m)
            if t:
                total += max(1, int(len(t) / 1.7 + 0.5))
    return total


def status(cfg):
    lc = _cfg_cli(cfg)
    info = {
        "enabled": bool(lc.get("enabled", True)),
        "workspace": (lc.get("workspace") or (cfg.get("work_mode") or {}).get("workspace") or os.getcwd()),
        "permission_mode": lc.get("permission_mode", "always_allow"),
        "timeout_seconds": lc.get("timeout_seconds", 600),
        "available": False,
    }
    try:
        bin_path = find_bin(cfg)
        info["bin"] = bin_path
        info["available"] = True
        try:
            p = subprocess.run([bin_path, "--version"], capture_output=True, text=True,
                               timeout=10, env=_env_for_bin(bin_path))
            info["version"] = (p.stdout or p.stderr or "").strip()
        except Exception as e:
            info["version_error"] = str(e)[:120]
        try:
            p = subprocess.run([bin_path, "--service-status"], capture_output=True, text=True,
                               timeout=10, env=_env_for_bin(bin_path))
            info["service_status"] = (p.stdout or p.stderr or "").strip()[:200]
        except Exception:
            pass
    except Exception as e:
        info["error"] = str(e)
    return info


def list_models(cfg):
    """调用 `doubao model list --json`，返回 OpenAI 风格模型列表。"""
    try:
        bin_path = find_bin(cfg)
        p = subprocess.run([bin_path, "model", "list", "--json"], capture_output=True,
                           text=True, timeout=60, env=_env_for_bin(bin_path))
    except Exception as e:
        return {"object": "list", "data": [], "error": str(e)}
    models = []
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result":
            res = ev.get("result") or {}
            if isinstance(res, dict) and isinstance(res.get("models"), list):
                models = res["models"]
                break
    data = []
    for m in models:
        if not isinstance(m, dict):
            continue
        data.append({
            "id": m.get("id", ""),
            "object": "model",
            "owned_by": "doubao-cli",
            "name": m.get("name", ""),
            "is_default": bool(m.get("is_default")),
            "efforts": m.get("efforts") or [],
            "default_effort": m.get("default_effort", ""),
        })
    return {"object": "list", "data": data}
