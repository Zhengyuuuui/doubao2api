# -*- coding: utf-8 -*-
"""HTTP 层：协议转换、调度、密钥、额度、签到、模型、扫码 + 控制台后端（等价 internal/server/*.go）。"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ..config import model_list, resolve_model
from ..gateway.compat import (SYSTEM_FINGERPRINT, ToolStreamFilter, estimate_tokens, extract_tool_calls,
                    filter_tool_calls_by_budget, max_runes_for_tokens, prepare_chat_meta,
                    take_runes, tool_calls_payload_text)
from .doubao import AccumSink, QueueSink, build_body, conversation_key, msg_text, pump
from . import vision
from .pool import Pool
from ..util import (atoi_safe, format_reward, local_midnight_epoch, logf, mask_key,
                  new_uuid, num_of, parse_retry_after, random_hex, run_sign,
                  short_hash, truncate)

MAX_BODY_BYTES = 32 << 20


def _chunk_sse(id_, created, delta, finish, model=""):
    chunk = {"id": id_, "object": "chat.completion.chunk", "created": created,
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if model:
        chunk["model"] = model
        chunk["system_fingerprint"] = SYSTEM_FINGERPRINT
    return "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"


def _error_sse(msg):
    return "data: " + json.dumps({"error": {"message": msg}}, ensure_ascii=False) + "\n\n"


def _collect_quota(v, out):
    if isinstance(v, dict):
        limits = v.get("window_limits")
        if isinstance(limits, list):
            gname = v.get("feature_group_name", "")
            for l in limits:
                if not isinstance(l, dict):
                    continue
                total = num_of(l.get("total_amount"))
                used = num_of(l.get("used_amount"))
                if total <= 0 and used <= 0:
                    continue
                out["total"] += total
                out["used"] += used
                out["groups"].append({
                    "name": gname, "total": total, "used": used,
                    "percent": num_of(l.get("used_percent")),
                    "end_time": int(num_of(l.get("end_time"))),
                })
        for child in v.values():
            _collect_quota(child, out)
    elif isinstance(v, list):
        for child in v:
            _collect_quota(child, out)


def _cookie_value(cookie, key):
    """从 Cookie 字符串里取某个字段的值。"""
    for part in (cookie or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == key:
                return v.strip()
    return ""


def _set_cookie_of(resp):
    """把响应的 Set-Cookie 压成请求头格式（只取 name=value）。"""
    try:
        values = resp.headers.get_all("Set-Cookie") or []
    except Exception:
        values = []
    parts = []
    for v in values:
        nv = v.split(";", 1)[0].strip()
        if nv and "=" in nv:
            parts.append(nv)
    return "; ".join(parts)


def _merge_cookies(old, new):
    """按 name 合并 Cookie 串，new 覆盖 old，保留原有顺序。"""
    items = {}
    for src in (old or "", new or ""):
        for chunk in src.split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            k, v = chunk.split("=", 1)
            k = k.strip()
            if k:
                items[k] = v.strip()
    return "; ".join("%s=%s" % (k, v) for k, v in items.items())


class Server:
    def __init__(self, cfg):
        self.cfg = cfg
        self.pool = Pool(cfg["_pool_dur"])
        self.lock = threading.Lock()
        self.accs = {}
        self.convs = {}
        self.keys = []
        self.keys_lock = threading.Lock()
        self.usage_lock = threading.Lock()
        self.qr_lock = threading.Lock()
        self.qr_sess = {}
        self.last_checkin = {}
        self.checkin_lock = threading.Lock()
        self.last_keepalive = {}
        self.keepalive_lock = threading.Lock()
        self.keepalive_run_lock = threading.Lock()
        self.up_at = time.time()
        self.console_html = self._load_console_html()

        self._resync_accounts()
        self._load_keys()
        self._load_keepalive_state()
        threading.Thread(target=self._backfill_profiles, daemon=True).start()
        if cfg["checkin"].get("enabled"):
            threading.Thread(target=self._checkin_loop, daemon=True).start()
        if cfg.get("keepalive", {}).get("enabled", True):
            threading.Thread(target=self._keepalive_loop, daemon=True).start()

    # ---------- 路径 ----------
    def _base_dir(self):
        from ..paths import ROOT
        return ROOT

    def accounts_path(self):
        return os.environ.get("DOUBAO2API_ACCOUNTS", os.path.join(self._base_dir(), "accounts.json"))

    def keys_path(self):
        return os.environ.get("DOUBAO2API_KEYS", os.path.join(self._base_dir(), "keys.json"))

    def usage_path(self):
        return os.environ.get("DOUBAO2API_USAGE", os.path.join(self._base_dir(), "usage.jsonl"))

    def _load_console_html(self):
        from ..paths import WEB_DIR
        path = os.environ.get("DOUBAO2API_CONSOLE", os.path.join(WEB_DIR, "console.html"))
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return "<!doctype html><meta charset=utf-8><h1>console.html 未找到</h1>"

    # ---------- 日志 ----------
    def _log(self, fmt, *args):
        logf(fmt, *args)

    # ---------- 账号持久化（accounts.json 单一数据源） ----------
    def _load_accounts_file(self):
        try:
            with open(self.accounts_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("accounts") or []
        except OSError:
            return []
        except ValueError:
            return []

    def _save_accounts_file(self, accounts):
        path = self.accounts_path()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"accounts": accounts}, f, ensure_ascii=False, indent=2)

    def _resync_accounts(self):
        """从 accounts.json 重建内存账号与号池（enabled 才入池）。"""
        accounts = self._load_accounts_file()
        if not accounts and self.cfg.get("accounts"):
            accounts = [dict(a) for a in self.cfg["accounts"]]
            for a in accounts:
                a.setdefault("enabled", True)
            self._save_accounts_file(accounts)

        enabled = {}
        for a in accounts:
            a = dict(a)
            name = (a.get("name") or "").strip()
            if not name or not a.get("cookie"):
                continue
            a.setdefault("local_app_id", "582478")
            a.setdefault("enabled", True)
            if a["enabled"]:
                enabled[name] = a

        with self.lock:
            for name in list(self.accs.keys()):
                if name not in enabled:
                    self.pool.remove(name)
            self.accs = enabled
            for name in enabled:
                self.pool.add(name)
        return {"total": self.pool.length(), "healthy": self.pool.healthy()}

    # ---------- 密钥 ----------
    def _load_keys(self):
        try:
            with open(self.keys_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list) and data:
                self.keys = data
                logf("keys loaded=%d", len(data))
                return
        except OSError:
            pass
        except ValueError:
            pass
        self.keys = []
        for i, k in enumerate(self.cfg.get("api_keys") or []):
            self.keys.append({"id": "k%d" % (i + 1), "name": "default-%d" % (i + 1),
                              "key": k, "created": int(time.time()), "enabled": True})
        if self.keys:
            self._save_keys()
            logf("keys seeded from config=%d", len(self.keys))

    def _save_keys(self):
        with self.keys_lock:
            out = json.dumps(self.keys, indent=2)
        with open(self.keys_path(), "w", encoding="utf-8") as f:
            f.write(out)

    def _lookup_key(self, token):
        if not token:
            return None
        th = hashlib.sha256(token.encode("utf-8")).digest()
        with self.keys_lock:
            for k in self.keys:
                if not k.get("enabled") or not k.get("key"):
                    continue
                kh = hashlib.sha256(k["key"].encode("utf-8")).digest()
                if hmac.compare_digest(th, kh):
                    return k
        return None

    # ---------- 用量 ----------
    def record_usage(self, key_id, model, chars, status, latency_ms, conv="", account="", error=""):
        rec = {"ts": int(time.time()), "key": key_id, "model": model, "chars": chars,
               "tokens": int(chars / 1.7), "status": status, "latency_ms": latency_ms,
               "conv": conv, "account": account, "error": error}
        with self.usage_lock:
            try:
                with open(self.usage_path(), "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def _scan_usage(self):
        recs = []
        try:
            with open(self.usage_path(), "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        recs.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        return recs

    def _aggregate_usage(self, days=7):
        since = time.time() - days * 86400
        today_start = local_midnight_epoch()
        by_key = {}
        for rec in self._scan_usage():
            ts = rec.get("ts", 0)
            if ts < since:
                continue
            k = rec.get("key", "")
            a = by_key.get(k)
            if a is None:
                a = {"key_id": k, "name": k, "requests": 0, "chars": 0, "tokens": 0,
                     "today_requests": 0, "today_tokens": 0, "last_ts": 0}
                by_key[k] = a
            a["requests"] += 1
            a["chars"] += rec.get("chars", 0)
            a["tokens"] += rec.get("tokens", 0)
            if ts >= today_start:
                a["today_requests"] += 1
                a["today_tokens"] += rec.get("tokens", 0)
            if ts > a["last_ts"]:
                a["last_ts"] = ts
        with self.keys_lock:
            for k in self.keys:
                if k["id"] in by_key:
                    by_key[k["id"]]["name"] = k.get("name") or k["id"]
        return sorted(by_key.values(), key=lambda x: x["tokens"], reverse=True)

    def _today_stats(self):
        today_start = local_midnight_epoch()
        reqs = 0
        chars = 0
        lat_sum = 0
        lat_n = 0
        for rec in self._scan_usage():
            if rec.get("ts", 0) < today_start:
                continue
            reqs += 1
            chars += rec.get("chars", 0)
            lat_sum += rec.get("latency_ms", 0)
            lat_n += 1
        return {"requests": reqs, "chars": chars,
                "avg_latency_ms": int(lat_sum / lat_n) if lat_n else 0}

    def _read_logs(self, limit=50):
        recs = self._scan_usage()
        out = []
        for rec in recs[-limit:]:
            out.append({
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rec.get("ts", 0))),
                "model": rec.get("model", ""),
                "status": rec.get("status", 0),
                "latency_ms": rec.get("latency_ms", 0),
                "chars": rec.get("chars", 0),
                "conv": rec.get("conv", ""),
                "account": rec.get("account", ""),
                "error": rec.get("error", ""),
            })
        return out

    # ---------- 会话状态 ----------
    def _get_conv(self, k):
        with self.lock:
            return dict(self.convs.get(k, {}))

    def _set_conv(self, k, conv, section):
        if not k or not conv:
            return
        with self.lock:
            self.convs[k] = {"conversation_id": conv, "section_id": section, "at": time.time()}
            if len(self.convs) > 5000:
                now = time.time()
                for key in [x for x, v in self.convs.items() if now - v["at"] > 3600]:
                    self.convs.pop(key, None)

    # ---------- 模型参数 ----------
    def _model_param_for(self, model_name, model_key):
        mp = self.cfg.get("model_params") or {}
        if model_name in mp:
            return mp[model_name]
        if model_key in mp:
            return mp[model_key]
        return None

    def _status_payload(self):
        out = []
        for s in self.pool.stats():
            item = dict(s)
            a = self.accs.get(s.get("name", ""))
            if a:
                item["mobile"] = a.get("mobile", "")
                item["nickname"] = a.get("nickname", "")
            out.append(item)
        return {"accounts": out, "healthy": self.pool.healthy(),
                "total": self.pool.length()}

    # ---------- 账号资料（脱敏手机号 / 昵称） ----------
    PROFILE_URL = "https://accounts.doubao.com/passport/account/list/"

    def _fetch_profile(self, cookie):
        """从 passport 取当前登录账号的脱敏手机号与昵称；失败返回 {}。

        这个接口不需要 a_bogus 签名，只要有 Cookie 就能读。
        """
        if not cookie:
            return {}
        q = {"aid": "497858", "language": "zh", "scene": "1", "multi_login": "1",
             "account_sdk_source": "web", "device_platform": "web",
             "os_type": "3", "terminal_type": "2"}
        url = self.PROFILE_URL + "?" + urllib.parse.urlencode(q)
        headers = {
            "Accept": "application/json",
            "Referer": "https://www.doubao.com/",
            "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"),
            "Cookie": cookie,
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            raw = urllib.request.urlopen(req, timeout=10).read(1 << 20)
            d = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            self._log("profile_fetch_fail %s", str(e)[:100])
            return {}
        infos = ((d.get("data") or {}).get("user_infos") or [])
        cur = next((x for x in infos if isinstance(x, dict) and x.get("current_user")),
                   infos[0] if infos and isinstance(infos[0], dict) else None)
        if not cur:
            return {}
        out = {}
        if cur.get("mobile"):
            out["mobile"] = str(cur["mobile"])
        if cur.get("name"):
            out["nickname"] = str(cur["name"])
        return out

    def _backfill_profiles(self):
        """启动时给缺手机号的账号补一次资料。"""
        try:
            accounts = self._load_accounts_file()
            dirty = False
            for a in accounts:
                if a.get("mobile") or not a.get("cookie"):
                    continue
                prof = self._fetch_profile(a["cookie"])
                if prof:
                    a.update(prof)
                    dirty = True
            if dirty:
                self._save_accounts_file(accounts)
                self._resync_accounts()
                self._log("profile_backfill done")
        except Exception as e:
            self._log("profile_backfill_error %s", e)

    # ---------- 上游转发 ----------
    def _build_url(self, acct):
        u = urllib.parse.urlsplit(self.cfg["upstream"]["chat_url"])
        q = dict(urllib.parse.parse_qsl(u.query))
        for k, v in self.cfg["upstream"]["query"].items():
            if k not in q:
                q[k] = v
        dev = acct.get("device_id") or short_hash(acct["cookie"])
        q["device_id"] = dev
        q["fp"] = "verify_" + dev
        q["tea_uuid"] = dev
        if acct.get("web_id"):
            q["web_id"] = acct["web_id"]
        q["web_tab_id"] = new_uuid()

        def enc(qq):
            return urllib.parse.urlunsplit(
                (u.scheme, u.netloc, u.path, urllib.parse.urlencode(qq), u.fragment))

        url = enc(q)
        if self.cfg["upstream"].get("sign_command"):
            sig = run_sign(self.cfg["upstream"]["sign_command"], url)
            if sig:
                q["a_bogus"] = sig
                url = enc(q)
        elif self.cfg["upstream"].get("a_bogus"):
            q["a_bogus"] = self.cfg["upstream"]["a_bogus"]
            url = enc(q)
        return url

    def _forward(self, req, body, acct):
        try:
            target = self._build_url(acct)
        except Exception as e:
            self._log("build_url_error acct=%s err=%s", acct.get("name"), e)
            return 0, True, None, str(e)
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "agw-js-conv": "str, str",
            "last-event-id": "undefined",
            "x-flow-trace": "04-0000000000000000000000000000000-0000000000000000-01",
            "User-Agent": self.cfg["upstream"]["user_agent"],
            "Referer": "https://www.doubao.com/",
            "Cookie": acct["cookie"],
        }
        r = urllib.request.Request(target, data=body, headers=headers, method="POST")
        try:
            resp = urllib.request.urlopen(r, timeout=self.cfg["upstream"]["timeout_seconds"])
        except urllib.error.HTTPError as e:
            raw = e.read(4096).decode("utf-8", "ignore")
            msg = raw.strip()
            self._log("upstream_error acct=%s status=%d body=%s", acct.get("name"), e.code,
                      truncate(msg, 200))
            if e.code in (401, 403):
                self.pool.note_auth_failure(acct["name"], msg)
                return 0, True, None, msg
            if e.code == 429:
                self.pool.note_rate_limit(acct["name"], parse_retry_after(e.headers.get("Retry-After", "")))
                return 0, True, None, msg
            if e.code >= 500:
                self.pool.note_overload(acct["name"])
                return 0, True, None, msg
            return e.code, False, None, msg or ("upstream %d" % e.code)
        except Exception as e:
            self._log("net_error acct=%s err=%s", acct.get("name"), e)
            self.pool.note_overload(acct["name"])
            return 0, True, None, str(e)
        return 200, False, resp, ""

    def _pick_key(self, conv, large, tried):
        sticky_name = self.pool.resolve_sticky(conv)
        if sticky_name and sticky_name not in tried:
            h = self.pool.pick_by_sticky(sticky_name, large)
            if h is not None:
                return h
            self.pool.unbind_sticky(conv)
        return self.pool.pick(tried, large)

    def _pick_and_forward(self, req, body, conv_key, large, make_body=None):
        max_attempts = min(self.pool.length(), 3)
        tried = set()
        for _ in range(max_attempts):
            h = self._pick_key(conv_key, large, tried)
            if h is None:
                break
            name = h.name_str()
            tried.add(name)
            acct = self.accs.get(name)
            if not acct:
                self.pool.note_auth_failure(name, "account missing")
                continue
            body_bytes = body
            if make_body is not None:
                try:
                    body_bytes = make_body(acct)
                except Exception as e:
                    self._log("build_body_error acct=%s err=%s", name, str(e)[:160])
                    return None, None, {"status": 400, "message": str(e)[:300]}
                if (self.cfg["pool"]["large_request_bytes"] > 0
                        and len(body_bytes) >= self.cfg["pool"]["large_request_bytes"]):
                    large = True
            if large:
                self.pool.note_large(name)
            status, retry, resp, msg = self._forward(req, body_bytes, acct)
            if retry:
                continue
            if status == 200 and resp is not None:
                self.pool.note_success(name)
                self.pool.bind_sticky(conv_key, name)
                return resp, name, None
            return None, None, {"status": status, "message": msg}
        return None, None, {"status": 503, "message": "所有豆包账号均不可用"}

    # ---------- 输出 ----------
    def chat_stream_gen(self, req, raw, key_id):
        """同步 generator：号池流式 chat，yield SSE 字符串（供 FastAPI StreamingResponse）。"""
        started = time.time()
        try:
            resp, name, err = self.run_chat(req, raw, key_id)
        except ValueError as e:
            yield _error_sse(str(e))
            yield "data: [DONE]\n\n"
            return
        if err:
            yield _error_sse(err.get("message", ""))
            yield "data: [DONE]\n\n"
            return

        meta = req.get("_meta") or {}
        display_model = meta.get("display_model") or req.get("model", "")
        think_tag = bool(meta.get("think_tag"))
        max_tokens = meta.get("max_tokens") or 0
        tools = meta.get("tools") or []
        tool_choice = meta.get("tool_choice") or "auto"
        include_usage = bool(meta.get("include_usage"))
        prompt_tokens = meta.get("prompt_tokens") or 0
        tool_filter = ToolStreamFilter(tools, "call_") if (tools and tool_choice != "none") else None

        sink = QueueSink()

        def worker():
            try:
                pump(resp, sink)
            except Exception as e:
                self._log("pump_error acct=%s err=%s", name, e)
            finally:
                sink.close()

        threading.Thread(target=worker, daemon=True).start()

        conv_key = self._conv_key(req, raw, key_id)
        id_ = "chatcmpl-" + short_hash(conv_key + new_uuid())
        created = int(time.time())

        def chunk(delta, finish=None):
            return _chunk_sse(id_, created, delta, finish, display_model)

        hb = self.cfg["upstream"]["heartbeat_seconds"]
        wrote = False
        saw_raw_text = False
        saw_finish = False
        hit_max = False
        think_opened = False
        finish_reason = "stop"
        last_hb = time.monotonic()
        max_runes = max_runes_for_tokens(max_tokens)
        used_runes = 0
        emitted_text = []
        emitted_reason = []

        def close_think():
            nonlocal think_opened
            if think_opened:
                think_opened = False
                return chunk({"content": "\n</think>\n\n"})
            return ""

        def apply_budget(text_part):
            nonlocal used_runes, hit_max
            if max_runes <= 0:
                used_runes += len(text_part)
                return text_part, False
            rem = max_runes - used_runes
            if rem <= 0:
                return "", True
            part, used, cut = take_runes(text_part, rem)
            used_runes += used
            return part, cut

        yield chunk({"role": "assistant", "content": ""})

        while not hit_max:
            try:
                ev = sink.q.get(timeout=0.2)
            except queue.Empty:
                ev = None

            if time.monotonic() - last_hb >= hb:
                last_hb = time.monotonic()
                yield ": ping\n\n"

            if ev is None:
                continue
            if ev is sink.CLOSED:
                break

            kind = ev[0]
            if kind == "text":
                if ev[1]:
                    saw_raw_text = True
                chunk_text = ev[1]
                if tool_filter is not None:
                    chunk_text = tool_filter.feed(chunk_text)
                part, cut = apply_budget(chunk_text)
                if part:
                    ct = close_think()
                    if ct:
                        yield ct
                    wrote = True
                    emitted_text.append(part)
                    yield chunk({"content": part})
                if cut:
                    hit_max = True
            elif kind == "reason":
                part, cut = apply_budget(ev[1])
                if part:
                    emitted_reason.append(part)
                    if think_tag:
                        if not think_opened:
                            think_opened = True
                            yield chunk({"content": "<think>\n"})
                        yield chunk({"content": part})
                    else:
                        yield chunk({"reasoning_content": part})
                if cut:
                    hit_max = True
            elif kind == "conv":
                self._set_conv(conv_key, ev[1], ev[2])
            elif kind == "finish":
                saw_finish = True
                brief = ev[2] if len(ev) > 2 else ""
                if brief and not wrote and not saw_raw_text:
                    chunk_text = brief
                    if tool_filter is not None:
                        chunk_text = tool_filter.feed(chunk_text)
                    part, cut = apply_budget(chunk_text)
                    if part:
                        ct = close_think()
                        if ct:
                            yield ct
                        wrote = True
                        emitted_text.append(part)
                        yield chunk({"content": part})
                    if cut:
                        hit_max = True

        ct = close_think()
        if ct:
            yield ct

        raw_calls = []
        tool_calls = []
        if tool_filter is not None and not hit_max:
            rem_part, calls = tool_filter.flush()
            if rem_part:
                part, cut = apply_budget(rem_part)
                if part:
                    wrote = True
                    emitted_text.append(part)
                    yield chunk({"content": part})
                if cut:
                    hit_max = True
            raw_calls = calls
            if hit_max:
                tool_calls = []
            else:
                tool_calls, used_runes, tc_cut = filter_tool_calls_by_budget(calls, max_runes, used_runes)
                if tc_cut:
                    hit_max = True

        full_text = "".join(emitted_text)
        reason_str = "".join(emitted_reason)
        if not saw_finish:
            err_chunk = json.dumps({"error": {"message": "上游流未收到结束事件即关闭 (unexpected EOF)",
                                              "type": "api_error", "code": "upstream_stream_error"}},
                                   ensure_ascii=False)
            yield "data: " + err_chunk + "\n\n"
            yield "data: [DONE]\n\n"
            return

        for idx, tc in enumerate(tool_calls):
            yield chunk({"tool_calls": [{
                "index": idx, "id": tc["id"], "type": "function",
                "function": {"name": tc["name"], "arguments": tc["arguments"]}}]})
        if tool_calls:
            finish_reason = "tool_calls"
        elif hit_max:
            finish_reason = "length"
        elif not wrote and not full_text and not reason_str and not hit_max:
            yield chunk({"content": "(空响应)"})
        yield chunk({}, finish_reason)
        if include_usage:
            comp_tok = estimate_tokens(full_text + reason_str + tool_calls_payload_text(tool_calls))
            usage_chunk = {"id": id_, "object": "chat.completion.chunk", "created": created,
                           "model": display_model, "choices": [],
                           "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tok,
                                     "total_tokens": prompt_tokens + comp_tok}}
            yield "data: " + json.dumps(usage_chunk, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"
        latency = int((time.time() - started) * 1000)
        self._log("ok acct=%s model=%s stream=true finish=%s latency=%dms chars=%d",
                  name, display_model, finish_reason, latency, len(full_text))
        self.record_usage(key_id, display_model, len(full_text), 200, latency, conv_key, name or "", "")

    def chat_whole(self, req, raw, key_id):
        """非流式号池 chat，返回 (payload_dict, err)。"""
        started = time.time()
        try:
            resp, name, err = self.run_chat(req, raw, key_id)
        except ValueError as e:
            return None, str(e)
        if err:
            return None, err.get("message", "")
        conv_key = self._conv_key(req, raw, key_id)
        return self._whole_body(resp, conv_key, name, req, started, key_id)

    def _whole_body(self, resp, conv_key, name, req, started, key_id):
        meta = req.get("_meta") or {}
        display_model = meta.get("display_model") or req.get("model", "")
        sink = AccumSink()
        try:
            pump(resp, sink)
        except Exception as e:
            return None, "上游流读取失败: %s" % e
        if sink.conv[0]:
            self._set_conv(conv_key, sink.conv[0], sink.conv[1])
        if not sink.saw_finish:
            return None, "上游流未收到结束事件即关闭 (unexpected EOF)"
        raw_text = sink.final_text
        brief = sink.finish[1] if sink.finish else ""
        if not raw_text:
            raw_text = brief
        raw_reason = "".join(sink.reason)
        if not raw_text and not raw_reason:
            return None, "上游没有返回内容"

        tools = meta.get("tools") or []
        tool_choice = meta.get("tool_choice") or "auto"
        text = raw_text
        raw_calls = []
        if tools and tool_choice != "none":
            text, raw_calls = extract_tool_calls(text, tools, "call_")
        extracted_text = text
        reasoning = raw_reason
        tool_calls = list(raw_calls)
        finish_reason = "stop"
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
                finish_reason = "length"
            else:
                t_part, t_used, t_cut = take_runes(text, rem)
                text = t_part
                rem -= t_used
                if t_cut:
                    tool_calls = []
                    finish_reason = "length"
                elif raw_calls:
                    tool_calls, _, tc_cut = filter_tool_calls_by_budget(raw_calls, budget, budget - rem)
                    if tc_cut:
                        finish_reason = "length"

        message = {"role": "assistant", "content": text}
        if tool_calls:
            if finish_reason != "length":
                finish_reason = "tool_calls"
            if text == "":
                message["content"] = None
            message["tool_calls"] = [{
                "id": tc["id"], "type": "function",
                "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                for tc in tool_calls]
        if reasoning:
            if meta.get("think_tag"):
                message["content"] = "<think>\n" + reasoning + "\n</think>\n\n" + text
            else:
                message["reasoning_content"] = reasoning

        comp_tok = estimate_tokens(text + reasoning + tool_calls_payload_text(tool_calls))
        if finish_reason == "length" and max_tokens > 0:
            att = estimate_tokens(extracted_text + raw_reason + tool_calls_payload_text(raw_calls))
            if att > comp_tok:
                comp_tok = att
            comp_tok = min(comp_tok, max_tokens)
        prompt_tokens = meta.get("prompt_tokens") or 0
        payload = {
            "id": "chatcmpl-" + short_hash(conv_key + new_uuid()),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": display_model,
            "system_fingerprint": SYSTEM_FINGERPRINT,
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": comp_tok,
                      "total_tokens": prompt_tokens + comp_tok},
        }
        latency = int((time.time() - started) * 1000)
        self._log("ok acct=%s model=%s stream=false finish=%s latency=%dms chars=%d",
                  name, display_model, finish_reason, latency, len(text))
        self.record_usage(key_id, display_model, len(text), 200, latency, conv_key, name or "", "")
        return payload, None

    def _work_mode_of(self, req):
        """单次请求用哪种模式：请求里的 work_mode 优先，否则用配置默认值。

        同一账号同一 Cookie 两种模式通用，差别只在请求体（bot_id / mode_id /
        conversation_mode / agent_mode / 沙箱参数），不需要另登一次。
        """
        flag = req.get("work_mode") if isinstance(req, dict) else None
        if flag is None and isinstance(req, dict):
            meta = req.get("metadata")
            if isinstance(meta, dict):
                flag = meta.get("work_mode")
        if flag is None:
            return bool(self.cfg["work_mode"]["enabled"])
        if isinstance(flag, str):
            return flag.strip().lower() in ("1", "true", "yes", "on", "work")
        return bool(flag)

    def _conv_key(self, req, raw, key_id=""):
        """会话键：按模式隔离（网页对话 / 工作模式不共用上游会话），并按 API 密钥隔离租户。"""
        base = ("work:" if self._work_mode_of(req) else "chat:") + conversation_key(req, raw)
        kid = str(key_id or "").strip()
        return ("k:%s|%s" % (kid, base)) if kid else base

    def run_chat(self, req, raw, key_id):
        """解析模型后缀/思考强度/工具/图片并选号转发。返回 (resp, acct_name, err)。

        元信息写入 req["_meta"]，供各协议输出层（OpenAI / Anthropic / Responses）使用。
        """
        meta = prepare_chat_meta(self, req)
        model_key = meta["model_key"]
        wm = self.cfg["work_mode"]
        work = self._work_mode_of(req)
        mem_profile, win_size = wm["memory_profile"], wm["total_window_size"]
        mp = self._model_param_for(meta["base_model"], model_key)
        if not mp:
            mp = self._model_param_for(req.get("model", ""), model_key)
        if mp:
            if mp.get("memory_profile"):
                mem_profile = mp["memory_profile"]
            if mp.get("total_window_size"):
                win_size = mp["total_window_size"]
        conv_key = self._conv_key(req, raw, key_id)
        st = self._get_conv(conv_key)

        base_opts = {
            "bot_id": wm["bot_id"], "mode_id": wm["mode_id"],
            "reasoning_effort": meta["effort"],
            "memory_profile": mem_profile, "total_window": win_size,
            "enable_sandbox": wm["enable_sandbox"], "workspace": wm["workspace"],
            "device_name": "USER", "local_app_id": "582478",
            "local_device_id": "", "work_mode": work,
            "conversation_id": st.get("conversation_id", ""),
            "flatten": self.cfg["upstream"]["flatten_history"],
            "tools": meta["tools"], "tool_choice": meta["tool_choice"],
            "images": [], "agent_tools": False,
        }

        msgs = req.get("messages") or []
        all_refs = vision.extract_image_refs(msgs, False)
        if all_refs:
            last_refs = vision.extract_image_refs(msgs, True)
            refs = last_refs if st.get("conversation_id") else all_refs[-vision.MAX_IMAGES_PER_REQUEST:]
            if refs:
                inputs = vision.prepare_image_inputs(refs)
            else:
                inputs = []

            def make_body(acct):
                uploaded = []
                if inputs:
                    chat_url = self._build_url(acct)
                    uploaded = vision.upload_images(self.cfg, acct, chat_url, inputs)
                opts = dict(base_opts, images=uploaded)
                return build_body(req, model_key, opts).encode("utf-8")

            resp, name, err = self._pick_and_forward(req, None, conv_key, False, make_body=make_body)
        else:
            body = build_body(req, model_key, base_opts)
            body_bytes = body.encode("utf-8")
            large = (self.cfg["pool"]["large_request_bytes"] > 0
                     and len(body_bytes) >= self.cfg["pool"]["large_request_bytes"])
            resp, name, err = self._pick_and_forward(req, body_bytes, conv_key, large)
        if err:
            return None, name, err
        return resp, name, None

    # ---------- 管理数据 ----------
    def admin_models(self):
        out = []
        for name in model_list(self.cfg):
            p = self.cfg.get("model_params", {}).get(name) or {}
            win = p.get("total_window_size") or self.cfg["work_mode"]["total_window_size"]
            item = {
                "id": name,
                "model_item_key": resolve_model(self.cfg, name),
                "item_id": p.get("item_id", ""),
                "memory_profile": p.get("memory_profile", ""),
                "context_length": atoi_safe(win),
                "ratio": p.get("ratio", ""),
                "display": p.get("display") or name,
                "enabled": True,
                "is_default": name == self.cfg["default_model"],
            }
            out.append(item)
        return {"models": out, "total": len(out), "default_model": self.cfg["default_model"]}

    def admin_accounts(self):
        stats = {s["name"]: s for s in self.pool.stats()}
        out = []
        for name, s in stats.items():
            item = {"name": s["name"], "cooling": s["cooling"], "disabled": s["disabled"],
                    "fails": s["fails"], "reason": s["reason"]}
            a = self.accs.get(name)
            if a:
                item["device_id"] = a.get("device_id", "")
                item["note"] = a.get("note", "")
                item["mobile"] = a.get("mobile", "")
                item["nickname"] = a.get("nickname", "")
            out.append(item)
        return {"accounts": out, "healthy": self.pool.healthy(), "total": self.pool.length()}

    def quota(self, want_name=""):
        name, acct = "", None
        with self.lock:
            if want_name:
                acct = self.accs.get(want_name)
                if acct:
                    name = want_name
            else:
                for n, a in self.accs.items():
                    name, acct = n, a
                    break
        if not acct:
            return {"account": "", "error": "没有可用账号"}
        dev = acct.get("device_id") or short_hash(acct["cookie"])
        u = urllib.parse.urlsplit("https://www.doubao.com/alice/commerce/sale/subscription/quota/summary/")
        q = dict(urllib.parse.parse_qsl(u.query))
        for k, v in self.cfg["upstream"]["query"].items():
            q[k] = v
        q["device_id"] = dev
        url = urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(q), u.fragment))
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Referer": "https://www.doubao.com/",
                   "User-Agent": self.cfg["upstream"]["user_agent"], "Cookie": acct["cookie"]}
        req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            raw = resp.read(1 << 20).decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            raw = e.read(1 << 20).decode("utf-8", "ignore")
            return {"account": name, "error": "上游 %d: %s" % (e.code, truncate(raw, 120))}
        except Exception as e:
            return {"account": name, "error": str(e)}

        out = {"account": name, "total": 0.0, "used": 0.0, "remaining": 0.0,
               "percent": 0.0, "groups": []}
        try:
            payload = json.loads(raw)
            data = payload.get("data")
            if isinstance(data, dict):
                _collect_quota(data, out)
        except ValueError:
            out["error"] = "解析失败"
            return out
        out["remaining"] = out["total"] - out["used"]
        if out["remaining"] < 0:
            out["remaining"] = 0.0
        if out["total"] > 0:
            out["percent"] = round(out["used"] / out["total"] * 100, 1)
        return out

    # ---------- 签到 ----------
    def _do_checkin(self, name, cookie, dev, local_app_id=""):
        res = {"name": name, "status": "error", "message": "", "ts": int(time.time())}
        # 网页版 Cookie（aid=497858）不支持接口自动签到，上游返回 710010702 且可能影响额度；
        # 与上游保持一致：直接跳过并提示去豆包电脑版手动签到
        if str(local_app_id or "").strip() == "497858":
            res["status"] = "no_campaign"
            res["message"] = ("网页版 Cookie（aid=497858）不支持接口自动签到（防触发 710010702 吞额度），"
                              "请在豆包电脑版手动签到；对话与看图完全正常")
            return res
        if not cookie:
            res["message"] = "无 Cookie"
            return res
        if not dev:
            dev = short_hash(cookie)
        u = urllib.parse.urlsplit("https://www.doubao.com/alice/ug/campaign/landing/checkin")
        q = dict(urllib.parse.parse_qsl(u.query))
        for k, v in self.cfg["upstream"]["query"].items():
            q[k] = v
        q["device_id"] = dev
        url = urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(q), u.fragment))
        scene = self.cfg["checkin"].get("scene") or "pc_incentive_task_mvp_v3"
        body = json.dumps({"scene": scene}).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Referer": "https://www.doubao.com/",
                   "User-Agent": self.cfg["upstream"]["user_agent"], "Cookie": cookie}
        csrf = _cookie_value(cookie, "passport_csrf_token")
        if csrf:
            headers["X-Tt-Passport-Csrf-Token"] = csrf
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            raw = resp.read(1 << 20).decode("utf-8", "ignore")
            status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read(1 << 20).decode("utf-8", "ignore")
            status = e.code
        except Exception as e:
            res["message"] = str(e)
            return res

        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        code = payload.get("code", 0)
        msg = payload.get("msg", "")
        message = payload.get("message", "")
        data = payload.get("data") or {}
        if code != 0:
            self._log("checkin_raw acct=%s http=%d body=%s", name, status, truncate(raw, 300))

        if status == 200 and code == 0 and data.get("idempotent"):
            res["status"] = "already"
            res["message"] = "今日已签到（幂等命中）"
            res["reward"] = format_reward(data.get("reward_amount"))
            res["days"] = data.get("continuous_days", 0)
        elif status == 200 and code == 0 and data.get("checked_in"):
            res["status"] = "ok"
            res["message"] = "签到成功"
            res["reward"] = format_reward(data.get("reward_amount"))
            res["days"] = data.get("continuous_days", 0)
        elif "already" in message or "已签到" in msg:
            res["status"] = "already"
            res["message"] = "今日已签到"
        elif code == 710010702:
            res["status"] = "no_campaign"
            res["message"] = "签到活动不可用：上游 710010702 系统错误（活动下线或账号不在名单）"
        else:
            res["status"] = "error"
            res["message"] = truncate((message + msg).strip(), 120) or truncate(raw, 120)
        return res

    def _run_checkin_all(self, only=""):
        with self.lock:
            targets = [(n, a) for n, a in self.accs.items() if not only or n == only]
        out = []
        for n, a in targets:
            r = self._do_checkin(n, a.get("cookie"), a.get("device_id"), a.get("local_app_id", ""))
            with self.checkin_lock:
                self.last_checkin[n] = r
            self._log("checkin acct=%s status=%s msg=%s", r["name"], r["status"], r["message"])
            out.append(r)
        return out

    # ---------- Cookie 保活 ----------
    KEEPALIVE_URL = "https://www.doubao.com/alice/commerce/sale/subscription/quota/summary/"
    KEEPALIVE_AUTH_CODES = (710012001, 710012002, 710012003)

    def keepalive_state_path(self):
        return os.environ.get("DOUBAO2API_KEEPALIVE_STATE",
                              os.path.join(self._base_dir(), "keepalive_state.json"))

    def _load_keepalive_state(self):
        try:
            with open(self.keepalive_state_path(), "r", encoding="utf-8") as f:
                state = json.load(f)
            if isinstance(state, dict) and state.get("at"):
                with self.keepalive_lock:
                    self.last_keepalive = state
        except (OSError, ValueError):
            pass

    def _save_keepalive_state(self, state):
        path = self.keepalive_state_path()
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            self._log("keepalive_state_save_error %s", e)

    def _keepalive_one(self, name, acct):
        """用账号 Cookie 打一个只读接口：续期会话，并把上游轮换的 Cookie 写回。"""
        cookie = acct.get("cookie") or ""
        if not cookie:
            return {"name": name, "ok": False, "error": "无 Cookie"}
        dev = acct.get("device_id") or short_hash(cookie)
        u = urllib.parse.urlsplit(self.KEEPALIVE_URL)
        q = dict(urllib.parse.parse_qsl(u.query))
        for k, v in self.cfg["upstream"]["query"].items():
            q[k] = v
        q["device_id"] = dev
        url = urllib.parse.urlunsplit((u.scheme, u.netloc, u.path,
                                       urllib.parse.urlencode(q), u.fragment))
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Referer": "https://www.doubao.com/",
                   "User-Agent": self.cfg["upstream"]["user_agent"], "Cookie": cookie}
        req = urllib.request.Request(url, data=b"{}", headers=headers, method="POST")
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            raw = resp.read(1 << 20)
            status = resp.status
            new_ck = _set_cookie_of(resp)
        except urllib.error.HTTPError as e:
            status = e.code
            raw = e.read(1 << 20) if e.fp else b""
            new_ck = _set_cookie_of(e)
            if status in (401, 403):
                self.pool.note_auth_failure(name, "登录态失效 HTTP %d" % status)
                return {"name": name, "ok": False, "expired": True, "status": status,
                        "error": "登录态失效 HTTP %d" % status}
        except Exception as e:
            return {"name": name, "ok": False, "error": str(e)[:120]}

        # 上游对失效会话仍返回 HTTP 200，只在 body 里给业务错误码
        body = {}
        try:
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            body = {}
        if isinstance(body, dict):
            code = body.get("code")
            if code not in (None, 0, "0"):
                msg = (body.get("msg") or body.get("message")
                       or (body.get("error") or {}).get("message") or ("上游 code=%s" % code))
                expired = code in self.KEEPALIVE_AUTH_CODES
                if expired:
                    self.pool.note_auth_failure(name, str(msg)[:80])
                return {"name": name, "ok": False, "expired": expired, "status": status,
                        "code": code, "error": str(msg)[:120]}

        if new_ck:
            merged = _merge_cookies(cookie, new_ck)
            if merged and merged != cookie:
                self._upsert_account_file(name, merged, acct.get("device_id", ""),
                                          acct.get("web_id", ""), acct.get("note", ""),
                                          acct.get("enabled", True))
                self._log("keepalive_refresh name=%s fields=%d", name,
                          len(new_ck.split("; ")))
                return {"name": name, "ok": True, "refreshed": True, "status": status}
        return {"name": name, "ok": True, "refreshed": False, "status": status}

    def _keepalive_all(self):
        """跑一轮保活；已有任务在跑时返回 None。"""
        if not self.keepalive_run_lock.acquire(blocking=False):
            self._log("keepalive_skip busy")
            return None
        try:
            accounts = [a for a in self._load_accounts_file() if a.get("enabled", True)]
            out = []
            for a in accounts:
                name = a.get("name", "")
                try:
                    res = self._keepalive_one(name, a)
                except Exception as e:
                    res = {"name": name, "ok": False, "error": str(e)[:120]}
                out.append(res)
                if not res.get("ok"):
                    self._log("keepalive_fail name=%s err=%s", name, res.get("error", "")[:100])
            ok = len([x for x in out if x.get("ok")])
            self._log("keepalive_done ok=%d/%d", ok, len(out))
            state = {"at": time.time(), "at_text": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "ok": ok, "total": len(out), "results": out}
            with self.keepalive_lock:
                self.last_keepalive = state
            self._save_keepalive_state(state)
            return out
        finally:
            self.keepalive_run_lock.release()

    def _keepalive_loop(self):
        interval = int(self.cfg.get("_keepalive_sec") or 21600)
        warm = int(self.cfg.get("_keepalive_warmup") or 60)
        wait = max(5, min(warm, interval))
        self._log("keepalive_loop start interval=%ds first_run=%ds", interval, wait)
        fails = 0
        while True:
            time.sleep(wait)
            try:
                res = self._keepalive_all()
            except Exception as e:
                self._log("keepalive_error %s", e)
                res = None
            if res is None:
                wait = interval
                continue
            # 只有网络/5xx 这类可恢复失败才快速重试；登录态失效重试没意义
            transient = [x for x in res if not x.get("ok") and not x.get("expired")]
            if transient and fails < 3:
                fails += 1
                wait = min(600, interval)
                self._log("keepalive_retry count=%d wait=%ds", len(transient), wait)
            else:
                fails = 0
                wait = interval

    def _checkin_loop(self):
        hour = self.cfg["checkin"].get("hour") or 9
        if hour < 0 or hour > 23:
            hour = 9
        while True:
            now = time.localtime()
            nxt = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, 0, 0, 0, 0, -1))
            if nxt <= time.time():
                nxt += 86400
            time.sleep(max(1, nxt - time.time()))
            res = self._run_checkin_all()
            self._log("checkin_daily done accounts=%d", len(res))

    # ---------- 扫码 ----------
    def qr_start(self):
        """生成扫码登录，复用浏览器反代（doubao2api.browser）的完整流程。

        裸调 get_qrcode 拿到的码属于匿名会话（没有 ttwid / csrf_token），
        手机确认时上游会直接返回 2035「非法请求」，因此这里走
        QRLogin：首页取基础 Cookie → csrf_token → get_qrcode → 轮询 → 跟进 redirect_url。
        """
        cfg_qr = self.cfg["qr"]
        if not cfg_qr.get("enabled"):
            return {"error": {"code": "qr_disabled", "type": "not_implemented",
                              "message": "扫码登录未启用"}}, 501

        from ..browser.qr_login import QRLogin, QRStatus

        sid = random_hex(8)
        state = {"id": sid, "qr": None, "status": "waiting", "message": "",
                 "account": "", "cookies": {}, "created": time.time()}

        def make_callbacks(qr):
            def on_status(st, msg):
                if msg == "qr_ready" or state.get("qr") is not qr:
                    return
                with self.qr_lock:
                    if st == QRStatus.SCANNED:
                        state["status"] = "scanned"
                    elif st == QRStatus.EXPIRED:
                        state["status"] = "expired"
                        state["message"] = msg or "二维码已过期"
                    elif st == QRStatus.ERROR:
                        state["status"] = "error"
                        state["message"] = msg or "登录失败"

            def on_done(result):
                if state.get("qr") is not qr:
                    return
                cookies = dict(result.cookies or {})
                with self.qr_lock:
                    state["cookies"] = cookies
                if result.status == QRStatus.CONFIRMED and cookies:
                    cookie = "; ".join("%s=%s" % (k, v) for k, v in cookies.items())
                    name = "qr-" + random_hex(4)
                    self._upsert_account_file(name, cookie, "", "", "扫码新增", True)
                    with self.qr_lock:
                        state["account"] = name
                        state["status"] = "confirmed"
                        state["message"] = ""
                    self._log("qr_confirmed id=%s account=%s cookies=%d", sid, name, len(cookies))
                else:
                    if result.status != QRStatus.EXPIRED:
                        self._log("qr_failed id=%s status=%s err=%s", sid,
                                  getattr(result.status, "value", result.status),
                                  (result.error or "")[:120])
                    with self.qr_lock:
                        if state["status"] != "confirmed":
                            state["status"] = ("expired" if result.status == QRStatus.EXPIRED
                                               else "error")
                            state["message"] = result.error or state["message"] or "登录未完成"

            return on_status, on_done

        # 网络偶发超时/代理抖动时自动重试，避免一次抖动就让用户看到失败
        image = ""
        last_err = ""
        for _attempt in range(3):
            qr = QRLogin()
            state["qr"] = qr
            on_status, on_done = make_callbacks(qr)
            qr.start(on_status=on_status, on_done=on_done)

            for _ in range(100):
                if qr.qrcode_data:
                    break
                time.sleep(0.1)

            if qr.qrcode_data:
                image = "data:image/png;base64," + base64.b64encode(qr.qrcode_data).decode()
                break
            last_err = state.get("message") or "获取二维码超时"
            try:
                qr.cancel()
            except Exception:
                pass
            time.sleep(0.5)

        with self.qr_lock:
            self.qr_sess[sid] = state
            stale = [x for x, v in self.qr_sess.items() if time.time() - v["created"] > 600]
            for old in stale:
                gone = self.qr_sess.pop(old, None)
                if gone and gone.get("qr"):
                    try:
                        gone["qr"].cancel()
                    except Exception:
                        pass

        if not image:
            return {"error": {"code": "qr_timeout", "type": "api_error",
                              "message": "获取二维码失败：%s" % last_err}}, 502
        return {"id": sid, "status": "waiting", "image": image, "qrcode_url": ""}, 200

    def qr_poll(self, qid):
        """查状态：轮询与出 Cookie 都由 QRLogin 的后台线程负责，这里只读内存状态。"""
        with self.qr_lock:
            sess = self.qr_sess.get(qid)
            if not sess:
                return {"error": {"code": "qr_not_found", "type": "invalid_request_error",
                                  "message": "会话不存在或已过期"}}, 404
            if sess["status"] in ("expired", "error") and sess.get("qr"):
                try:
                    sess["qr"].cancel()
                except Exception:
                    pass
            return {"id": qid, "status": sess["status"],
                    "message": sess.get("message", ""),
                    "account": sess.get("account", "")}, 200

    # ---------- 控制台账号 CRUD（accounts.json） ----------
    def _upsert_account_file(self, name, cookie, device_id, web_id, note, enabled,
                             local_app_id=""):
        accounts = self._load_accounts_file()
        prof = self._fetch_profile(cookie)
        found = False
        for a in accounts:
            if a.get("name") == name:
                a.update({"cookie": cookie, "device_id": device_id or "", "web_id": web_id or "",
                          "note": note or "", "enabled": enabled})
                if prof:
                    a.update(prof)
                if local_app_id:
                    a["local_app_id"] = str(local_app_id)
                a.setdefault("local_app_id", "582478")
                found = True
                break
        if not found:
            entry = {"name": name, "cookie": cookie, "device_id": device_id or "",
                     "web_id": web_id or "", "note": note or "",
                     "local_app_id": str(local_app_id or "582478"), "enabled": enabled}
            entry.update(prof)
            accounts.append(entry)
        self._save_accounts_file(accounts)
        return self._resync_accounts()

    def _delete_account_file(self, name):
        accounts = [a for a in self._load_accounts_file() if a.get("name") != name]
        self._save_accounts_file(accounts)
        return self._resync_accounts()

    def _toggle_account_file(self, name):
        accounts = self._load_accounts_file()
        new_val = None
        for a in accounts:
            if a.get("name") == name:
                a["enabled"] = not a.get("enabled", True)
                new_val = a["enabled"]
        self._save_accounts_file(accounts)
        return self._resync_accounts(), new_val

