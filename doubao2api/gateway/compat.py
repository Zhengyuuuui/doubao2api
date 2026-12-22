# -*- coding: utf-8 -*-
"""协议兼容层：模型后缀/思考强度、工具调用桥接、Anthropic Messages、OpenAI Responses、内置 MCP Server。"""
import ast
import json
import os
import re
import time

from ..util import json_dumps_safe, new_uuid, short_hash, logf

TOOL_CALL_OPEN_TAG = "<doubao_tool_call>"
TOOL_CALL_CLOSE_TAG = "</doubao_tool_call>"
# 兼容模型偶尔写出的变体：<tool_call> / < doubao_tool_call > / </doubao_tool_call > 等
_TOOL_TAG_RE = re.compile(r"<\s*(?:doubao_)?tool_call\s*>", re.I)
_TOOL_CLOSE_RE = re.compile(r"<\s*/\s*(?:doubao_)?tool_call\s*>", re.I)

SYSTEM_FINGERPRINT = "fp_doubao2api"


# ---------------------------------------------------------------------------
# 模型后缀与思考强度
# ---------------------------------------------------------------------------
_MODEL_SUFFIXES = [
    ("-thinking", "5", True),
    ("-think", "5", True),
    ("-no-think", "0", False),
    ("-nothink", "0", False),
    ("-max", "7", False),
    ("-xhigh", "6", False),
    ("-high", "5", False),
    ("-medium", "4", False),
    ("-low", "3", False),
    ("-auto", "8", False),
]


def is_known_model(cfg, name):
    if not name:
        return False
    if name in (cfg.get("model_aliases") or {}):
        return True
    if name in (cfg.get("models") or []):
        return True
    return name == cfg.get("default_model")


def parse_model_modifiers(cfg, raw_model):
    """解析模型名后缀（-nothink / -think / -low ...），返回 dict(display_model, base_model, effort_override, think_tag)。"""
    name = (raw_model or "").strip() or (cfg.get("default_model") or "")
    res = {
        "display_model": name,
        "base_model": name,
        "effort_override": "",
        "think_tag": (cfg.get("reasoning_mode") or "reasoning_content").lower() == "think_tag",
    }
    if is_known_model(cfg, name):
        return res
    low = name.lower()
    for sfx, effort, think in _MODEL_SUFFIXES:
        if low.endswith(sfx) and len(name) > len(sfx):
            cand = name[: len(name) - len(sfx)]
            if is_known_model(cfg, cand):
                res["base_model"] = cand
                res["effort_override"] = effort
                if think:
                    res["think_tag"] = True
                break
    return res


def normalize_effort(v):
    s = (v if isinstance(v, str) else str(v or "")).strip().lower()
    if s == "":
        return ""
    if s in ("none", "off", "disabled", "0"):
        return "0"
    if s in ("auto", "自动", "8"):
        return "8"
    if s in ("minimal", "low", "低", "1", "3"):
        return "3"
    if s in ("medium", "中", "2", "4"):
        return "4"
    if s in ("high", "高", "5"):
        return "5"
    if s in ("xhigh", "极高", "6"):
        return "6"
    if s in ("max", "maximum", "最高", "7"):
        return "7"
    return ""


def resolve_effort(cfg, requested, override=""):
    e = normalize_effort(requested or "")
    if not e:
        e = override or ""
    if not e:
        e = normalize_effort(str((cfg.get("work_mode") or {}).get("reasoning_effort") or "")) or "4"
    return e


def estimate_tokens(s):
    if not s:
        return 0
    n = int(len(s) / 1.7 + 0.5)
    return n if n >= 1 else 1


def max_runes_for_tokens(max_tokens):
    if not max_tokens or max_tokens <= 0:
        return 0
    return max(1, int(max_tokens * 1.7))


def take_runes(s, budget):
    """按字符预算截取前缀，返回 (文本, 消耗字符数, 是否截断)。"""
    if budget <= 0:
        if not s:
            return "", 0, False
        return "", 0, True
    if len(s) <= budget:
        return s, len(s), False
    return s[:budget], budget, True


def tool_calls_payload_text(calls):
    return "".join((c.get("name") or "") + (c.get("arguments") or "") for c in calls or [])


def tool_call_runes(tc):
    return len(tc.get("name") or "") + len(tc.get("arguments") or "")


def filter_tool_calls_by_budget(calls, max_runes, used_runes):
    if max_runes <= 0 or not calls:
        for c in calls or []:
            used_runes += tool_call_runes(c)
        return list(calls or []), used_runes, False
    kept = []
    for c in calls:
        cost = tool_call_runes(c)
        if used_runes + cost > max_runes:
            return kept, used_runes, True
        used_runes += cost
        kept.append(c)
    return kept, used_runes, False


# ---------------------------------------------------------------------------
# 工具调用桥接（提示词注入 + 输出解析）
# ---------------------------------------------------------------------------
def convert_openai_tools(in_list):
    out = []
    for t in in_list or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else None
        if fn and (fn.get("name") or "").strip():
            out.append({"name": fn["name"].strip(),
                        "description": (fn.get("description") or "").strip(),
                        "parameters": fn.get("parameters")})
        elif (t.get("name") or "").strip():
            out.append({"name": t["name"].strip(),
                        "description": (t.get("description") or "").strip(),
                        "parameters": t.get("parameters")})
    return out


def parse_tool_choice(raw):
    """规范化 OpenAI / Anthropic 的 tool_choice：返回 auto|none|required|tool:<name>。"""
    if raw is None:
        return "auto"
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("none", "required", "auto"):
            return s
        if s == "any":
            return "required"
        return s or "auto"
    if isinstance(raw, dict):
        typ = str(raw.get("type") or "").strip().lower()
        if typ == "none":
            return "none"
        if typ in ("any", "required"):
            return "required"
        if typ in ("tool", "function"):
            n = (raw.get("name") or "").strip()
            if not n and isinstance(raw.get("function"), dict):
                n = (raw["function"].get("name") or "").strip()
            if n:
                return "tool:" + n
            return "required"
        # OpenAI 风格 {"type":"function","function":{"name":"x"}}
        if "function" in raw and isinstance(raw.get("function"), dict):
            n = (raw["function"].get("name") or "").strip()
            if n:
                return "tool:" + n
    return "auto"


def _compact_schema(raw):
    if raw is None:
        return "{}"
    try:
        s = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return "{}"
    if not s:
        return "{}"
    if len(s) > 1600:
        return s[:1600] + "..."
    return s


def _trim_runes(s, maxn):
    s = (s or "").strip()
    if len(s) <= maxn:
        return s
    return s[:maxn] + "…"


def build_tool_prompt(tools, tool_choice):
    if not tools or tool_choice == "none":
        return ""
    b = []
    b.append("[API工具调用协议]\n")
    b.append("1. 严禁调用豆包内置的本地/云端工具、技能文档（skill）、文件读写、终端命令或沙箱环境。\n")
    b.append("2. 你可以调用下方 <available_tools> 中由外部客户端（含本地工具与 MCP 工具）提供的工具。\n")
    b.append("3. 当需要调用工具时，必须且只能按如下精确 XML 格式输出（可连续输出多个以并行调用），输出完工具调用块后请立刻结束本轮回复，不要编造工具返回结果：\n")
    b.append(TOOL_CALL_OPEN_TAG + "\n")
    b.append('{"name": "工具名", "arguments": {"参数名": "参数值"}}\n')
    b.append(TOOL_CALL_CLOSE_TAG + "\n")
    b.append("4. arguments 必须是合法 JSON 对象：字符串里的双引号必须写成 \\\"，换行写成 \\n，反斜杠写成 \\\\；"
             "工具名必须与 <available_tools> 完全一致（保留所有下划线如 __）；不要在标签外重复输出 JSON；"
             "若不需要调用工具，请直接用纯文本回答，不要输出 " + TOOL_CALL_OPEN_TAG + " 标签。\n")
    b.append("5. 需要并行调用多个工具时，每个工具调用单独写一个 " + TOOL_CALL_OPEN_TAG + "..." +
             TOOL_CALL_CLOSE_TAG + " 块（不要把多个对象塞进同一个标签）；收到工具返回结果后，基于结果继续完成任务。\n")
    if tool_choice == "required":
        b.append("6. 【强制要求】本轮必须至少调用一个 <available_tools> 中的工具。\n")
    elif tool_choice.startswith("tool:"):
        b.append('6. 【强制要求】本轮必须调用工具 "%s"。\n' % tool_choice[5:])
    b.append("\n<available_tools>\n")
    for t in tools:
        b.append("- name: " + t["name"] + "\n")
        d = _trim_runes(t.get("description") or "", 360)
        if d:
            b.append("  description: " + d.replace("\n", " ") + "\n")
        b.append("  parameters: " + _compact_schema(t.get("parameters")) + "\n")
    b.append("</available_tools>\n\n")
    return "".join(b)


def _is_hex4(s, i):
    return i + 4 <= len(s) and all(c in "0123456789abcdefABCDEF" for c in s[i:i + 4])


def _quote_looks_closing(s, i):
    """判断字符串内第 i 个双引号是真闭合引号还是模型漏转义的内嵌引号。

    规则：真闭合引号后面（跳过空白）应紧跟 , : } ] 或结尾；若是 } / ] 则继续向后
    只允许出现闭括号/逗号/空白（或逗号后的下一个 key 引号），遇到代码内容则判为内嵌引号。
    """
    n = len(s)
    j = i + 1
    while j < n and s[j] in " \t\r\n":
        j += 1
    if j >= n:
        return True
    nxt = s[j]
    if nxt in ",:":
        return True
    if nxt not in "}]":
        return False
    saw_comma = False
    while j < n:
        ch = s[j]
        if ch in " \t\r\n":
            j += 1
            continue
        if ch in "}]":
            j += 1
            continue
        if ch == ",":
            saw_comma = True
            j += 1
            continue
        break
    if j >= n:
        return True
    if saw_comma and (s[j] == '"' or s[j] in "{[-0123456789tfn"):
        return True
    return False


def repair_tool_json(s):
    """修复模型在工具调用 JSON 里常见的轻微转义/控制字符/尾随逗号错误。"""
    out = []
    in_str = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if not in_str:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
                continue
            if ch == ",":
                j = i + 1
                while j < n and s[j] in " \t\r\n":
                    j += 1
                if j < n and s[j] in "}]":
                    i += 1
                    continue
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            if _quote_looks_closing(s, i):
                in_str = False
                out.append(ch)
            else:
                out.append('\\"')
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                out.append("\\\\")
                i += 1
                continue
            nxt = s[i + 1]
            if nxt in '"\\/bfnrt':
                out.append("\\")
                out.append(nxt)
                i += 2
                continue
            if nxt == "u":
                if _is_hex4(s, i + 2):
                    out.append(s[i:i + 6])
                    i += 6
                else:
                    out.append("\\\\u")
                    i += 2
                continue
            out.append("\\\\")
            i += 1
            continue
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _extract_json_envelope(s):
    start = -1
    for i, ch in enumerate(s):
        if ch in "{[":
            start = i
            break
    if start < 0:
        return ""
    end = -1
    for i in range(len(s) - 1, -1, -1):
        if s[i] in "}]":
            end = i
            break
    if end <= start:
        return ""
    return s[start:end + 1].strip()


def _balance_trailing_braces(s):
    in_str, esc, depth = False, False, 0
    for c in s:
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
    if not in_str and 0 < depth <= 3:
        return s + ("}" * depth)
    return s


def _find_last_top_comma(s):
    """返回最外层/任意对象内、不在字符串里的最后一个逗号位置；没有返回 -1。"""
    in_str = False
    esc = False
    last = -1
    depth = 0
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif ch == "," and depth > 0:
            last = i
    return last


def _close_truncated_json(s):
    """把被模型截断的 JSON 尽量补全：补未闭合字符串、删尾随逗号、按栈补右括号。"""
    if not s:
        return s
    in_str = False
    esc = False
    stack = []
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack and stack[-1] == ch:
                stack.pop()
    out = s.rstrip()
    if in_str:
        if out.endswith("\\"):
            out = out[:-1]
        out += '"'
    out = out.rstrip()
    if out.endswith(","):
        out = out[:-1].rstrip()
    if out.endswith(":"):
        out += " null"
    out += "".join(reversed(stack))
    return out


def _json_completion_candidates(base):
    """生成若干「把截断 JSON 修成可解析」的候选串：先补全，再逐步回退到上一个逗号成员。"""
    seen = set()
    cur = base
    for _ in range(12):
        cand = _close_truncated_json(cur)
        if cand and cand not in seen:
            seen.add(cand)
            yield cand
        idx = _find_last_top_comma(cur)
        if idx < 0:
            break
        cur = cur[:idx].rstrip()
        if not cur:
            break


def _normalize_args(raw):
    if raw is None:
        return "{}"
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return "{}"
        if s.startswith("```"):
            nl = s.find("\n")
            if nl >= 0:
                s = s[nl + 1:].strip()
            if s.endswith("```"):
                s = s[:-3].strip()
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return json_dumps_safe(obj)
        except Exception:
            try:
                obj = json.loads(repair_tool_json(s))
                if isinstance(obj, dict):
                    return json_dumps_safe(obj)
            except Exception:
                pass
        return "{}"
    if isinstance(raw, (dict, list)):
        return json_dumps_safe(raw)
    return "{}"


def _norm_key(v):
    v = (v or "").lower().strip().replace("_", " ").replace("-", " ")
    return " ".join(v.split())


class ToolStreamFilter:
    """流式拦截 <doubao_tool_call>...</doubao_tool_call>，普通文本零延迟透传。"""

    def __init__(self, tools, id_prefix="call_"):
        self.allowed = set(t["name"] for t in tools if t.get("name"))
        self.id_prefix = id_prefix or "call_"
        self.in_tag = False
        self.pending = ""
        self.calls = []
        self.seq = 0

    def _next_id(self):
        self.seq += 1
        return "%s%s_%d" % (self.id_prefix, new_uuid().replace("-", "")[:12], self.seq)

    def _normalize_call(self, item):
        if not isinstance(item, dict):
            return None
        src = item
        fn = item.get("function")
        if isinstance(fn, dict):
            src = dict(item)
            src.update(fn)
        name = str(src.get("name") or item.get("tool") or src.get("tool_name") or "").strip()
        if not name:
            return None
        if self.allowed and name not in self.allowed:
            want = _norm_key(name)
            matched = ""
            for cand in self.allowed:
                if _norm_key(cand) == want:
                    if matched:
                        matched = ""
                        break
                    matched = cand
            if not matched:
                return None
            name = matched
        args_raw = None
        for k in ("arguments", "input", "args", "params", "parameters"):
            if k in src and src[k] is not None:
                args_raw = src[k]
                break
        return {"id": self._next_id(), "name": name, "arguments": _normalize_args(args_raw)}

    def _parse_call_json(self, s):
        try:
            d = json.loads(s)
        except Exception:
            d = None
            ss = (s or "").strip()
            # 模型偶尔输出 Python 风格单引号字典（{'name': 'edit', ...}）
            if 0 < len(ss) <= 200000 and ss[0] in "{[":
                try:
                    d = ast.literal_eval(ss)
                except Exception:
                    d = None
            if d is None:
                return []
        if isinstance(d, dict):
            # 一些模型会包一层 {"tool_calls": [...]} 或 {"tool_call": {...}}
            inner = d.get("tool_calls")
            if isinstance(inner, list) and not (d.get("name") or d.get("function")):
                out = [c for c in (self._normalize_call(x) for x in inner) if c]
                if out:
                    return out
            one = d.get("tool_call")
            if isinstance(one, dict) and not (d.get("name") or d.get("function")):
                c = self._normalize_call(one)
                if c:
                    return [c]
            c = self._normalize_call(d)
            return [c] if c else []
        if isinstance(d, list) and d and all(isinstance(x, dict) for x in d):
            out = [c for c in (self._normalize_call(x) for x in d) if c]
            if out:
                return out
        return []

    def _parse_concat(self, s):
        dec = json.JSONDecoder()
        idx = 0
        out = []
        n = len(s)
        while idx < n:
            while idx < n and s[idx] in " \t\r\n":
                idx += 1
            if idx >= n:
                break
            try:
                obj, end = dec.raw_decode(s, idx)
            except Exception:
                break
            if end <= idx:
                break
            if isinstance(obj, dict):
                try:
                    c = self._normalize_call(obj)
                except Exception:
                    c = None
                if c:
                    out.append(c)
            idx = end
        return out

    def _parse_payload(self, raw):
        try:
            return self._parse_payload_unsafe(raw)
        except Exception:
            # 工具调用解析绝不能把异常抛到流式输出层（否则会掐断整个 SSE 连接）；
            # 解析失败时按普通文本回退即可。
            return []

    def _parse_payload_unsafe(self, raw):
        s = raw.strip()
        if s.startswith("```"):
            nl = s.find("\n")
            if nl >= 0:
                s = s[nl + 1:]
            s = s.strip()
            if s.endswith("```"):
                s = s[:-3].strip()
        if not s:
            return []
        repaired = repair_tool_json(s)
        bases = [repaired] if repaired == s else [repaired, s]
        for base in bases:
            calls = self._parse_call_json(base)
            if calls:
                return calls
            env = _extract_json_envelope(base)
            if env and env != base:
                calls = self._parse_call_json(env)
                if calls:
                    return calls
            balanced = _balance_trailing_braces(base)
            if balanced != base:
                calls = self._parse_call_json(balanced)
                if calls:
                    return calls
            # 截断的 JSON（字符串未闭合 / 括号未闭合 / 成员不完整）
            for cand in _json_completion_candidates(base):
                calls = self._parse_call_json(cand)
                if calls:
                    return calls
            # 标签内混入了说明文字（可能自带 { }）：从每个 { 起点尝试解析
            for idx in [i for i, ch in enumerate(base) if ch == "{"][:20]:
                sub = base[idx:]
                calls = self._parse_call_json(sub)
                if calls:
                    return calls
                for cand in _json_completion_candidates(sub):
                    calls = self._parse_call_json(cand)
                    if calls:
                        return calls
            calls = self._parse_concat(base)
            if calls:
                return calls
        return []

    def feed(self, chunk):
        if not chunk:
            return ""
        self.pending += chunk
        out = []
        while True:
            if not self.in_tag:
                m_open = _TOOL_TAG_RE.search(self.pending)
                m_close = _TOOL_CLOSE_RE.search(self.pending)
                if m_close and (not m_open or m_close.start() < m_open.start()):
                    # 孤立的 </doubao_tool_call>（模型复读 / 上一轮泄漏）直接丢弃，不输出给客户端
                    out.append(self.pending[:m_close.start()])
                    self.pending = self.pending[m_close.end():]
                    continue
                if m_open:
                    out.append(self.pending[:m_open.start()])
                    self.pending = self.pending[m_open.end():]
                    self.in_tag = True
                    continue
                keep = _partial_open_len(self.pending)
                if keep < len(self.pending):
                    out.append(self.pending[: len(self.pending) - keep])
                    self.pending = self.pending[len(self.pending) - keep:]
                break
            m = _TOOL_CLOSE_RE.search(self.pending)
            if not m:
                break
            raw_body = self.pending[:m.start()]
            self.pending = self.pending[m.end():]
            self.in_tag = False
            parsed = self._parse_payload(raw_body)
            if parsed:
                self.calls.extend(parsed)
            elif raw_body.strip():
                out.append(TOOL_CALL_OPEN_TAG + raw_body + TOOL_CALL_CLOSE_TAG)
            # 空标签块（只有空白）直接丢弃
        return "".join(out)

    def flush(self):
        rem = ""
        if self.in_tag:
            if self.pending.strip():
                parsed = self._parse_payload(self.pending)
                if parsed:
                    self.calls.extend(parsed)
                else:
                    rem = TOOL_CALL_OPEN_TAG + self.pending
            # 空/纯空白标签块丢弃
        else:
            p = self.pending
            if p and not (p.startswith("<") and _partial_open_len(p) == len(p)):
                rem = p
        self.pending = ""
        self.in_tag = False
        return rem, list(self.calls)

def _partial_prefix_len(s, tag):
    maxn = min(len(s), len(tag) - 1)
    for n in range(maxn, 0, -1):
        if s.endswith(tag[:n]):
            return n
    return 0


_PARTIAL_TAG_FULL = ("doubao_tool_call", "tool_call", "/doubao_tool_call", "/tool_call")


def _partial_open_len(s):
    """返回尾部可能是开口/闭合标签前缀（容忍空白与 <tool_call> 变体）的长度。"""
    maxn = min(len(s), 32)
    for n in range(maxn, 0, -1):
        tail = s[-n:]
        if not tail.startswith("<"):
            continue
        body = re.sub(r"\s+", "", tail[1:]).lower()
        if any(f.startswith(body) for f in _PARTIAL_TAG_FULL):
            return n
    return 0


def extract_tool_calls(full, tools, id_prefix="call_"):
    """非流式一次性提取文本与工具调用。"""
    f = ToolStreamFilter(tools, id_prefix)
    s1 = f.feed(full)
    s2, calls = f.flush()
    text = (s1 + s2).strip()
    if not calls and text:
        # 模型漏写 <doubao_tool_call> 标签、整段就是 JSON 调用对象时的兜底（仅非流式）
        cand = text
        if cand.startswith("```"):
            nl = cand.find("\n")
            if nl >= 0:
                cand = cand[nl + 1:]
            cand = cand.strip()
            if cand.endswith("```"):
                cand = cand[:-3].strip()
        if 0 < len(cand) <= 200000 and cand[0] in "{[":
            parsed = f._parse_payload(cand)
            if parsed:
                return "", parsed
    return text, calls


# ---------------------------------------------------------------------------
# 请求元信息（模型后缀、思考强度、工具、图片）
# ---------------------------------------------------------------------------
def prepare_chat_meta(srv, req):
    cfg = srv.cfg
    mod = parse_model_modifiers(cfg, req.get("model") or "")
    base_model = mod["base_model"]
    from ..config import resolve_model
    model_key = resolve_model(cfg, base_model)
    effort = normalize_effort(req.get("reasoning_effort") or "")
    if not effort:
        effort = mod["effort_override"]
    effort = resolve_effort(cfg, effort)
    tools = req.get("_tools")
    if tools is None:
        tools = convert_openai_tools(req.get("tools"))
    else:
        tools = list(tools or [])
    tool_choice = req.get("_tool_choice")
    if tool_choice is None:
        tool_choice = parse_tool_choice(req.get("tool_choice"))
    max_tokens = req.get("_max_tokens")
    if max_tokens is None:
        max_tokens = req.get("max_completion_tokens") or req.get("max_tokens") or 0
    try:
        max_tokens = int(max_tokens or 0)
    except Exception:
        max_tokens = 0
    so = req.get("stream_options") if isinstance(req.get("stream_options"), dict) else {}
    include_usage = bool(req.get("_include_usage") or so.get("include_usage"))
    from ..core.doubao import msg_text
    prompt_tokens = 0
    for m in req.get("messages") or []:
        if isinstance(m, dict):
            prompt_tokens += 0 if not msg_text(m) else estimate_tokens(msg_text(m))
    meta = {
        "display_model": mod["display_model"],
        "base_model": base_model,
        "model_key": model_key,
        "effort": effort,
        "think_tag": bool(mod["think_tag"]),
        "tools": tools,
        "tool_choice": tool_choice,
        "max_tokens": max_tokens,
        "include_usage": include_usage,
        "prompt_tokens": prompt_tokens,
    }
    req["_meta"] = meta
    return meta


# ---------------------------------------------------------------------------
# Anthropic /v1/messages
# ---------------------------------------------------------------------------
def extract_anthropic_text(raw):
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts = []
        for blk in raw:
            if not isinstance(blk, dict):
                continue
            t = blk.get("type")
            if t == "text":
                if blk.get("text"):
                    parts.append(blk["text"])
            elif t == "tool_result":
                s = extract_anthropic_text(blk.get("content"))
                if s:
                    parts.append(s)
        return "\n".join(parts)
    return ""


def extract_anthropic_parts(raw):
    """把 Anthropic 的 content（字符串或块列表）转成 (text, image_parts)。

    tool_use / tool_result 会被规整成文本里的工具调用标签或 [工具返回] 说明。
    """
    if raw is None:
        return "", []
    if isinstance(raw, str):
        return raw, []
    if not isinstance(raw, list):
        return "", []
    b = []
    imgs = []
    for blk in raw:
        if not isinstance(blk, dict):
            continue
        t = blk.get("type")
        if t == "text":
            if blk.get("text"):
                b.append(blk["text"])
        elif t == "image":
            src = blk.get("source") if isinstance(blk.get("source"), dict) else {}
            st = str(src.get("type") or "").strip().lower()
            if st == "base64" and (src.get("data") or "").strip():
                mt = (src.get("media_type") or "").strip() or "image/png"
                imgs.append({"type": "image", "source": {"type": "base64", "media_type": mt,
                                                         "data": src["data"].strip()}})
            elif st == "url" and (src.get("url") or "").strip():
                imgs.append({"type": "image_url", "image_url": {"url": src["url"].strip()}})
        elif t == "tool_use":
            name = str(blk.get("name") or "").strip()
            if name:
                inp = blk.get("input")
                args = json.dumps(inp if inp is not None else {}, ensure_ascii=False)
                b.append(TOOL_CALL_OPEN_TAG + '{"name":' + json.dumps(name, ensure_ascii=False) +
                         ',"arguments":' + args + '}' + TOOL_CALL_CLOSE_TAG)
        elif t == "tool_result":
            sub_text, sub_imgs = extract_anthropic_parts(blk.get("content"))
            hdr = "[工具返回"
            if blk.get("tool_use_id"):
                hdr += " id=" + str(blk["tool_use_id"])
            if blk.get("is_error"):
                hdr += " error=true"
            hdr += "]\n"
            if not sub_text and not sub_imgs:
                sub_text = "(empty)"
            b.append(hdr + sub_text)
            imgs.extend(sub_imgs)
    return "\n".join(b), imgs


def anthropic_to_internal(areq, cfg):
    """Anthropic 请求 -> 内部 OpenAI 风格请求字典。校验失败抛 ValueError。"""
    msgs = []
    sys_text = extract_anthropic_text(areq.get("system")).strip()
    if sys_text:
        msgs.append({"role": "system", "content": sys_text})
    for m in areq.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        text, imgs = extract_anthropic_parts(m.get("content"))
        if not text and not imgs:
            continue
        if not imgs:
            msgs.append({"role": role, "content": text})
        else:
            parts = []
            if text:
                parts.append({"type": "text", "text": text})
            parts.extend(imgs)
            msgs.append({"role": role, "content": parts})
    if not msgs:
        raise ValueError("缺少可用消息内容")

    tools = []
    for t in areq.get("tools") or []:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        tools.append({"name": name, "description": str(t.get("description") or "").strip(),
                      "parameters": t.get("input_schema")})
    tool_choice = parse_tool_choice(areq.get("tool_choice"))

    effort = ""
    th = areq.get("thinking")
    if isinstance(th, dict):
        typ = str(th.get("type") or "").lower()
        budget = th.get("budget_tokens") or 0
        if typ == "disabled":
            effort = "0"
        elif typ == "enabled":
            if 0 < budget <= 2048:
                effort = "3"
            elif 2048 < budget <= 8192:
                effort = "5"
            else:
                effort = "7"

    req = {
        "model": areq.get("model") or cfg.get("default_model") or "",
        "messages": msgs,
        "stream": bool(areq.get("stream")),
        "max_tokens": int(areq.get("max_tokens") or 0),
        "_max_tokens": int(areq.get("max_tokens") or 0),
        "_tools": tools,
        "_tool_choice": tool_choice,
        "reasoning_effort": effort,
        "metadata": areq.get("metadata") if isinstance(areq.get("metadata"), dict) else {},
    }
    meta_md = areq.get("metadata")
    if isinstance(meta_md, dict) and isinstance(meta_md.get("user_id"), str):
        req["user"] = meta_md["user_id"]
    return req


def anthropic_error(status, msg):
    err_type = "api_error"
    if status in (400, 413):
        err_type = "invalid_request_error"
    elif status == 401:
        err_type = "authentication_error"
    elif status == 403:
        err_type = "permission_error"
    elif status == 404:
        err_type = "not_found_error"
    elif status == 429:
        err_type = "rate_limit_error"
    elif status == 503:
        err_type = "overloaded_service_unavailable"
        err_type = "overloaded_error"
    return {"type": "error", "error": {"type": err_type, "message": msg}}


def _anthropic_event(event, data):
    return "event: %s\ndata: %s\n\n" % (event, json_dumps_safe(data))


def _pump_into_queue(resp, sink):
    import threading
    from ..core.doubao import pump

    def worker():
        try:
            pump(resp, sink)
        except Exception as e:  # noqa
            sink.err = e
        finally:
            try:
                sink.close()
            except Exception:
                pass

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t


def _drain_sink_sync(resp):
    from ..core.doubao import AccumSink, pump
    sink = AccumSink()
    err = None
    try:
        pump(resp, sink)
    except Exception as e:
        err = e
    return sink, err


def anthropic_whole_response(srv, req, raw, key_id):
    """返回 (http_status, dict_body)。"""
    started = time.time()
    try:
        resp, name, err = srv.run_chat(req, raw, key_id)
    except ValueError as e:
        return 400, anthropic_error(400, str(e))
    if err:
        status = err.get("status") or 502
        return status, anthropic_error(status, err.get("message", "上游错误"))
    meta = req.get("_meta") or {}
    sink, perr = _drain_sink_sync(resp)
    if perr is not None:
        return 502, anthropic_error(502, "上游流读取失败: %s" % perr)
    if not sink.saw_finish:
        return 502, anthropic_error(502, "上游流未收到结束事件即关闭 (unexpected EOF)")
    conv_key = srv._conv_key(req, raw, key_id)
    if sink.conv[0]:
        srv._set_conv(conv_key, sink.conv[0], sink.conv[1])

    raw_text = sink.final_text
    brief = sink.finish[1] if getattr(sink, "finish", None) else ""
    if not raw_text:
        raw_text = brief
    raw_reason = "".join(sink.reason)
    if not raw_text and not raw_reason:
        return 502, anthropic_error(502, "上游没有返回内容")

    tools = meta.get("tools") or []
    tool_choice = meta.get("tool_choice") or "auto"
    text = raw_text
    raw_calls = []
    if tools and tool_choice != "none":
        text, raw_calls = extract_tool_calls(text, tools, "toolu_")
    extracted_text = text
    reasoning = raw_reason
    tool_calls = list(raw_calls)
    stop_reason = "end_turn"
    max_tokens = meta.get("max_tokens") or 0
    budget = max_runes_for_tokens(max_tokens)
    if budget > 0:
        rem = budget
        r_part, r_used, r_cut = take_runes(reasoning, rem)
        reasoning = r_part
        rem -= r_used
        if r_cut:
            text = ""
            tool_calls = []
            stop_reason = "max_tokens"
        else:
            t_part, t_used, t_cut = take_runes(text, rem)
            text = t_part
            rem -= t_used
            if t_cut:
                tool_calls = []
                stop_reason = "max_tokens"
            elif raw_calls:
                tool_calls, _, tc_cut = filter_tool_calls_by_budget(raw_calls, budget, budget - rem)
                if tc_cut:
                    stop_reason = "max_tokens"
    content = []
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning})
    if text:
        content.append({"type": "text", "text": text})
    for tc in tool_calls:
        try:
            inp = json.loads(tc["arguments"])
            if not isinstance(inp, dict):
                inp = {}
        except Exception:
            inp = {}
        content.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": inp})
    if stop_reason != "max_tokens" and tool_calls:
        stop_reason = "tool_use"
    out_tok = estimate_tokens(text + reasoning + tool_calls_payload_text(tool_calls))
    if stop_reason == "max_tokens" and max_tokens > 0:
        att = estimate_tokens(extracted_text + raw_reason + tool_calls_payload_text(raw_calls))
        if att > out_tok:
            out_tok = att
        out_tok = min(out_tok, max_tokens)
    payload = {
        "id": "msg_" + short_hash(conv_key + new_uuid()),
        "type": "message",
        "role": "assistant",
        "model": meta.get("display_model") or req.get("model", ""),
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": meta.get("prompt_tokens") or 0, "output_tokens": out_tok},
    }
    chars = len(text)
    lat = int((time.time() - started) * 1000)
    srv._log("ok acct=%s model=%s proto=anthropic stream=false stop=%s latency=%dms chars=%d",
             name, meta.get("display_model"), stop_reason, lat, chars)
    try:
        srv.record_usage(key_id, meta.get("display_model") or "", chars, 200, lat, conv_key, name or "", "")
    except Exception:
        pass
    return 200, payload


def anthropic_stream_gen(srv, req, raw, key_id):
    """Anthropic SSE 事件流生成器（同步 generator）。"""
    started = time.time()
    meta = req.get("_meta") or {}
    display_model = meta.get("display_model") or ""
    max_tokens = meta.get("max_tokens") or 0
    tools = meta.get("tools") or []
    tool_choice = meta.get("tool_choice") or "auto"

    try:
        resp, name, err = srv.run_chat(req, raw, key_id)
    except ValueError as e:
        yield _anthropic_event("error", anthropic_error(400, str(e)))
        return
    if err:
        yield _anthropic_event("error", anthropic_error(err.get("status") or 502, err.get("message", "")))
        return
    meta = req.get("_meta") or meta
    display_model = meta.get("display_model") or display_model
    max_tokens = meta.get("max_tokens") or max_tokens
    tools = meta.get("tools") or tools
    tool_choice = meta.get("tool_choice") or tool_choice

    from ..core.doubao import QueueSink
    sink = QueueSink()
    _pump_into_queue(resp, sink)
    conv_key = srv._conv_key(req, raw, key_id)
    msg_id = "msg_" + short_hash(conv_key + new_uuid())
    yield _anthropic_event("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": display_model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": meta.get("prompt_tokens") or 0, "output_tokens": 0},
        },
    })

    hb = float((srv.cfg.get("upstream") or {}).get("heartbeat_seconds") or 15)
    last_hb = time.monotonic()
    cur_type = ""
    cur_idx = -1
    wrote = False
    saw_raw_text = False
    saw_finish = False
    max_runes = max_runes_for_tokens(max_tokens)
    used_runes = 0
    emitted_text = []
    emitted_reason = []
    hit_max = False
    tool_filter = ToolStreamFilter(tools, "toolu_") if (tools and tool_choice != "none") else None
    brief_fallback = ""

    def close_block():
        nonlocal cur_type
        if cur_type != "":
            cur_type = ""
            return _anthropic_event("content_block_stop", {"type": "content_block_stop", "index": cur_idx})
        return ""

    def apply_budget(chunk):
        nonlocal used_runes, hit_max
        if max_runes <= 0:
            used_runes += len(chunk)
            return chunk, False
        rem = max_runes - used_runes
        if rem <= 0:
            return "", True
        part, used, cut = take_runes(chunk, rem)
        used_runes += used
        return part, cut

    def open_block(kind):
        nonlocal cur_type, cur_idx
        if cur_type == kind:
            return ""
        out = ""
        if cur_type != "":
            out += _anthropic_event("content_block_stop", {"type": "content_block_stop", "index": cur_idx})
        cur_idx += 1
        cur_type = kind
        if kind == "thinking":
            out += _anthropic_event("content_block_start", {
                "type": "content_block_start", "index": cur_idx,
                "content_block": {"type": "thinking", "thinking": ""}})
        else:
            out += _anthropic_event("content_block_start", {
                "type": "content_block_start", "index": cur_idx,
                "content_block": {"type": "text", "text": ""}})
        return out

    while not hit_max:
        try:
            ev = sink.q.get(timeout=0.2)
        except Exception:
            ev = None
        if time.monotonic() - last_hb >= hb:
            last_hb = time.monotonic()
            yield _anthropic_event("ping", {"type": "ping"})
        if ev is None:
            continue
        if ev is sink.CLOSED:
            if not saw_finish:
                break
            break
        kind = ev[0]
        if kind == "conv":
            srv._set_conv(conv_key, ev[1], ev[2])
        elif kind == "reason":
            part, cut = apply_budget(ev[1])
            if part:
                out = open_block("thinking")
                if out:
                    yield out
                emitted_reason.append(part)
                yield _anthropic_event("content_block_delta", {
                    "type": "content_block_delta", "index": cur_idx,
                    "delta": {"type": "thinking_delta", "thinking": part}})
            if cut:
                hit_max = True
        elif kind == "text":
            if ev[1]:
                saw_raw_text = True
            chunk = ev[1]
            if tool_filter is not None:
                chunk = tool_filter.feed(chunk)
            part, cut = apply_budget(chunk)
            if part:
                out = open_block("text")
                if out:
                    yield out
                wrote = True
                emitted_text.append(part)
                yield _anthropic_event("content_block_delta", {
                    "type": "content_block_delta", "index": cur_idx,
                    "delta": {"type": "text_delta", "text": part}})
            if cut:
                hit_max = True
        elif kind == "finish":
            saw_finish = True
            brief = ev[2] if len(ev) > 2 else ""
            if brief and not brief_fallback:
                brief_fallback = brief
            if brief and not wrote and not saw_raw_text and not emitted_text:
                chunk = brief
                if tool_filter is not None:
                    chunk = tool_filter.feed(chunk)
                part, cut = apply_budget(chunk)
                if part:
                    out = open_block("text")
                    if out:
                        yield out
                    wrote = True
                    emitted_text.append(part)
                    yield _anthropic_event("content_block_delta", {
                        "type": "content_block_delta", "index": cur_idx,
                        "delta": {"type": "text_delta", "text": part}})
                if cut:
                    hit_max = True

    if not saw_finish:
        yield _anthropic_event("error", anthropic_error(502, "上游流未收到结束事件即关闭 (unexpected EOF)"))
        yield ""
        return

    raw_calls = []
    tool_calls = []
    if tool_filter is not None and not hit_max:
        rem, calls = tool_filter.flush()
        if rem:
            part, cut = apply_budget(rem)
            if part:
                out = open_block("text")
                if out:
                    yield out
                wrote = True
                emitted_text.append(part)
                yield _anthropic_event("content_block_delta", {
                    "type": "content_block_delta", "index": cur_idx,
                    "delta": {"type": "text_delta", "text": part}})
            if cut:
                hit_max = True
        raw_calls = calls
        if hit_max:
            tool_calls = []
        else:
            tool_calls, used_runes, tc_cut = filter_tool_calls_by_budget(calls, max_runes, used_runes)
            if tc_cut:
                hit_max = True

    if not wrote and not tool_calls and not emitted_text and not emitted_reason and not hit_max:
        out = open_block("text")
        if out:
            yield out
        yield _anthropic_event("content_block_delta", {
            "type": "content_block_delta", "index": cur_idx,
            "delta": {"type": "text_delta", "text": "(空响应)"}})

    out = close_block()
    if out:
        yield out
    for tc in tool_calls:
        cur_idx += 1
        yield _anthropic_event("content_block_start", {
            "type": "content_block_start", "index": cur_idx,
            "content_block": {"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": {}}})
        yield _anthropic_event("content_block_delta", {
            "type": "content_block_delta", "index": cur_idx,
            "delta": {"type": "input_json_delta", "partial_json": tc["arguments"]}})
        yield _anthropic_event("content_block_stop", {"type": "content_block_stop", "index": cur_idx})

    stop_reason = "end_turn"
    if hit_max:
        stop_reason = "max_tokens"
    elif tool_calls:
        stop_reason = "tool_use"
    full_text = "".join(emitted_text)
    reason_str = "".join(emitted_reason)
    out_tok = estimate_tokens(full_text + reason_str + tool_calls_payload_text(tool_calls))
    yield _anthropic_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": out_tok}})
    yield _anthropic_event("message_stop", {"type": "message_stop"})
    chars = len(full_text)
    lat = int((time.time() - started) * 1000)
    srv._log("ok acct=%s model=%s proto=anthropic stream=true stop=%s latency=%dms chars=%d",
             name, display_model, stop_reason, lat, chars)
    try:
        srv.record_usage(key_id, display_model, chars, 200, lat, conv_key, name or "", "")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# OpenAI Responses API
# ---------------------------------------------------------------------------
def parse_responses_input(instructions, raw_input):
    msgs = []
    if isinstance(instructions, str) and instructions.strip():
        msgs.append({"role": "system", "content": instructions.strip()})
    if raw_input is None:
        return msgs
    if isinstance(raw_input, str):
        if raw_input.strip():
            msgs.append({"role": "user", "content": raw_input})
        return msgs
    if not isinstance(raw_input, list):
        raise ValueError("input 必须是字符串或消息数组")

    def _norm_parts(parts):
        norm = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            pt = str(p.get("type") or "").lower().strip()
            if pt in ("input_text", "output_text", "text"):
                t = p.get("text")
                if isinstance(t, str) and t:
                    norm.append({"type": "text", "text": t})
            elif pt in ("input_image", "image_url"):
                iu = p.get("image_url")
                if iu is not None:
                    norm.append({"type": "image_url", "image_url": iu})
        return norm

    for it in raw_input:
        if not isinstance(it, dict):
            continue
        it_type = str(it.get("type") or "").lower().strip()
        name = it.get("name") or ""
        call_id = it.get("call_id") or ""
        if it_type == "function_call" and str(name).strip():
            args = str(it.get("arguments") or "").strip() or "{}"
            call_txt = (TOOL_CALL_OPEN_TAG + '{"name":' + json.dumps(name, ensure_ascii=False) +
                        ',"arguments":' + args + '}' + TOOL_CALL_CLOSE_TAG)
            msgs.append({"role": "assistant", "content": call_txt})
            continue
        if it_type == "function_call_output":
            outv = it.get("output")
            if isinstance(outv, str):
                msgs.append({"role": "tool", "name": name, "tool_call_id": call_id, "content": outv})
                continue
            if isinstance(outv, list) and outv:
                norm = _norm_parts(outv)
                if norm:
                    msgs.append({"role": "tool", "name": name, "tool_call_id": call_id, "content": norm})
                    continue
            s = json.dumps(outv, ensure_ascii=False) if outv is not None else ""
            msgs.append({"role": "tool", "name": name, "tool_call_id": call_id, "content": s})
            continue
        role = str(it.get("role") or "").lower().strip() or "user"
        if role == "developer":
            role = "system"
        content = it.get("content")
        if content is None and it.get("output") is not None:
            content = it.get("output")
        if content is None and str(it.get("text") or "").strip():
            msgs.append({"role": role, "content": str(it["text"])})
            continue
        if isinstance(content, str):
            if content:
                msgs.append({"role": role, "content": content})
            continue
        if isinstance(content, list) and content:
            norm = _norm_parts(content)
            if norm:
                msgs.append({"role": role, "content": norm})
    return msgs


def responses_to_internal(rreq, cfg):
    if int(rreq.get("max_output_tokens") or 0) < 0:
        raise ValueError("max_output_tokens 不能为负数")
    msgs = parse_responses_input(rreq.get("instructions"), rreq.get("input"))
    if not msgs:
        raise ValueError("input 不能为空")
    reasoning = rreq.get("reasoning")
    effort = ""
    if isinstance(reasoning, dict):
        effort = normalize_effort(reasoning.get("effort") or "") or ""
    tools = convert_openai_tools(rreq.get("tools"))
    tool_choice = parse_tool_choice(rreq.get("tool_choice"))
    req = {
        "model": rreq.get("model") or cfg.get("default_model") or "",
        "messages": msgs,
        "stream": bool(rreq.get("stream")),
        "max_tokens": int(rreq.get("max_output_tokens") or 0),
        "_max_tokens": int(rreq.get("max_output_tokens") or 0),
        "_tools": tools,
        "_tool_choice": tool_choice,
        "reasoning_effort": effort,
        "user": rreq.get("user") or "",
        "metadata": rreq.get("metadata") if isinstance(rreq.get("metadata"), dict) else {},
    }
    return req


def build_response_object(resp_id, model, status, created_at, reason_id="", reason_text="",
                          reason_status="", item_id="", text="", in_tok=0, out_tok=0,
                          reason_tok=0, calls=None):
    output = []
    if reason_id and reason_text:
        rs = reason_status or "completed"
        output.append({
            "id": reason_id, "type": "reasoning", "status": rs,
            "summary": [{"type": "summary_text", "text": reason_text}],
        })
    if item_id:
        item_status = "in_progress"
        if status in ("completed", "incomplete"):
            item_status = status
        output.append({
            "id": item_id, "type": "message", "status": item_status, "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        })
    for tc in calls or []:
        output.append({
            "id": "fc_" + tc["id"][5:] if tc["id"].startswith("call_") else "fc_" + tc["id"],
            "type": "function_call", "status": "completed", "call_id": tc["id"],
            "name": tc["name"], "arguments": tc["arguments"],
        })
    resp = {
        "id": resp_id, "object": "response", "created_at": created_at, "status": status,
        "model": model, "output": output,
    }
    if status == "incomplete":
        resp["incomplete_details"] = {"reason": "max_output_tokens"}
    if status in ("completed", "incomplete"):
        resp["output_text"] = text
        resp["usage"] = {
            "input_tokens": in_tok,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": out_tok,
            "output_tokens_details": {"reasoning_tokens": reason_tok},
            "total_tokens": in_tok + out_tok,
        }
    return resp


def _responses_event(event, data):
    return "event: %s\ndata: %s\n\n" % (event, json_dumps_safe(data))


def responses_whole_response(srv, req, raw, key_id):
    started = time.time()
    try:
        resp, name, err = srv.run_chat(req, raw, key_id)
    except ValueError as e:
        return 400, {"error": {"message": str(e), "type": "invalid_request_error", "code": "bad_input"}}
    if err:
        status = err.get("status") or 502
        return status, {"error": {"message": err.get("message", ""), "type": "api_error", "code": "upstream_error"}}
    meta = req.get("_meta") or {}
    sink, perr = _drain_sink_sync(resp)
    if perr is not None:
        return 502, {"error": {"message": "上游响应流中断: %s" % perr, "type": "api_error", "code": "upstream_stream_error"}}
    if not sink.saw_finish:
        return 502, {"error": {"message": "上游流未收到结束事件即关闭 (unexpected EOF)", "type": "api_error",
                               "code": "upstream_stream_error"}}
    conv_key = srv._conv_key(req, raw, key_id)
    if sink.conv[0]:
        srv._set_conv(conv_key, sink.conv[0], sink.conv[1])
    raw_text = sink.final_text
    brief = sink.finish[1] if getattr(sink, "finish", None) else ""
    if not raw_text:
        raw_text = brief
    raw_reason = "".join(sink.reason)
    if not raw_text and not raw_reason:
        return 502, {"error": {"message": "上游没有返回内容（empty_response）", "type": "api_error",
                               "code": "empty_response"}}
    tools = meta.get("tools") or []
    tool_choice = meta.get("tool_choice") or "auto"
    text = raw_text
    raw_calls = []
    if tools and tool_choice != "none":
        text, raw_calls = extract_tool_calls(text, tools, "call_")
    extracted_text = text
    reasoning = raw_reason
    tool_calls = list(raw_calls)
    resp_status = "completed"
    reason_status = "completed"
    max_tokens = meta.get("max_tokens") or 0
    budget = max_runes_for_tokens(max_tokens)
    if budget > 0:
        rem = budget
        r_part, r_used, r_cut = take_runes(reasoning, rem)
        reasoning = r_part
        rem -= r_used
        if r_cut:
            text = ""
            tool_calls = []
            resp_status = "incomplete"
            reason_status = "incomplete"
        else:
            t_part, t_used, t_cut = take_runes(text, rem)
            text = t_part
            rem -= t_used
            if t_cut:
                tool_calls = []
                resp_status = "incomplete"
            elif raw_calls:
                tool_calls, _, tc_cut = filter_tool_calls_by_budget(raw_calls, budget, budget - rem)
                if tc_cut:
                    resp_status = "incomplete"
    resp_id = "resp_" + short_hash(conv_key + new_uuid())
    reason_id = ("rs_" + short_hash(new_uuid())) if reasoning else ""
    msg_id = ""
    if text or (not tool_calls and not reasoning and resp_status == "completed"):
        msg_id = "msg_" + short_hash(new_uuid())
    reason_tok = estimate_tokens(reasoning)
    out_tok = estimate_tokens(text + reasoning + tool_calls_payload_text(tool_calls))
    if resp_status == "incomplete" and max_tokens > 0:
        att = estimate_tokens(extracted_text + raw_reason + tool_calls_payload_text(raw_calls))
        if att > out_tok:
            out_tok = att
        out_tok = min(out_tok, max_tokens)
    if reason_tok > out_tok:
        reason_tok = out_tok
    payload = build_response_object(
        resp_id, meta.get("display_model") or "", resp_status, int(time.time()),
        reason_id, reasoning, reason_status, msg_id, text,
        meta.get("prompt_tokens") or 0, out_tok, reason_tok, tool_calls)
    chars = len(text)
    lat = int((time.time() - started) * 1000)
    srv._log("ok acct=%s model=%s proto=responses stream=false status=%s latency=%dms chars=%d",
             name, meta.get("display_model"), resp_status, lat, chars)
    try:
        srv.record_usage(key_id, meta.get("display_model") or "", chars, 200, lat, conv_key, name or "", "")
    except Exception:
        pass
    return 200, payload


def responses_stream_gen(srv, req, raw, key_id):
    started = time.time()
    meta = req.get("_meta") or {}
    try:
        resp, name, err = srv.run_chat(req, raw, key_id)
    except ValueError as e:
        yield _responses_event("response.failed", {
            "type": "response.failed", "sequence_number": 0,
            "response": {"id": "resp_err", "object": "response", "status": "failed",
                         "error": {"code": "bad_request", "message": str(e)}}})
        return
    if err:
        yield _responses_event("response.failed", {
            "type": "response.failed", "sequence_number": 0,
            "response": {"id": "resp_err", "object": "response", "status": "failed",
                         "error": {"code": "upstream_error", "message": err.get("message", "")}}})
        return
    meta = req.get("_meta") or meta
    display_model = meta.get("display_model") or ""
    tools = meta.get("tools") or []
    tool_choice = meta.get("tool_choice") or "auto"
    max_tokens = meta.get("max_tokens") or 0
    prompt_tokens = meta.get("prompt_tokens") or 0

    from ..core.doubao import QueueSink
    sink = QueueSink()
    _pump_into_queue(resp, sink)
    conv_key = srv._conv_key(req, raw, key_id)

    now_sec = int(time.time())
    resp_id = "resp_" + short_hash(conv_key + new_uuid())
    msg_id = "msg_" + short_hash(new_uuid())
    seq = 0

    def next_seq():
        nonlocal seq
        v = seq
        seq += 1
        return v

    in_progress = build_response_object(resp_id, display_model, "in_progress", now_sec,
                                        "", "", "", "", "", prompt_tokens, 0, 0)
    yield _responses_event("response.created", {"type": "response.created", "sequence_number": next_seq(),
                                                "response": in_progress})
    yield _responses_event("response.in_progress", {"type": "response.in_progress",
                                                    "sequence_number": next_seq(),
                                                    "response": in_progress})

    hb = float((srv.cfg.get("upstream") or {}).get("heartbeat_seconds") or 15)
    last_hb = time.monotonic()

    reason_id = "rs_" + short_hash(new_uuid())
    reason_opened = False
    reason_closed = False
    reason_out_idx = -1
    msg_out_idx = -1
    next_out_idx = 0
    emitted_reason = []
    reason_final_status = "completed"
    reason_filter = [None]

    def open_reason():
        nonlocal reason_opened, reason_out_idx, next_out_idx
        if reason_opened or reason_closed:
            return ""
        reason_opened = True
        reason_out_idx = next_out_idx
        next_out_idx += 1
        out = _responses_event("response.output_item.added", {
            "type": "response.output_item.added", "sequence_number": next_seq(),
            "output_index": reason_out_idx,
            "item": {"id": reason_id, "type": "reasoning", "status": "in_progress", "summary": []}})
        out += _responses_event("response.reasoning_summary_part.added", {
            "type": "response.reasoning_summary_part.added", "sequence_number": next_seq(),
            "item_id": reason_id, "output_index": reason_out_idx, "summary_index": 0,
            "part": {"type": "summary_text", "text": ""}})
        return out

    def close_reason(status):
        nonlocal reason_closed, reason_final_status
        if not reason_opened or reason_closed:
            return ""
        reason_closed = True
        status = status or "completed"
        reason_final_status = status
        full_r = "".join(emitted_reason)
        out = _responses_event("response.reasoning_summary_part.done", {
            "type": "response.reasoning_summary_part.done", "sequence_number": next_seq(),
            "item_id": reason_id, "output_index": reason_out_idx, "summary_index": 0,
            "part": {"type": "summary_text", "text": full_r}})
        out += _responses_event("response.output_item.done", {
            "type": "response.output_item.done", "sequence_number": next_seq(),
            "output_index": reason_out_idx,
            "item": {"id": reason_id, "type": "reasoning", "status": status,
                     "summary": [{"type": "summary_text", "text": full_r}]}})
        return out

    msg_opened = False

    def open_msg():
        nonlocal msg_opened, msg_out_idx, next_out_idx
        if msg_opened:
            return ""
        out = close_reason("completed")
        msg_opened = True
        msg_out_idx = next_out_idx
        next_out_idx += 1
        out += _responses_event("response.output_item.added", {
            "type": "response.output_item.added", "sequence_number": next_seq(),
            "output_index": msg_out_idx,
            "item": {"id": msg_id, "type": "message", "status": "in_progress",
                     "role": "assistant", "content": []}})
        out += _responses_event("response.content_part.added", {
            "type": "response.content_part.added", "sequence_number": next_seq(),
            "item_id": msg_id, "output_index": msg_out_idx, "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []}})
        return out

    emitted_text = []
    wrote = False
    saw_raw_text = False
    saw_finish = False
    max_runes = max_runes_for_tokens(max_tokens)
    used_runes = 0
    hit_max = False
    tool_filter = ToolStreamFilter(tools, "call_") if (tools and tool_choice != "none") else None

    def apply_budget(chunk):
        nonlocal used_runes, hit_max
        if max_runes <= 0:
            used_runes += len(chunk)
            return chunk, False
        rem = max_runes - used_runes
        if rem <= 0:
            return "", True
        part, used, cut = take_runes(chunk, rem)
        used_runes += used
        return part, cut

    while not hit_max:
        try:
            ev = sink.q.get(timeout=0.2)
        except Exception:
            ev = None
        if time.monotonic() - last_hb >= hb:
            last_hb = time.monotonic()
            yield ": ping\n\n"
        if ev is None:
            continue
        if ev is sink.CLOSED:
            if not saw_finish:
                yield _responses_event("response.failed", {
                    "type": "response.failed", "sequence_number": next_seq(),
                    "response": {"id": resp_id, "object": "response", "status": "failed",
                                 "error": {"code": "upstream_error",
                                           "message": "上游流未收到结束事件即关闭 (unexpected EOF)"}}})
                return
            break
        kind = ev[0]
        if kind == "conv":
            srv._set_conv(conv_key, ev[1], ev[2])
        elif kind == "reason":
            if ev[1] and not msg_opened:
                part, cut = apply_budget(ev[1])
                if part:
                    out = open_reason()
                    if out:
                        yield out
                    emitted_reason.append(part)
                    yield _responses_event("response.reasoning_summary_text.delta", {
                        "type": "response.reasoning_summary_text.delta", "sequence_number": next_seq(),
                        "item_id": reason_id, "output_index": reason_out_idx,
                        "summary_index": 0, "delta": part})
                if cut:
                    hit_max = True
        elif kind == "text":
            if ev[1]:
                saw_raw_text = True
            chunk = ev[1]
            if tool_filter is not None:
                chunk = tool_filter.feed(chunk)
            part, cut = apply_budget(chunk)
            if part:
                out = open_msg()
                if out:
                    yield out
                wrote = True
                emitted_text.append(part)
                yield _responses_event("response.output_text.delta", {
                    "type": "response.output_text.delta", "sequence_number": next_seq(),
                    "item_id": msg_id, "output_index": msg_out_idx, "content_index": 0,
                    "delta": part})
            if cut:
                hit_max = True
        elif kind == "finish":
            saw_finish = True
            brief = ev[2] if len(ev) > 2 else ""
            if not wrote and not saw_raw_text and brief:
                chunk = brief
                if tool_filter is not None:
                    chunk = tool_filter.feed(chunk)
                part, cut = apply_budget(chunk)
                if part:
                    out = open_msg()
                    if out:
                        yield out
                    wrote = True
                    emitted_text.append(part)
                    yield _responses_event("response.output_text.delta", {
                        "type": "response.output_text.delta", "sequence_number": next_seq(),
                        "item_id": msg_id, "output_index": msg_out_idx, "content_index": 0,
                        "delta": part})
                if cut:
                    hit_max = True

    raw_calls = []
    tool_calls = []
    if tool_filter is not None and not hit_max:
        rem_part, calls = tool_filter.flush()
        if rem_part:
            part, cut = apply_budget(rem_part)
            if part:
                out = open_msg()
                if out:
                    yield out
                wrote = True
                emitted_text.append(part)
                yield _responses_event("response.output_text.delta", {
                    "type": "response.output_text.delta", "sequence_number": next_seq(),
                    "item_id": msg_id, "output_index": msg_out_idx, "content_index": 0,
                    "delta": part})
            if cut:
                hit_max = True
        raw_calls = calls
        if hit_max:
            tool_calls = []
        else:
            tool_calls, used_runes, tc_cut = filter_tool_calls_by_budget(calls, max_runes, used_runes)
            if tc_cut:
                hit_max = True

    if hit_max and not msg_opened:
        out = close_reason("incomplete")
        if out:
            yield out
    else:
        out = close_reason("completed")
        if out:
            yield out
    full_text = "".join(emitted_text)
    reason_str = "".join(emitted_reason)
    final_reason_id = reason_id if (reason_opened and reason_str) else ""
    final_status = "incomplete" if hit_max else "completed"
    final_event = "response.incomplete" if hit_max else "response.completed"
    final_msg_id = ""
    if msg_opened or (not tool_calls and not hit_max):
        out = open_msg()
        if out:
            yield out
        final_msg_id = msg_id
        yield _responses_event("response.output_text.done", {
            "type": "response.output_text.done", "sequence_number": next_seq(),
            "item_id": msg_id, "output_index": msg_out_idx, "content_index": 0, "text": full_text})
        yield _responses_event("response.content_part.done", {
            "type": "response.content_part.done", "sequence_number": next_seq(),
            "item_id": msg_id, "output_index": msg_out_idx, "content_index": 0,
            "part": {"type": "output_text", "text": full_text, "annotations": []}})
        yield _responses_event("response.output_item.done", {
            "type": "response.output_item.done", "sequence_number": next_seq(),
            "item_id": msg_id, "output_index": msg_out_idx,
            "item": {"id": msg_id, "type": "message", "status": final_status, "role": "assistant",
                     "content": [{"type": "output_text", "text": full_text, "annotations": []}]}})

    for tc in tool_calls:
        out_idx = next_out_idx
        next_out_idx += 1
        fc_id = "fc_" + (tc["id"][5:] if tc["id"].startswith("call_") else tc["id"])
        args_str = tc["arguments"]
        yield _responses_event("response.output_item.added", {
            "type": "response.output_item.added", "sequence_number": next_seq(),
            "output_index": out_idx,
            "item": {"id": fc_id, "type": "function_call", "status": "in_progress",
                     "call_id": tc["id"], "name": tc["name"], "arguments": ""}})
        yield _responses_event("response.function_call_arguments.delta", {
            "type": "response.function_call_arguments.delta", "sequence_number": next_seq(),
            "item_id": fc_id, "output_index": out_idx, "delta": args_str})
        yield _responses_event("response.function_call_arguments.done", {
            "type": "response.function_call_arguments.done", "sequence_number": next_seq(),
            "item_id": fc_id, "output_index": out_idx, "arguments": args_str})
        yield _responses_event("response.output_item.done", {
            "type": "response.output_item.done", "sequence_number": next_seq(),
            "output_index": out_idx,
            "item": {"id": fc_id, "type": "function_call", "status": "completed",
                     "call_id": tc["id"], "name": tc["name"], "arguments": args_str}})

    reason_tok = estimate_tokens(reason_str)
    out_tok = estimate_tokens(full_text + reason_str + tool_calls_payload_text(tool_calls))
    if reason_tok > out_tok:
        reason_tok = out_tok
    final_obj = build_response_object(
        resp_id, display_model, final_status, now_sec, final_reason_id, reason_str,
        reason_final_status, final_msg_id, full_text, prompt_tokens, out_tok, reason_tok, tool_calls)
    yield _responses_event(final_event, {"type": final_event, "sequence_number": next_seq(),
                                         "response": final_obj})
    chars = len(full_text)
    lat = int((time.time() - started) * 1000)
    srv._log("ok acct=%s model=%s proto=responses stream=true status=%s latency=%dms chars=%d",
             name, display_model, final_status, lat, chars)
    try:
        srv.record_usage(key_id, display_model, chars, 200, lat, conv_key, name or "", "")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 内置 MCP Server（JSON-RPC 2.0 over HTTP）
# ---------------------------------------------------------------------------
def mcp_tools():
    def obj(props, required=None):
        return {"type": "object", "properties": props, "required": list(required or [])}

    def s(desc):
        return {"type": "string", "description": desc}

    def n(desc):
        return {"type": "integer", "description": desc}

    return [
        {"name": "Bash", "description": "在 workspace 目录下执行 shell 命令，返回 stdout/stderr 与退出码",
         "inputSchema": obj({"command": s("要执行的命令")}, ["command"])},
        {"name": "Read", "description": "读取 workspace 内的本地文件，返回带行号的文本",
         "inputSchema": obj({"path": s("文件路径（相对 workspace 或位于 workspace 内）"),
                             "offset": n("起始行（从 1 开始）"), "limit": n("最多返回行数")}, ["path"])},
        {"name": "Write", "description": "写入 workspace 内的本地文件（覆盖或新建）",
         "inputSchema": obj({"path": s("文件路径（限定在 workspace 内）"), "content": s("文件内容")},
                            ["path", "content"])},
        {"name": "List", "description": "列出 workspace 内的目录内容",
         "inputSchema": obj({"path": s("目录路径，默认 workspace 根目录")})},
    ]


def mcp_root(cfg):
    ws = ((cfg.get("work_mode") or {}).get("workspace") or "").strip()
    if ws:
        return os.path.abspath(os.path.expanduser(ws))
    import tempfile
    return os.path.join(tempfile.gettempdir(), "doubao-mcp-workspace")


def _resolve_within_root(root, p):
    abs_root = os.path.abspath(os.path.normpath(root))
    p = (p or "").strip()
    if p in ("", "."):
        cand = abs_root
    elif os.path.isabs(p) or p.startswith("~") or (len(p) > 1 and p[1] == ":"):
        cand = os.path.abspath(os.path.normpath(os.path.expanduser(p)))
    else:
        cand = os.path.abspath(os.path.join(abs_root, p.replace("\\", "/")))
    try:
        rel = os.path.relpath(cand, abs_root)
    except ValueError:
        raise ValueError("路径越界，拒绝访问工作区之外的路径: %s" % p)
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        raise ValueError("路径越界，拒绝访问工作区之外的路径: %s" % p)
    return cand


def mcp_call(cfg, name, args):
    """执行 MCP 工具，返回 (text, is_error)。"""
    args = args if isinstance(args, dict) else {}

    def get(k):
        v = args.get(k)
        return v if isinstance(v, str) else ""

    root = mcp_root(cfg)
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        pass

    if name == "Bash":
        cmd = get("command")
        if not cmd:
            return "missing argument: command", True
        timeout = int(((cfg.get("mcp") or {}).get("exec_timeout_seconds") or 30) or 30)
        import subprocess
        try:
            p = subprocess.run(cmd, shell=True, cwd=root, capture_output=True, timeout=timeout)
            out = (p.stdout or b"") + (p.stderr or b"")
            code = p.returncode
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"") + (e.stderr or b"")
            text = out.decode("utf-8", "replace")[:4000]
            return "command timed out after %ds\n%s" % (timeout, text), True
        except Exception as e:
            return "exec failed: %s" % e, True
        body = out.decode("utf-8", "replace")
        if len(body) > 20000:
            body = body[:20000] + "\n…(truncated)"
        return "exit=%d\n%s" % (code, body), False

    if name == "Read":
        try:
            p = _resolve_within_root(root, get("path"))
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except ValueError as e:
            return str(e), True
        except OSError as e:
            return "read failed: %s" % e, True
        lines = content.split("\n")
        try:
            start = int(args.get("offset") or 1)
        except Exception:
            start = 1
        if start < 1:
            start = 1
        try:
            limit = int(args.get("limit") or 0)
        except Exception:
            limit = 0
        out = []
        emitted = 0
        for i in range(start - 1, len(lines)):
            if limit > 0 and emitted >= limit:
                break
            out.append("%d\t%s\n" % (i + 1, lines[i]))
            emitted += 1
            if sum(len(x) for x in out) > 60000:
                out.append("…(truncated)")
                break
        return "".join(out), False

    if name == "Write":
        try:
            p = _resolve_within_root(root, get("path"))
        except ValueError as e:
            return str(e), True
        try:
            d = os.path.dirname(p)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(get("content"))
        except OSError as e:
            return "write failed: %s" % e, True
        return "ok: " + p, False

    if name == "List":
        try:
            p = _resolve_within_root(root, get("path"))
        except ValueError as e:
            return str(e), True
        try:
            ents = os.listdir(p)
        except OSError as e:
            return "list failed: %s" % e, True
        lines = []
        try:
            ents.sort()
        except Exception:
            pass
        for n in ents:
            fp = os.path.join(p, n)
            if os.path.isdir(fp):
                lines.append(n + "/\n")
            else:
                try:
                    lines.append("%s\t%d\n" % (n, os.path.getsize(fp)))
                except OSError:
                    lines.append(n + "\n")
        return "".join(lines), False

    return "unknown tool: " + str(name), True


def mcp_authorized(cfg, token, is_loopback):
    tok = ((cfg.get("mcp") or {}).get("token") or os.environ.get("DOUBAO2API_MCP_TOKEN") or "").strip()
    if tok:
        import hmac
        return hmac.compare_digest(token or "", tok)
    if (cfg.get("mcp") or {}).get("allow_public"):
        return True
    return bool(is_loopback)


def mcp_handle(cfg, rpc_req, cfg_allow_public_hook=None):
    """处理单个 JSON-RPC 请求，返回 (http_status, dict_body_or_None)。"""
    if not isinstance(rpc_req, dict):
        return 200, {"jsonrpc": "2.0", "error": {"code": -32700, "message": "parse error"}}
    method = rpc_req.get("method") or ""
    rid = rpc_req.get("id")
    params = rpc_req.get("params") if isinstance(rpc_req.get("params"), dict) else {}
    if method == "initialize":
        return 200, {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "doubao2api", "version": "1.0.0"}}}
    if method in ("notifications/initialized", "initialized"):
        return 202, None
    if method == "ping":
        return 200, {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return 200, {"jsonrpc": "2.0", "id": rid, "result": {"tools": mcp_tools()}}
    if method == "tools/call":
        text, is_err = mcp_call(cfg, params.get("name") or "", params.get("arguments") or {})
        return 200, {"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": text}], "isError": bool(is_err)}}
    return 200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601,
                                                     "message": "method not found: " + str(method)}}
