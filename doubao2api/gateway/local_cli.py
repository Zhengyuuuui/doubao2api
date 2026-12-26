# -*- coding: utf-8 -*-
"""豆包 CLI 桥：把 `doubao -p` 本地任务包装成 OpenAI 兼容的 chat/completions 端点。

其他 agent / IDE 客户端可以像调用普通 OpenAI 接口一样请求本网关的
`/v1/local/chat/completions`，由本机已登录的豆包 CLI 在指定工作区里完成
本地任务（读写文件、执行命令等），同时仍走本网关的 API Key 鉴权。
"""
import hashlib
import json
import os
import queue
import re
import signal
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


def _base_conv_key(req):
    """旧逻辑：metadata/顶层 session → user → 首条 user 消息哈希（不含客户端会话头）。"""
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


def _conv_key(req):
    """为本轮对话生成稳定的会话 key（同一对话的后续轮次保持一致）。

    优先使用客户端请求头带来的会话 ID（OpenCode Desktop 的 x-opencode-session /
    x-session-id）；没有时退回 metadata / user / 首条 user 消息哈希。
    """
    if isinstance(req, dict):
        csid = req.get("_client_session_id")
        if isinstance(csid, str) and csid.strip():
            return "cs:" + csid.strip()
    return _base_conv_key(req)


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


def _remember_info_session(info, session_id):
    """保存映射：主 key（会话头/metadata 等）与 legacy hash key 双写，提高跨客户端/会话头变化时的续接率。"""
    if not session_id or not isinstance(info, dict):
        return
    ck = info.get("conv_key")
    if ck:
        _remember_session(ck, session_id)
    lk = info.get("legacy_key")
    if lk and lk != ck:
        _remember_session(lk, session_id)


def _forget_info_session(info):
    if not isinstance(info, dict):
        return
    ck = info.get("conv_key")
    if ck:
        _forget_session(ck)
    lk = info.get("legacy_key")
    if lk and lk != ck:
        _forget_session(lk)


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


_ENV_CWD_RE = re.compile(
    r"(?:Working directory|Workspace root folder|cwd)\s*[:：]\s*(\S+)")


def _detect_workspace_from_messages(req):
    """从客户端系统提示里识别工作目录（OpenCode 会在 <env> 里写明 Working directory）。"""
    if not isinstance(req, dict):
        return ""
    found = ""
    for m in req.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if str(m.get("role") or "").strip().lower() not in ("system", "developer"):
            continue
        t = _msg_text(m)
        for mm in _ENV_CWD_RE.finditer(t):
            cand = mm.group(1).strip().strip("\"'`")
            cand = os.path.abspath(os.path.expanduser(cand))
            if os.path.isdir(cand):
                found = cand
                break
        if found:
            break
    return found


def resolve_workspace(cfg, req):
    lc = _cfg_cli(cfg)
    ws = ""
    if isinstance(req, dict):
        ws = (req.get("workspace") or "").strip() if isinstance(req.get("workspace"), str) else ""
    if not ws:
        ws = (lc.get("workspace") or "").strip()
    if not ws:
        ws = _detect_workspace_from_messages(req)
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


_SERVICE_LOCK = threading.RLock()
_SERVICE = {
    "proc": None, "started_at": 0.0, "last_check": 0.0,
    "last_error": "", "paused": False, "thread": None,
    "stop": threading.Event(),
}


def _service_pids():
    """查找 `--service-start` 前端包装进程 PID（不含普通 -p 任务共享的 --type=service）。"""
    pg = "/usr/bin/pgrep" if os.path.exists("/usr/bin/pgrep") else (shutil.which("pgrep") or "")
    if not pg:
        return []
    pids = set()
    for pat in ("doubao --service-start",):
        try:
            p = subprocess.run([pg, "-f", pat], capture_output=True, text=True, timeout=5)
            for tok in (p.stdout or "").split():
                if tok.strip().isdigit():
                    pids.add(int(tok))
        except Exception:
            continue
    return sorted(pids)


def _service_cli_status(cfg):
    """调用 `doubao --service-status`；返回 (running, pid, text)。

    注意：普通 `doubao -p` 任务运行时会拉起 `--type=service` 共享后端，但
    `--service-status` 仍显示「未开启」；只有 `--service-start` 启动的远程控制
    服务才显示「已开启（运行中）」。所以必须以此为准，不能靠 pgrep --type=service 判断。
    """
    try:
        bin_path = find_bin(cfg)
        p = subprocess.run([bin_path, "--service-status"], capture_output=True, text=True,
                           errors="replace", timeout=10, env=_env_for_bin(bin_path))
        out = (p.stdout or p.stderr or "").strip()
    except Exception as e:
        return False, 0, str(e)[:160]
    running = ("已开启" in out) and ("未开启" not in out)
    pid = 0
    m = re.search(r"服务任务进程号\s*[:：]\s*(\d+)", out)
    if m:
        try:
            pid = int(m.group(1))
        except Exception:
            pid = 0
    return running, pid, out


def _service_log_path():
    try:
        from ..paths import ROOT
        return os.path.join(ROOT, "cli_service.log")
    except Exception:
        return os.path.join(os.getcwd(), "cli_service.log")


def service_snapshot(cfg):
    lc = _cfg_cli(cfg)
    with _SERVICE_LOCK:
        proc = _SERVICE.get("proc")
        proc_alive = bool(proc is not None and proc.poll() is None)
        rc = None
        if proc is not None and not proc_alive:
            try:
                rc = proc.returncode
            except Exception:
                rc = None
            _SERVICE["proc"] = None
            proc = None
        ready, status_pid, status_text = _service_cli_status(cfg)
        wrapper_pids = _service_pids()
        pids = sorted(set(wrapper_pids + ([status_pid] if status_pid else [])))
        started_at = float(_SERVICE.get("started_at") or 0.0)
        age = time.time() - started_at if started_at else 9999.0
        starting = bool(proc_alive and not ready and age < 120)
        running = bool(ready or starting)
        if ready:
            if _SERVICE.get("last_error") and str(_SERVICE.get("last_error")).startswith("service-start"):
                _SERVICE["last_error"] = ""
        elif not proc_alive and rc not in (None, 0) and not starting:
            _SERVICE["last_error"] = "service-start 进程已退出（code=%s）" % rc
        return {
            "enabled": bool(lc.get("enabled", True)),
            "keepalive": bool(lc.get("service_keepalive", True)),
            "check_seconds": float(lc.get("service_check_seconds") or 60),
            "running": running,
            "ready": bool(ready),
            "starting": starting,
            "pids": pids,
            "status_pid": status_pid,
            "status_text": status_text[:160],
            "started_by_gateway": bool(running and started_at),
            "paused": bool(_SERVICE.get("paused")),
            "started_at": started_at,
            "uptime_seconds": int(age) if (started_at and running) else 0,
            "last_check": float(_SERVICE.get("last_check") or 0.0),
            "error": str(_SERVICE.get("last_error") or ""),
        }


def service_start(cfg):
    """启动本机豆包 CLI 本地设备服务（后台常驻，供豆包工作模式/网页本地电脑使用）。"""
    with _SERVICE_LOCK:
        _SERVICE["paused"] = False
        snap = service_snapshot(cfg)
        if snap.get("running"):
            return snap
        proc = _SERVICE.get("proc")
        if proc is not None and proc.poll() is None:
            return snap
        try:
            bin_path = find_bin(cfg)
            lc = _cfg_cli(cfg)
            ws = (lc.get("workspace") or (cfg.get("work_mode") or {}).get("workspace") or os.getcwd())
            ws = os.path.abspath(os.path.expanduser(ws))
            if not os.path.isdir(ws):
                ws = os.getcwd()
            log_path = _service_log_path()
            try:
                logf_file = open(log_path, "ab")
            except Exception:
                logf_file = subprocess.DEVNULL
            # CLI 校验：--service-start 不能与 --permission-mode 等业务参数同时使用，必须裸启动
            cmd = [bin_path, "--service-start"]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL, stdout=logf_file, stderr=subprocess.STDOUT,
                    cwd=ws, env=_env_for_bin(bin_path), start_new_session=True,
                )
            finally:
                try:
                    if logf_file is not subprocess.DEVNULL:
                        logf_file.close()
                except Exception:
                    pass
            _SERVICE["proc"] = proc
            _SERVICE["started_at"] = time.time()
            _SERVICE["last_error"] = ""
        except Exception as e:
            _SERVICE["last_error"] = str(e)[:200]
        return service_snapshot(cfg)


def service_stop(cfg):
    """停止 CLI 本地远程控制服务，并暂停网关自动保活（不影响普通 -p 任务）。"""
    with _SERVICE_LOCK:
        _SERVICE["paused"] = True
        try:
            bin_path = find_bin(cfg)
        except Exception:
            bin_path = ""
        _, status_pid, _ = _service_cli_status(cfg)
        if bin_path:
            try:
                subprocess.run([bin_path, "--service-stop"], capture_output=True, text=True,
                               timeout=15, env=_env_for_bin(bin_path))
            except Exception:
                pass
        proc = _SERVICE.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                _kill_quiet(proc)
        for pid in set(_service_pids() + ([status_pid] if status_pid else [])):
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
        _SERVICE["proc"] = None
        _SERVICE["started_at"] = 0.0
        _SERVICE["last_error"] = ""
        return service_snapshot(cfg)


def _service_keepalive_loop(cfg):
    stop_ev = _SERVICE["stop"]
    if stop_ev.wait(1.0):
        return
    while not stop_ev.is_set():
        try:
            lc = _cfg_cli(cfg)
            _SERVICE["last_check"] = time.time()
            keep = bool(lc.get("service_keepalive", True))
            if keep and not _SERVICE.get("paused"):
                snap = service_snapshot(cfg)
                if not snap.get("running"):
                    if not snap.get("starting"):
                        if time.time() - float(_SERVICE.get("started_at") or 0.0) >= 5:
                            service_start(cfg)
            interval = float(lc.get("service_check_seconds") or 60)
            if interval < 5:
                interval = 5
        except Exception as e:
            _SERVICE["last_error"] = str(e)[:200]
            interval = 60
        stop_ev.wait(interval)


def service_manager_start(cfg):
    """在网关进程内启动 CLI 服务保活线程（幂等）。"""
    lc = _cfg_cli(cfg)
    if not lc.get("enabled", True):
        return
    with _SERVICE_LOCK:
        t = _SERVICE.get("thread")
        if t is not None and t.is_alive():
            return
        _SERVICE["stop"].clear()
        thread = threading.Thread(target=_service_keepalive_loop, args=(cfg,),
                                  daemon=True, name="cli-service-keepalive")
        _SERVICE["thread"] = thread
        thread.start()


def _synthetic_title(req):
    """识别客户端（OpenCode CLI / OpenCode Desktop 2.x 等）的「生成会话标题」辅助请求并本地返回标题。

    标题请求如果转发给 CLI，会额外拉起一个 CLI 任务并在豆包里冒出一个多余的对话。
    这里直接本地生成标题返回，不调用 CLI、不建会话。返回 None 表示不是标题请求。
    """
    if not isinstance(req, dict):
        return None
    msgs = req.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return None
    sys_texts, user_texts = [], []
    for k in ("system", "instructions", "system_prompt"):
        v = req.get(k)
        if isinstance(v, str) and v.strip():
            sys_texts.append(v)
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        t = _msg_text(m)
        if role in ("system", "developer"):
            sys_texts.append(t)
        elif role == "user":
            user_texts.append(t)
    low_sys = "\n".join(sys_texts).lower()
    low_user = (user_texts[-1] if user_texts else "").lower()
    all_user = "\n".join(user_texts).lower()
    strong_sys = (
        "title generator", "you name conversations", "thread title",
        "generate a brief title", "generate a title for this conversation",
        "reply with only the title",
    )
    strong_user = (
        "generate a title for this conversation", "generate a brief title",
        "here is the first message of the conversation", "reply with only the title",
    )
    if not (any(k in low_sys for k in strong_sys) or any(k in low_user for k in strong_user)):
        return None
    content = "\n".join(user_texts).strip()
    mm = re.search(r"<message>\s*(.*?)\s*</message>", content, re.S | re.I)
    if mm:
        raw = mm.group(1).strip()
    else:
        lines = []
        for ln in (content or "").replace("\r", "\n").split("\n"):
            s = ln.strip()
            if not s:
                continue
            if re.match(r"^(?:generate a title for this conversation|generate a brief title|"
                        r"here is the first message of the conversation|reply with only the title)",
                        s, re.I):
                continue
            lines.append(s)
        raw = lines[0] if lines else ""
    # 去掉常见的对话前缀（"用户：" / "User:" 等）
    m2 = re.search(r"(?:^|\n)\s*(?:user|用户|human|提问|问题)\s*[:：]\s*(.+)", raw, re.I)
    if m2:
        raw = m2.group(1)
    raw = re.sub(r"```.*?```", " ", raw, flags=re.S)
    raw = re.sub(r"\s+", " ", raw).strip(" .,:;，。：；")
    if not raw:
        return "新会话"
    return raw[:40] + ("…" if len(raw) > 40 else "")


def _graceful_stop(proc, grace=5.0):
    """优先发送 SIGINT 让 CLI 向豆包服务端发起取消（im_task_cancelled），超时才强杀。

    直接 SIGKILL 的话 CLI 没机会发送取消请求，豆包端任务会继续跑完；SIGINT 会走
    CLI 的 cancel 流程（实测约 1 秒内退出并出现 im_task_cancelled）。
    """
    try:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGINT)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=grace)
            return
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
            return
        except Exception:
            pass
        _kill_quiet(proc)
    except Exception:
        pass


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
        # 旧映射兼容：以前 OpenCode 会话按「首条 user 消息哈希」存映射；接入会话请求头后
        # key 变成 cs:xxx，若新 key 还没记录，尝试旧 key 并迁移到新 key，保证已有对话不被截断。
        if not resume_sid and conv_key:
            legacy_key = _base_conv_key(req)
            if legacy_key and legacy_key != conv_key:
                legacy_sid = _get_cached_session(cfg, legacy_key)
                if legacy_sid:
                    resume_sid = legacy_sid
                    _remember_session(conv_key, legacy_sid)

    minimal = (lc.get("prompt_mode") or "minimal") != "full"
    prompt = ""
    if resume_sid:
        prompt = build_turn_prompt(req)
        if not prompt:
            # 找不到本轮 user 文本（例如工具结果续轮）时退回完整压平提示
            resume_sid = ""
    if not resume_sid:
        if minimal:
            # 只把本轮 user 消息交给 CLI，避免把客户端的 system prompt / 长历史压平后
            # 原样显示在豆包对话页面（CLI 自己有 agent system prompt 与 --resume 会话）
            prompt = build_turn_prompt(req) or build_prompt(req)
        else:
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
        "conv_key": conv_key, "legacy_key": _base_conv_key(req), "resume_session": resume_sid,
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
    """OpenAI SSE 流式生成器（同步 generator）。同对话自动 --resume 续接 CLI 会话。

    长任务期间定期发送 SSE 注释心跳（: keepalive），同时后台线程持续读取 CLI 的
    stdout/stderr，避免 stderr 管道写满导致 CLI 卡死或客户端因长时间无数据判定断流。
    """
    started = time.time()
    title = _synthetic_title(req)
    if title is not None:
        try:
            display_model = _resolve_cli_model(cfg, req)[0]
        except Exception:
            display_model = req.get("model") or "doubao"
        chunk_id = "chatcmpl-cli-title-" + short_hash(title + str(time.time()))
        created = int(time.time())
        yield _chunk(chunk_id, created, display_model, {"role": "assistant", "content": ""})
        yield _chunk(chunk_id, created, display_model, {"content": title})
        yield _chunk(chunk_id, created, display_model, {}, "stop")
        yield "data: [DONE]\n\n"
        return
    timeout = float(_cfg_cli(cfg).get("timeout_seconds") or 0)
    hb_interval = float(_cfg_cli(cfg).get("heartbeat_seconds") or 3)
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

        q = queue.Queue()

        def _reader(stream, kind, _q=q):
            try:
                for line in stream:
                    _q.put((kind, line))
            except Exception:
                pass
            finally:
                try:
                    _q.put((kind + "_end", None))
                except Exception:
                    pass

        threading.Thread(target=_reader, args=(proc.stdout, "out"), daemon=True).start()
        threading.Thread(target=_reader, args=(proc.stderr, "err"), daemon=True).start()

        emitted_text = []
        emitted_reason = []
        streamed_msgs = set()
        session_id = ""
        final_text = ""
        finish_reason = "stop"
        saw_result = False
        result_ok = False
        result_err_text = ""
        stderr_tail = []
        deadline = (time.monotonic() + timeout) if timeout > 0 else None
        last_hb = time.monotonic()
        stdout_done = False
        timed_out = False
        aborted = False

        try:
            while True:
                if deadline is not None and time.monotonic() > deadline:
                    timed_out = True
                    _graceful_stop(proc, grace=5.0)
                    break
                try:
                    kind, line = q.get(timeout=0.5)
                except queue.Empty:
                    if stdout_done and proc.poll() is not None:
                        break
                    if time.monotonic() - last_hb >= hb_interval:
                        last_hb = time.monotonic()
                        yield ": keepalive\n\n"
                    continue
                if kind == "err":
                    stderr_tail.append(str(line).rstrip())
                    if len(stderr_tail) > 30:
                        stderr_tail.pop(0)
                    continue
                if kind == "err_end":
                    continue
                if kind == "out_end":
                    stdout_done = True
                    if proc.poll() is not None or saw_result or timed_out:
                        break
                    continue
                line_s = (line or "").strip()
                if not line_s:
                    continue
                try:
                    ev = json.loads(line_s)
                except ValueError:
                    continue
                t = ev.get("type")
                if t == "system" and ev.get("session_id"):
                    session_id = ev["session_id"]
                    _remember_info_session(info, session_id)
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
                            last_hb = time.monotonic()
                            yield _chunk(chunk_id, created, display_model, {"content": d["text"]})
                        elif dt == "thinking_delta" and d.get("thinking"):
                            emitted_reason.append(d["thinking"])
                            last_hb = time.monotonic()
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
                        last_hb = time.monotonic()
                        yield _chunk(chunk_id, created, display_model, {"content": text})
                    if think:
                        emitted_reason.append(think)
                        last_hb = time.monotonic()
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
                        last_hb = time.monotonic()
                        yield _chunk(chunk_id, created, display_model, {"content": final_text})
                    break
        except GeneratorExit:
            aborted = True
            _graceful_stop(proc, grace=5.0)
            raise
        finally:
            if not aborted:
                try:
                    if proc.poll() is None:
                        proc.wait(timeout=3)
                except Exception:
                    _kill_quiet(proc)

        stderr = "\n".join(stderr_tail)
        full_text = "".join(emitted_text)
        # 超时不能触发“清映射重试新会话”：否则会把正在执行的对话直接另起一个豆包会话。
        if timed_out:
            yield _sse_error("本地任务超时（%ds）" % int(timeout))
            yield "data: [DONE]\n\n"
            return
        failed = (not result_ok and not emitted_text and not emitted_reason)
        # 续接失败（会话不存在/已失效）且此前尚未输出内容：清掉映射、整段重试一次新会话
        if failed and attempt == 0 and info.get("resume_session") and not emitted_text and not emitted_reason:
            _forget_info_session(info)
            continue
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
        if session_id:
            _remember_info_session(info, session_id)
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
    title = _synthetic_title(req)
    if title is not None:
        try:
            display_model = _resolve_cli_model(cfg, req)[0]
        except Exception:
            display_model = req.get("model") or "doubao"
        prompt_tokens = estimate_prompt_tokens(req)
        comp_tokens = int(len(title) / 1.7 + 0.5) or 1
        return {
            "id": "chatcmpl-cli-title-" + short_hash(title + str(time.time())),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": display_model,
            "system_fingerprint": "fp_doubao2api",
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": title},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tokens,
                      "total_tokens": prompt_tokens + comp_tokens},
            "local_cli": {"title_only": True, "session_id": "", "workspace": ""},
        }, None
    timeout = float(_cfg_cli(cfg).get("timeout_seconds") or 0)
    run_timeout = timeout if timeout > 0 else None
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
                               errors="replace", timeout=run_timeout, cwd=info["workspace"], env=info["env"])
        except subprocess.TimeoutExpired:
            # 超时直接返回错误并保留会话映射，不另起新豆包会话
            return None, "本地任务超时（%ds）" % int(timeout)
        except Exception as e:
            if attempt == 0 and info.get("resume_session"):
                _forget_info_session(info)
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
            _forget_info_session(info)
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
            if info:
                _remember_info_session(info, session_id)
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

    if session_id:
        _remember_info_session(info, session_id)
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
        "timeout_seconds": lc.get("timeout_seconds", 1800),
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
    try:
        snap = service_snapshot(cfg)
        info["service_keepalive"] = snap["keepalive"]
        info["service_running"] = snap["running"]
        info["service_ready"] = snap.get("ready", False)
        info["service_starting"] = snap.get("starting", False)
        info["service_pids"] = snap["pids"]
    except Exception:
        pass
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
