# -*- coding: utf-8 -*-
"""豆包协议：请求构造 + SSE 解析（等价 internal/doubao/doubao.go）。"""
import hashlib
import json
import re
import queue
import time

from ..util import atoi_safe, home_dir, new_uuid, random_digits

DEFAULT_MAX_HISTORY_RUNES = 24000
TOOL_CALL_OPEN_TAG = "<doubao_tool_call>"
TOOL_CALL_CLOSE_TAG = "</doubao_tool_call>"


def build_tool_prompt(tools, tool_choice):
    from ..gateway.compat import build_tool_prompt as _btp
    return _btp(tools, tool_choice)


def msg_text(m):
    content = m.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if not isinstance(p, dict):
                continue
            t = p.get("text")
            if isinstance(t, str) and t:
                parts.append(t)
        return "".join(parts)
    return ""


def _clip_head_tail(s, max_runes):
    if not max_runes or max_runes <= 0:
        return s
    if len(s) <= max_runes:
        return s
    if max_runes < 80:
        return s[:max_runes] + "..."
    head = (max_runes * 6) // 10
    tail = max_runes - head
    omitted = len(s) - head - tail
    if omitted <= 0:
        return s
    return s[:head] + "\n...[已省略 %d 字符]...\n" % omitted + s[len(s) - tail:]


def _format_msg_body(m):
    sb = []
    t = msg_text(m).strip()
    if t and str(m.get("role") or "").strip().lower() == "assistant":
        # 清理历史 assistant 内容里可能残留/泄漏的工具标签，避免模型在后续轮次复读 </doubao_tool_call>
        t = re.sub(r"<\s*/?\s*(?:doubao_)?tool_call\s*>", "", t).strip()
    if t:
        sb.append(t)
    for tc in (m.get("tool_calls") or []):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = fn.get("name", "")
        args = str(fn.get("arguments") or "").strip() or "{}"
        if sb:
            sb.append("\n")
        sb.append(TOOL_CALL_OPEN_TAG + '{"name":' + json.dumps(name, ensure_ascii=False) +
                  ',"arguments":' + args + "}" + TOOL_CALL_CLOSE_TAG)
    return "".join(sb)


def _flatten_history(msgs, last_turn_start, max_runes, format_msg):
    """首轮或跨号新建会话时压平历史：system 完整保留，历史超长按角色头尾摘要，超出预算优先保留最近轮次。"""
    if last_turn_start <= 0:
        return ""
    if not max_runes:
        max_runes = DEFAULT_MAX_HISTORY_RUNES
    tool_cap, asst_cap, user_cap = 2000, 3000, 4000
    if max_runes <= 12000:
        tool_cap, asst_cap, user_cap = 1000, 1500, 2000
    sys_lines, turn_lines = [], []
    sys_runes = 0
    for i in range(last_turn_start):
        m = msgs[i]
        if not isinstance(m, dict):
            continue
        t = format_msg(m)
        if not t:
            continue
        role = str(m.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            line = "系统指令：" + t + "\n"
            sys_lines.append(line)
            sys_runes += len(line)
        elif role == "user":
            turn_lines.append("用户：" + _clip_head_tail(t, user_cap) + "\n")
        elif role == "assistant":
            turn_lines.append("助手：" + _clip_head_tail(t, asst_cap) + "\n")
        elif role == "tool":
            prefix = "工具返回"
            if m.get("name"):
                prefix += "(" + str(m["name"]) + ")"
            turn_lines.append(prefix + "：" + _clip_head_tail(t, tool_cap) + "\n")
        else:
            turn_lines.append(str(m.get("role") or "") + "：" + _clip_head_tail(t, user_cap) + "\n")
    if not sys_lines and not turn_lines:
        return ""
    turn_budget = max_runes - sys_runes
    if turn_budget < 2000:
        turn_budget = 2000
    kept_rev = []
    used = 0
    for i in range(len(turn_lines) - 1, -1, -1):
        line = turn_lines[i]
        n = len(line)
        if not kept_rev:
            if n > turn_budget:
                line = _clip_head_tail(line.rstrip("\n"), turn_budget) + "\n"
            kept_rev.append(line)
            used += len(line)
            continue
        if used + n > turn_budget:
            break
        kept_rev.append(line)
        used += n
    dropped = len(turn_lines) - len(kept_rev)
    out = list(sys_lines)
    if dropped > 0:
        out.append("[已省略更早的 %d 条历史消息]\n" % dropped)
    out.extend(reversed(kept_rev))
    return "".join(out)


def build_content_blocks(text_block, images):
    if not images:
        return [text_block]
    atts = [img["attachment"] if isinstance(img, dict) and "attachment" in img else img for img in images]
    att_block = {
        "block_type": 10052,
        "block_id": new_uuid(),
        "parent_id": "",
        "meta_info": [],
        "extra_info": {},
        "append_fields": [],
        "content": {
            "attachment_block": {"attachments": atts},
            "pc_event_block": "",
        },
    }
    return [att_block, text_block]


def build_body(req, model_key, o):
    msgs = req.get("messages") or []
    if not msgs:
        raise ValueError("messages 不能为空")
    last_turn_start = len(msgs)
    for i in range(len(msgs) - 1, -1, -1):
        r = str(msgs[i].get("role") or "").strip().lower()
        if r in ("user", "tool"):
            last_turn_start = i
        else:
            break
    last_turn_end = len(msgs)
    if last_turn_start >= len(msgs):
        for i in range(len(msgs) - 1, -1, -1):
            r = str(msgs[i].get("role") or "").strip().lower()
            if r in ("user", "tool"):
                last_turn_start = i
                last_turn_end = i + 1
                break

    images = o.get("images") or []
    last_parts = []
    has_tool_result = False
    has_img = bool(images)
    if last_turn_start < last_turn_end:
        for i in range(last_turn_start, last_turn_end):
            m = msgs[i]
            if not isinstance(m, dict):
                continue
            t = msg_text(m).strip()
            role = str(m.get("role") or "").strip().lower()
            if role == "tool":
                has_tool_result = True
                hdr = "[工具返回"
                if m.get("name"):
                    hdr += " name=" + str(m["name"])
                if m.get("tool_call_id"):
                    hdr += " id=" + str(m["tool_call_id"])
                hdr += "]\n"
                last_parts.append(hdr + (t or "(工具无输出)"))
            elif t:
                last_parts.append(t)
    if has_tool_result:
        last_parts.append(
            "[系统提示] 以上是工具执行结果。请基于结果继续完成任务："
            "如需继续调用工具，请输出完整、合法的 <doubao_tool_call>{\"name\":\"...\",\"arguments\":{...}}</doubao_tool_call> 块；"
            "如果任务已完成或无法继续，请直接给出最终回答，不要只输出空标签或闭合标签。")
    last_user = "\n\n".join(last_parts)
    if last_turn_start >= last_turn_end or (not last_user and not has_img):
        raise ValueError("缺少 user 消息")
    if not last_user and has_img:
        last_user = "请查看图片"

    text = last_user
    if not o.get("conversation_id") and o.get("flatten"):
        hist = _flatten_history(msgs, last_turn_start, 0, _format_msg_body)
        if hist:
            text = hist + "用户：" + last_user

    work = bool(o.get("work_mode"))
    agent_tools = bool(o.get("agent_tools"))
    tools = o.get("tools") or []
    tool_choice = o.get("tool_choice") or "auto"
    has_client_tools = bool(tools) and tool_choice != "none"
    if not agent_tools and text.strip():
        if has_client_tools:
            if not o.get("conversation_id"):
                text = build_tool_prompt(tools, tool_choice) + text
            names = [t.get("name", "") for t in tools if t.get("name")]
            tool_hint = ""
            if names:
                shown = names[:12] + (["..."] if len(names) > 12 else [])
                tool_hint = "（可用外部工具：" + ", ".join(shown) + "）"
            reminder = ("[重要执行约束] 严禁调用豆包自带的 bash/终端/文件/沙箱/skill 工具（那是豆包自己的隔离容器，"
                        "不是用户的真实服务器或工作区）。如需执行命令或操作文件，必须且只能直接输出 " +
                        TOOL_CALL_OPEN_TAG + '{"name":"工具名","arguments":{...}}' + TOOL_CALL_CLOSE_TAG +
                        " 调用外部工具" + tool_hint + "；若无需调工具，请直接输出纯文本回答。")
            if tool_choice == "required":
                reminder = ("[强制要求] 严禁调用豆包内置沙箱/文件工具；本轮必须至少调用一个外部工具" + tool_hint +
                            "，且只能使用 " + TOOL_CALL_OPEN_TAG + '{"name":"工具名","arguments":{...}}' +
                            TOOL_CALL_CLOSE_TAG + " 格式输出。")
            elif tool_choice.startswith("tool:"):
                reminder = ("[强制要求] 严禁调用豆包内置沙箱/文件工具；本轮必须用 " + TOOL_CALL_OPEN_TAG +
                            " 调用外部工具 \"" + tool_choice[5:] + "\"。")
            text = text + "\n\n" + reminder
        elif work:
            # 纯 API 模式禁止模型去调豆包内置沙箱/本地设备，否则会卡在等一个不存在的
            # 本地连接上（表现为「出了点问题，请稍后重试」）
            if not o.get("conversation_id"):
                text = ("[API运行约束] 当前处于纯文本 API 对话环境，严禁调用豆包内置的本地/云端工具、"
                        "技能文档（skill）、文件读写、终端命令或沙箱环境；请勿读取任何技能说明或创建外部文件，"
                        "直接把完整回答与代码输出在当前回复正文中。\n\n") + text
            text = text + ("\n\n[重要执行约束] 严禁调用豆包内置沙箱、本地设备连接、技能文档或文件读写/交付工具，"
                           "不要创建外部文件或后台等待，请直接把完整回答与代码输出在当前回复正文中。")

    msg_id = new_uuid()
    local_conv = "local_" + random_digits(16)
    now_ms = int(time.time() * 1000)

    block = {
        "block_type": 10000,
        "content": {
            "text_block": {"text": text, "icon_url": "", "icon_url_dark": "", "summary": ""},
            "pc_event_block": "",
        },
        "block_id": new_uuid(),
        "parent_id": "",
        "meta_info": [],
        "append_fields": [],
    }

    body = {
        "client_meta": {
            "local_conversation_id": local_conv,
            "conversation_id": o.get("conversation_id", ""),
            "bot_id": o.get("bot_id", ""),
            "last_section_id": "",
            "last_message_index": None,
            "local_permissions": [
                {"permission_name": "ACCESS_COARSE_LOCATION", "status": 1},
                {"permission_name": "ACCESS_FINE_LOCATION", "status": 1},
                {"permission_name": "ACCESS_BACKGROUND_LOCATION", "status": 1},
            ],
        },
        "messages": [{
            "local_message_id": msg_id,
            "content_block": build_content_blocks(block, images),
            "message_status": 0,
        }],
    }

    mode = 2 if work else 0
    opt = {
        "create_time_ms": now_ms,
        "answer_with_suggest": False,
        "agent_mode": 1 if work else 0,
        "need_deep_think": 10001,
        "unique_key": new_uuid(),
        "start_seq": 0,
        "need_create_conversation": not o.get("conversation_id"),
        "conversation_init_option": {"need_ack_conversation": True},
        "sse_recv_event_options": {"support_chunk_delta": True},
        "support_lazy_fetch_stream": True,
        "is_old_user": True,
        "message_storage_type": 0,
        "conversation_mode": mode,
    }

    task_param = {
        "runtime_type": 2,
        "sandbox_auth_type": 1,
        "device_name": o.get("device_name", ""),
        "folder_name": "",
        "local_app_id": o.get("local_app_id", ""),
        "local_device_id": o.get("local_device_id", ""),
        "workspace": o.get("workspace", ""),
    }
    init_ext = {
        "model_item_key": model_key,
        "reasoning_effort": o.get("reasoning_effort", ""),
        "mode_id": o.get("mode_id", ""),
    }
    if agent_tools:
        # 仅显式开启本地 Agent 桥接时才下发本地桌面任务参数；普通 API 模式下切不可下发，
        # 否则豆包会尝试连接不存在的本地设备，表现为长时间无输出或「出了点问题」。
        init_ext["agent_task_param"] = json.dumps(task_param, ensure_ascii=False)
    opt["conversation_init_ext"] = init_ext

    opt["model_config"] = {
        "model_item_key": model_key,
        "model_extra_params": {
            "memory_profile": o.get("memory_profile", ""),
            "total_window_size": o.get("total_window", ""),
        },
        "reasoning_effort": atoi_safe(o.get("reasoning_effort", "")),
    }
    opt["aggregate_params"] = {
        "mention_skill_list": "[]",
        "mention_plugin_list": "[]",
        "mention_ext": "[{}]",
        "conversation_mode": str(mode),
        "mode_id": o.get("mode_id", ""),
        "model_item_key": model_key,
        "agent_mode": "1" if work else "0",
        "reasoning_effort": o.get("reasoning_effort", ""),
        "provider_id": "",
    }

    if work:
        opt_ext = {
            "use_deep_think": "10001",
            "agent_mode": "1",
            "is_finish": "1",
            "conversation_init_option": '{"need_ack_conversation":true}',
            "commerce_credit_config_enable": "0",
        }
        top_ext = {
            "use_deep_think": "10001",
            "agent_mode": "1",
            "collection_id": "",
            "is_finish": "1",
            "commerce_credit_config_enable": "0",
            "conversation_init_option": '{"project_id":"","need_ack_conversation":true}',
            "sub_conv_firstmet_type": "1",
        }
        if agent_tools:
            shared = [o["workspace"]] if o.get("workspace") else []
            client_opt = {
                "enable_sandbox": o.get("enable_sandbox", False),
                "os": "Windows",
                "shared_folder_path": shared,
                "agent_workspace": {
                    "agent_workspace": o.get("workspace", ""),
                    "local_skill_paths": [],
                },
                "client_env_id": new_uuid(),
                "sandbox_id": "deferred-sandbox-" + new_uuid(),
                "workspace": o.get("workspace", ""),
                "sandbox_auth_type": 1,
                "sandbox_env_id": new_uuid(),
            }
            gtp = {
                "action": 0,
                "thread_local_message_id": [msg_id],
                "client_option": client_opt,
                "runtime_type": 2,
                "agent_task_param": task_param,
                "agent_task_param_change": {
                    "runtime_changed": False, "device_changed": False,
                    "sandbox_auth_type_changed": False,
                },
                "need_modify_conversation": False,
                "task_input_json": json.dumps({
                    "agents_md": {"files": [], "state": 2},
                    "schema_version": 1,
                    "home_dir": home_dir(o.get("workspace", "")),
                    "project_context": {},
                    "localConnectors": [],
                }, ensure_ascii=False),
            }
            opt["general_task_param"] = gtp
            opt_ext["general_task_param"] = json.dumps(gtp, ensure_ascii=False)
            gtp_top = {
                "action": 0,
                "thread_local_message_id": [msg_id],
                "client_option": client_opt,
                "runtime_type": 2,
                "agent_task_param": task_param,
                "server_do_compare": True,
                "task_input_json": json.dumps({
                    "agents_md": {"files": [], "state": 2},
                    "schema_version": 1,
                    "home_dir": home_dir(o.get("workspace", "")),
                    "project_context": {},
                    "pwsh_version": "7.6.4",
                    "localConnectors": [],
                }, ensure_ascii=False),
            }
            top_ext["general_task_param"] = json.dumps(gtp_top, ensure_ascii=False)
        opt["ext"] = opt_ext
        body["ext"] = top_ext

    option_defaults = {
        "click_clear_context": False,
        "collect_id": "",
        "connector_info_list": [],
        "disable_sse_cache": False,
        "edit_query_id": [],
        "from_suggest": False,
        "is_ai_playground": False,
        "is_audio": False,
        "is_from_click_option": False,
        "is_from_click_softlink": False,
        "is_regen": False,
        "is_replace": False,
        "is_select_text": False,
        "message_from": 0,
        "no_replace_for_regen": False,
        "queue_client_state": {"queue_enabled": True, "queue_is_empty": True, "queue_submit_mode": 2},
        "recovery_option": {"is_recovery": False, "append_sse_event_scene": 0},
        "regen_instruction": "",
        "regen_query_id": [],
        "related_deleted_message_ids": {},
        "resend_for_regen": False,
        "scene_type": 0,
        "select_text_action": "",
        "send_message_scene": "",
        "shared_app_id": "",
        "shared_app_name": "",
        "tts_switch": False,
    }
    for k, v in option_defaults.items():
        opt.setdefault(k, v)

    body["option"] = opt
    body["user_context"] = []
    if "ext" not in body:
        body["ext"] = {"use_deep_think": "10001", "is_finish": "1"}
    return json.dumps(body, ensure_ascii=False)


class Sink:
    def on_text(self, t):
        pass

    def on_reasoning(self, t):
        pass

    def on_conversation(self, conv, section):
        pass

    def on_finish(self, end_type, brief):
        pass


def pump(lines, sink):
    """解析上游 SSE。lines 为字节行或文本行的可迭代对象。"""
    event = ""
    data = []
    saw_chunk_delta = [False]
    last_reason = [""]

    def emit_reason(t):
        t = (t or "").strip()
        if not t or t == last_reason[0]:
            return
        if last_reason[0]:
            sink.on_reasoning("\n" + t)
        else:
            sink.on_reasoning(t)
        last_reason[0] = t

    def dispatch():
        nonlocal event, data
        if not event and not data:
            return
        payload = "\n".join(data)
        ev, event, data = event, "", []
        if not payload:
            return
        try:
            d = json.loads(payload)
        except ValueError:
            d = None

        if ev == "CHUNK_DELTA":
            if d and d.get("text"):
                saw_chunk_delta[0] = True
                sink.on_text(d["text"])
        elif ev == "STREAM_CHUNK":
            if not d:
                return
            for op in (d.get("patch_op") or []):
                pv = op.get("patch_value") or {}
                for b in (pv.get("content_block") or []):
                    bt = b.get("block_type")
                    content = b.get("content") or {}
                    if bt == 10000:
                        tb = content.get("text_block") or {}
                        if not saw_chunk_delta[0] and tb.get("text"):
                            sink.on_text(tb["text"])
                    elif bt == 10040:
                        tb = content.get("thinking_block") or {}
                        t = tb.get("streaming_title") or tb.get("finish_title") or ""
                        if t:
                            emit_reason(t)
        elif ev in ("STREAM_MSG_NOTIFY", "MSG_NOTIFY"):
            # 首段正文可能以「消息通知」形式下发（content.content_block），
            # 后续增量才走 STREAM_CHUNK / CHUNK_DELTA
            if not d:
                return
            for b in ((d.get("content") or {}).get("content_block") or []):
                bt = b.get("block_type")
                content = b.get("content") or {}
                if bt == 10000:
                    tb = content.get("text_block") or {}
                    if not saw_chunk_delta[0] and tb.get("text"):
                        sink.on_text(tb["text"])
                elif bt == 10040:
                    tb = content.get("thinking_block") or {}
                    t = tb.get("streaming_title") or tb.get("finish_title") or ""
                    if t:
                        emit_reason(t)
        elif ev == "SSE_ACK":
            if d:
                ack = d.get("ack_client_meta") or {}
                sink.on_conversation(ack.get("conversation_id", ""), ack.get("section_id", ""))
        elif ev == "SSE_REPLY_END":
            if d:
                mfa = d.get("msg_finish_attr") or {}
                sink.on_finish(d.get("end_type", 0), mfa.get("brief", ""))

    for raw in lines:
        if isinstance(raw, bytes):
            line = raw.decode("utf-8", "ignore")
        else:
            line = raw
        line = line.rstrip("\r\n")
        if line == "":
            dispatch()
            continue
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data.append(line[len("data:"):].strip())
        # 以 ':' 开头的注释帧忽略
    dispatch()


class QueueSink(Sink):
    CLOSED = object()

    def __init__(self):
        self.q = queue.Queue(maxsize=1024)
        self.final = []
        self.reason = []

    def _put(self, item):
        try:
            self.q.put_nowait(item)
        except queue.Full:
            pass

    def on_text(self, t):
        self.final.append(t)
        self._put(("text", t))

    def on_reasoning(self, t):
        self.reason.append(t)
        self._put(("reason", t))

    def on_conversation(self, conv, section):
        self._put(("conv", conv, section))

    def on_finish(self, end_type, brief):
        self._put(("finish", end_type, brief))

    def close(self):
        self.q.put(self.CLOSED)

    @property
    def final_text(self):
        return "".join(self.final)


class AccumSink(Sink):
    def __init__(self):
        self.final = []
        self.reason = []
        self.conv = ("", "")
        self.finish = (0, "")
        self.saw_finish = False

    def on_text(self, t):
        self.final.append(t)

    def on_reasoning(self, t):
        self.reason.append(t)

    def on_conversation(self, conv, section):
        self.conv = (conv, section)

    def on_finish(self, end_type, brief):
        self.saw_finish = True
        if brief and not self.finish[1]:
            self.finish = (end_type, brief)
        elif not self.finish[0]:
            self.finish = (end_type, brief)

    @property
    def final_text(self):
        return "".join(self.final)


def conversation_key(req, raw):
    meta = req.get("metadata")
    if isinstance(meta, dict):
        for k in ("conversation_id", "conversationId", "session_id"):
            v = meta.get(k)
            if isinstance(v, str) and v:
                return "c:" + v
    if req.get("user"):
        return "u:" + req["user"]
    for m in req.get("messages") or []:
        if m.get("role") == "user":
            return "h:" + hashlib.sha256(msg_text(m).encode("utf-8")).hexdigest()[:24]
    return "r:" + hashlib.sha256(raw).hexdigest()[:24]
