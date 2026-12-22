# -*- coding: utf-8 -*-
"""豆包 CLI 桥：把 `doubao -p` 本地任务包装成 OpenAI 兼容的 chat/completions 端点。

其他 agent / IDE 客户端可以像调用普通 OpenAI 接口一样请求本网关的
`/v1/local/chat/completions`，由本机已登录的豆包 CLI 在指定工作区里完成
本地任务（读写文件、执行命令等），同时仍走本网关的 API Key 鉴权。
"""
import hashlib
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


_SESSION_LOCK = threading.Lock()
_SESSION_CACHE = None


def _sessions_path():
    try:
        from ..paths import ROOT
        default = os.path.join(ROOT, "local_cli_sessions.json")
    except Exception:
        default = os.path.join(os.getcwd(), "local_cli_sessions.json")
    return os.environ.get("DOUBAO2API_LOCAL_SESSIONS", default)


def _load_sessions():
    global _SESSION_CACHE
    if _SESSION_CACHE is None:
        try:
            with open(_sessions_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            _SESSION_CACHE = data if isinstance(data, dict) else {}
        except Exception:
            _SESSION_CACHE = {}
    return _SESSION_CACHE


def _save_sessions():
    if _SESSION_CACHE is None:
        return
    try:
        path = _sessions_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_SESSION_CACHE, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def _conv_key(req):
    """为本轮对话生成稳定的会话 key（同一对话的后续轮次保持一致）。"""
    if not isinstance(req, dict):
        return ""
    meta = req.get("metadata")
    if isinstance(meta, dict):
        for k in ("conversation_id", "conversationId", "session_id", "sessionId", "thread_id"):
            v = meta.get(k)
            if isinstance(v, str) and v.strip():
                return "c:" + v.strip()
    for k in ("conversation_id", "conversationId", "session_id", "sessionId", "thread_id"):
        v = req.get(k)
        if isinstance(v, str) and v.strip():
            return "c:" + v.strip()
    u = req.get("user")
    if isinstance(u, str) and u.strip():
        return "u:" + u.strip()
    # 多轮客户端会携带完整 messages：首条 user 消息不变，用它的哈希做会话 key
    for m in req.get("messages") or []:
        if isinstance(m, dict) and str(m.get("role") or "").strip().lower() == "user":
            t = _msg_text(m).strip()
            if t:
                return "h:" + hashlib.sha256(t.encode("utf-8")).hexdigest()[:24]
    return ""


def _get_cached_session(cfg, key):
    if not key:
        return ""
    lc = _cfg_cli(cfg)
    ttl_h = float(lc.get("session_ttl_hours") or 72)
    with _SESSION_LOCK:
        data = _load_sessions()
        ent = data.get(key)
        if not isinstance(ent, dict):
            return ""
        sid = str(ent.get("session_id") or "").strip()
        at = float(ent.get("at") or 0)
        if not sid:
            return ""
        if ttl_h > 0 and at and time.time() - at > ttl_h * 3600:
            data.pop(key, None)
            _save_sessions()
            return ""
        return sid


def _remember_session(key, session_id):
    if not key or not session_id:
        return
    with _SESSION_LOCK:
        data = _load_sessions()
        data[key] = {"session_id": str(session_id), "at": time.time()}
        now = time.time()
        for k in list(data.keys()):
            ent = data.get(k)
            if not isinstance(ent, dict) or now - float(ent.get("at") or 0) > 30 * 86400:
                data.pop(k, None)
        _save_sessions()


def _forget_session(key):
    if not key:
        return
    with _SESSION_LOCK:
        data = _load_sessions()
        if data.pop(key, None) is not None:
            _save_sessions()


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


def build_turn_prompt(req):
    """续接已有 CLI 会话时只发送本轮最新的一条 user 消息（历史已在 CLI 会话里）。"""
    msgs = req.get("messages") or []
    for m in reversed(msgs):
        if isinstance(m, dict) and str(m.get("role") or "").strip().lower() == "user":
            t = _msg_text(m).strip()
            if t:
                return t
    return ""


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


def build_command(cfg, req, allow_resume=True):
    lc = _cfg_cli(cfg)
    if not lc.get("enabled", True):
        raise ValueError("local_cli 已在配置中禁用")
    bin_path = find_bin(cfg)
    ws = resolve_workspace(cfg, req)
    display_model, model_id, effort = _resolve_cli_model(cfg, req)
    pm = (req.get("permission_mode") or lc.get("permission_mode") or "always_allow").strip()
    if pm not in ("ask_always", "ask_risky", "always_allow"):
        pm = "always_allow"

    conv_key = _conv_key(req)
    resume_sid = ""
    if allow_resume and lc.get("continue_session", True):
        explicit = ""
        if isinstance(req, dict):
            for k in ("local_session_id", "resume_session_id"):
                v = req.get(k)
                if isinstance(v, str) and v.strip():
                    explicit = v.strip()
                    break
        resume_sid = explicit or _get_cached_session(cfg, conv_key)

    prompt = ""
    if resume_sid:
        prompt = build_turn_prompt(req)
        if not prompt:
            # 找不到本轮 user 文本（例如工具结果续轮）时退回完整压平提示
            resume_sid = ""
    if not resume_sid:
        prompt = build_prompt(req)

    cmd = [bin_path, "-p", prompt, "-C", ws]
    if resume_sid:
        cmd += ["--resume", resume_sid]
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
        "conv_key": conv_key, "resume_session": resume_sid,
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
    """OpenAI SSE 流式生成器（同步 generator）。同对话自动 --resume 续接 CLI 会话。"""
    started = time.time()
    timeout = float(_cfg_cli(cfg).get("timeout_seconds") or 600)
    role_sent = False
    chunk_id = None
    created = 0
    display_model = ""
    for attempt in (0, 1):
        try:
            info = build_command(cfg, req, allow_resume=(attempt == 0))
        except Exception as e:
            yield _sse_error(str(e))
            yield "data: [DONE]\n\n"
            return
        if chunk_id is None:
            display_model = info["display_model"]
            chunk_id = "chatcmpl-cli-" + short_hash(str(time.time()) + info["workspace"])
            created = int(time.time())
        if not role_sent:
            yield _chunk(chunk_id, created, display_model, {"role": "assistant", "content": ""})
            role_sent = True

        try:
            proc = subprocess.Popen(info["cmd"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                                    cwd=info["workspace"], env=info["env"])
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
        result_ok = False
        result_err_text = ""
        timed_out = [False]
        stderr = ""
        read_err = None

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
                    if ev.get("is_error"):
                        errs = ev.get("errors")
                        if isinstance(errs, list) and errs:
                            result_err_text = str(errs[0])
                    else:
                        result_ok = True
                    if ev.get("session_id"):
                        session_id = ev["session_id"]
                    res = ev.get("result") or {}
                    content = res.get("content") if isinstance(res, dict) else ""
                    if isinstance(content, str):
                        final_text = content
                    if not emitted_text and final_text and result_ok:
                        emitted_text.append(final_text)
                        yield _chunk(chunk_id, created, display_model, {"content": final_text})
        except GeneratorExit:
            # 客户端断开：杀掉 CLI 进程，避免残留任务占住会话
            _kill_quiet(proc)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            timer.cancel()
            raise
        except Exception as e:
            read_err = e
            _kill_quiet(proc)
        finally:
            try:
                timer.cancel()
            except Exception:
                pass
            if read_err is None:
                try:
                    stderr = (proc.stderr.read() if proc.stderr else "") or ""
                except Exception:
                    stderr = ""
                try:
                    proc.wait(timeout=5)
                except Exception:
                    _kill_quiet(proc)

        full_text = "".join(emitted_text)
        failed = (timed_out[0]
                  or (not result_ok and not emitted_text and not emitted_reason))
        # 续接失败（会话不存在/已失效）且此前尚未输出内容：清掉映射、整段重试一次新会话
        if (read_err is not None or failed) and attempt == 0 and info.get("resume_session") \
                and not emitted_text and not emitted_reason:
            _forget_session(info["conv_key"])
            continue
        if read_err is not None:
            yield _sse_error("读取 CLI 输出失败: %s" % read_err)
            yield "data: [DONE]\n\n"
            return
        if timed_out[0]:
            yield _sse_error("本地任务超时（%ds）" % int(timeout))
            yield "data: [DONE]\n\n"
            return
        if not saw_result and proc.returncode not in (0, None):
            msg_lines = (stderr or "").strip().splitlines()
            yield _sse_error("doubao CLI 退出码 %s: %s" % (
                proc.returncode, truncate(msg_lines[-1] if msg_lines else "", 200)))
            yield "data: [DONE]\n\n"
            return
        if not full_text and not emitted_reason and not result_ok:
            detail = result_err_text or (stderr or "").strip()
            yield _sse_error("doubao CLI 没有返回结果" + (": " + truncate(detail, 200) if detail else ""))
            yield "data: [DONE]\n\n"
            return
        if session_id and info.get("conv_key"):
            _remember_session(info["conv_key"], session_id)
        yield _chunk(chunk_id, created, display_model, {}, finish_reason)
        yield "data: [DONE]\n\n"
        lat = int((time.time() - started) * 1000)
        try:
            if srv is not None:
                srv._log("ok acct=local-cli model=%s stream=true latency=%dms chars=%d ws=%s session=%s resume=%s",
                         display_model, lat, len(full_text), info["workspace"], session_id,
                         info.get("resume_session") or "-")
                srv.record_usage(key_id, display_model, len(full_text), 200, lat, "", "local-cli", "")
        except Exception:
            pass
        return
    yield _sse_error("doubao CLI 执行失败")
    yield "data: [DONE]\n\n"


def chat_whole(cfg, srv, req, key_id):
    """非流式调用，返回 (payload_dict, err_str)。同对话自动 --resume 续接 CLI 会话。"""
    started = time.time()
    timeout = float(_cfg_cli(cfg).get("timeout_seconds") or 600)
    info = None
    p = None
    events = []
    for attempt in (0, 1):
        try:
            info = build_command(cfg, req, allow_resume=(attempt == 0))
        except Exception as e:
            return None, str(e)
        try:
            p = subprocess.run(info["cmd"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, cwd=info["workspace"], env=info["env"])
        except subprocess.TimeoutExpired:
            if attempt == 0 and info.get("resume_session"):
                _forget_session(info["conv_key"])
                continue
            return None, "本地任务超时（%ds）" % int(timeout)
        except Exception as e:
            if attempt == 0 and info.get("resume_session"):
                _forget_session(info["conv_key"])
                continue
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
        any_ok_result = any(ev.get("type") == "result" and not ev.get("is_error") for ev in events)
        if attempt == 0 and info.get("resume_session") and not any_ok_result:
            _forget_session(info["conv_key"])
            continue
        break

    display_model = info["display_model"]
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

    if session_id and info.get("conv_key"):
        _remember_session(info["conv_key"], session_id)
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
            "resumed": bool(info.get("resume_session")),
            "log_id": log_id,
            "message_id": message_id,
            "is_error": is_error,
            "tool_calls": _tool_summary(list(tool_calls_map.values()), results_map),
        },
    }
    lat = int((time.time() - started) * 1000)
    try:
        if srv is not None:
            srv._log("ok acct=local-cli model=%s stream=false latency=%dms chars=%d ws=%s session=%s resume=%s",
                     display_model, lat, len(text), info["workspace"], session_id,
                     info.get("resume_session") or "-")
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
    """返回网关对外的友好模型清单（对齐控制台「模型」页），附带对应 CLI 模型 ID 与思考强度。

    CLI 原生模型 ID 有些是数字（4/5/9）或内部 key（person-* / seed-*），直接暴露给客户端
    会出现“模型名字为 4/5/9”的显示问题；这里统一用网关模型名（config.json 的 models）作为 id，
    name 用 model_params.display，cli_model_id 保留真实映射方便排查。
    """
    from ..config import model_list, resolve_model
    cli_map = {}
    cli_error = ""
    try:
        bin_path = find_bin(cfg)
        p = subprocess.run([bin_path, "model", "list", "--json"], capture_output=True,
                           text=True, errors="replace", timeout=60, env=_env_for_bin(bin_path))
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
        for m in models:
            if isinstance(m, dict) and m.get("id") is not None:
                cli_map[str(m.get("id"))] = m
        if not cli_map:
            cli_error = (p.stderr or "").strip()[-160:] or "CLI 未返回模型清单（可能未登录：doubao login）"
    except Exception as e:
        cli_error = str(e)[:160]

    data = []
    for name in model_list(cfg):
        mid = str(resolve_model(cfg, name) or name)
        cm = cli_map.get(mid) or {}
        mp = (cfg.get("model_params") or {}).get(name) or {}
        win = str(mp.get("total_window_size") or (cfg.get("work_mode") or {}).get("total_window_size") or "")
        item = {
            "id": name,
            "object": "model",
            "owned_by": "doubao-cli",
            "name": mp.get("display") or cm.get("name") or name,
            "cli_model_id": mid,
            "is_default": name == cfg.get("default_model"),
            "efforts": cm.get("efforts") or [],
            "default_effort": cm.get("default_effort", ""),
        }
        if not cli_map or cm:
            item["available_in_cli"] = bool(cm) or not cli_map
        if win.isdigit() and int(win) > 0:
            item["context_length"] = int(win)
            item["max_tokens"] = int(win)
        data.append(item)
    out = {"object": "list", "data": data}
    if cli_error:
        out["error"] = cli_error
    return out
