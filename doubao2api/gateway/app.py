# -*- coding: utf-8 -*-
"""整合层：浏览器多模态后端（doubao2api.browser）+ 号池 / 密钥 / 签到 / 本地 CLI / 控制台。

- doubao2api.browser 的 create_app 提供多模态/生成/文件/工具/浏览器 QR 端点（/v1/*、/admin、/auth）
- 我们追加号池 chat（/v1/pool/*）与号池管理/控制台端点（/api/*、/、/healthz）
"""
import asyncio
import hmac
import ipaddress
import json
import os
import time

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from ..browser.unified_server import create_app
from ..browser.chrome_launcher import DEFAULT_CDP_URL
from ..config import load_config, model_list
from ..paths import WEB_DIR
from .compat import (anthropic_error, anthropic_stream_gen, anthropic_to_internal,
                    anthropic_whole_response, mcp_authorized, mcp_handle,
                    responses_stream_gen, responses_to_internal,
                    responses_whole_response)
from ..core.server import Server
from . import local_cli
from ..util import logf, mask_key, random_hex


def _wrap_cors(app, cfg):
    """给 /v1/* 与 /responses 加 CORS（预检 + 响应头），纯 ASGI 包装不影响 SSE 流式。"""
    cors = cfg.get("cors") or {}
    enabled = bool(cors.get("enabled", True))
    origins = [str(o).strip() for o in (cors.get("allow_origins") or ["*"]) if str(o).strip()]

    async def wrapped(scope, receive, send):
        if scope.get("type") != "http" or not enabled:
            return await app(scope, receive, send)
        path = scope.get("path", "")
        is_cors_path = path.startswith("/v1/") or path == "/responses"
        if not is_cors_path:
            return await app(scope, receive, send)
        headers = {}
        for k, v in (scope.get("headers") or []):
            headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        origin = headers.get("origin")
        if not origin:
            return await app(scope, receive, send)
        allowed = ""
        for o in origins:
            if o == "*":
                allowed = "*"
                break
            if o.rstrip("/").lower() == origin.rstrip("/").lower():
                allowed = origin
                break
        preflight = scope.get("method") == "OPTIONS" and bool(headers.get("access-control-request-method"))
        if not allowed:
            if preflight:
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
                return
            return await app(scope, receive, send)
        extra = [(b"access-control-allow-origin", allowed.encode("latin-1"))]
        if allowed != "*":
            extra.append((b"vary", b"Origin"))
        if preflight:
            req_headers = headers.get("access-control-request-headers") or \
                "Authorization, Content-Type, X-API-Key, Anthropic-Version"
            hdr = extra + [
                (b"access-control-allow-methods", b"GET, POST, OPTIONS"),
                (b"access-control-allow-headers", req_headers.encode("latin-1")),
                (b"access-control-max-age", b"86400"),
                (b"content-length", b"0"),
            ]
            await send({"type": "http.response.start", "status": 204, "headers": hdr})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send2(message):
            if message.get("type") == "http.response.start":
                hs = list(message.get("headers") or []) + extra
                message = dict(message, headers=hs)
            await send(message)

        return await app(scope, receive, send2)

    return wrapped


def _wrap_pool_chat_dispatch(app, cfg, srv):
    """让标准 OpenAI 路径 /v1/chat/completions 也支持号池模型。

    模型属于控制台「模型」页（cfg["models"]）时走号池（与 /v1/pool/chat/completions 等价）；
    其他模型（浏览器链路的 doubao / doubao-think 等网页模型）原样交回浏览器反代处理。
    """
    from .compat import parse_model_modifiers
    pool_models = set(model_list(cfg))

    async def _asgi_json(send, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def wrapped(scope, receive, send):
        if (scope.get("type") != "http" or scope.get("method") != "POST"
                or scope.get("path") != "/v1/chat/completions"):
            return await app(scope, receive, send)
        chunks = []
        more = True
        while more:
            msg = await receive()
            chunks.append(msg.get("body", b"") or b"")
            more = bool(msg.get("more_body", False))
        raw = b"".join(chunks)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = None
        model = ""
        if isinstance(body, dict):
            model = str(body.get("model") or "").strip()
        in_pool = False
        if model:
            try:
                base = parse_model_modifiers(cfg, model)["base_model"]
                in_pool = base in pool_models
            except Exception:
                in_pool = False
        replayed = [False]

        async def replay_receive():
            if not replayed[0]:
                replayed[0] = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return await receive()

        if not in_pool:
            return await app(scope, replay_receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in (scope.get("headers") or [])}
        tok = headers.get("x-api-key", "").strip()
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
        key = srv._lookup_key(tok)
        if not key:
            await _asgi_json(send, 401, {"error": {"message": "invalid api key",
                                                   "type": "invalid_request_error"}})
            return
        key_id = key["id"]
        if body.get("stream"):
            resp = StreamingResponse(srv.chat_stream_gen(body, raw, key_id),
                                     media_type="text/event-stream")
            await resp(scope, replay_receive, send)
            return
        payload, err = await asyncio.to_thread(srv.chat_whole, body, raw, key_id)
        if err:
            await _asgi_json(send, 502, {"error": {"message": err, "type": "api_error"}})
            return
        await _asgi_json(send, 200, payload)

    return wrapped


def build_app():
    """构造 FastAPI app 并返回 (app, srv)。"""
    browser_api_key = os.environ.get("DOUBAO_API_KEY", "") or None
    browser_rpm = float(os.environ.get("DOUBAO_RPM_LIMIT", "20"))

    # 浏览器多模态后端（自带 lifespan 启动浏览器）
    app = create_app(api_key=browser_api_key, rpm_limit=browser_rpm)
    # 去掉浏览器后端自带的 /v1/models（它返回的是浏览器链路的 doubao 网页模型清单），
    # 由下面用号池模型（即控制台「模型」页的模型）接管标准 OpenAI /v1/models。
    app.router.routes = [
        r for r in app.router.routes
        if not (getattr(r, "path", None) == "/v1/models" and
                "GET" in (getattr(r, "methods", None) or set()))
    ]

    cfg = load_config(os.environ.get("DOUBAO2API_CONFIG", "config.json"))
    srv = Server(cfg)

    # ---------- 认证辅助 ----------
    def _is_loopback(request: Request) -> bool:
        ip = request.client.host if request.client else ""
        try:
            return ipaddress.ip_address(ip).is_loopback
        except ValueError:
            return ip in ("127.0.0.1", "::1")

    def _bearer(request: Request) -> str:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return request.headers.get("x-api-key", "").strip()

    def _pool_auth(request: Request) -> str:
        tok = _bearer(request)
        k = srv._lookup_key(tok)
        if k:
            return k["id"]
        with srv.keys_lock:
            empty = not srv.keys
        detail = "尚未创建任何密钥，请在控制台「密钥」页生成" if empty else "invalid api key"
        raise HTTPException(status_code=401, detail=detail)

    # ---------- 浏览器态 / Cookie 辅助 ----------
    def _browser_client(request: Request):
        """取浏览器后端在 app.state 上暴露的 BrowserClient（未启动时为 None）。"""
        return getattr(request.app.state, "browser", None)

    def _parse_cookie_str(text):
        out = {}
        for part in (text or "").split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip()
        return out

    def _account_cookie(name):
        for a in srv._load_accounts_file():
            if a.get("name") == name:
                return a.get("cookie", "")
        return ""

    def _admin_auth(request: Request) -> None:
        if _is_loopback(request):
            return
        tok = _bearer(request)
        admin_token = cfg.get("admin_token") or ""
        if admin_token and hmac.compare_digest(tok, admin_token):
            return
        raise HTTPException(status_code=403, detail="管理接口仅限本机访问")

    # ---------- 控制台 / 健康 ----------
    @app.get("/")
    def index():
        # 每次请求重新读盘：改 console.html 后刷新页面即生效，无需重启进程
        return HTMLResponse(srv._load_console_html())

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "accounts": srv.pool.length(),
                "healthy": srv.pool.healthy(),
                "uptime": int(time.time() - srv.up_at)}

    # ---------- 号池 chat（/v1/pool/*）----------
    @app.post("/v1/pool/chat/completions")
    async def pool_chat(request: Request):
        key_id = _pool_auth(request)
        body = await request.json()
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if body.get("stream"):
            return StreamingResponse(srv.chat_stream_gen(body, raw, key_id),
                                     media_type="text/event-stream")
        payload, err = srv.chat_whole(body, raw, key_id)
        if err:
            raise HTTPException(status_code=502, detail=err)
        return JSONResponse(payload)

    def _pool_models_payload():
        data = []
        for m in model_list(cfg):
            win = cfg["work_mode"]["total_window_size"]
            mp = cfg.get("model_params", {}).get(m)
            if mp and mp.get("total_window_size"):
                win = mp["total_window_size"]
            item = {"id": m, "object": "model", "created": int(srv.up_at), "owned_by": "doubao"}
            n = int(win) if str(win).isdigit() else 0
            if n > 0:
                item["context_length"] = n
                item["max_tokens"] = n
            data.append(item)
        return {"object": "list", "data": data}

    @app.get("/v1/pool/models")
    async def pool_models(request: Request):
        _pool_auth(request)
        return _pool_models_payload()

    @app.get("/v1/models")
    async def v1_models(request: Request):
        _pool_auth(request)
        return _pool_models_payload()

    @app.get("/v1/browser/models")
    async def v1_browser_models(request: Request):
        """浏览器链路（豆包网页对话 / 图片 / 音乐 / 视频占位）的模型清单。"""
        _pool_auth(request)
        from ..browser.unified_server import ALL_MODELS
        return {"object": "list", "data": ALL_MODELS}

    @app.get("/v1/models/{model_id:path}")
    async def v1_model_by_id(model_id: str, request: Request):
        _pool_auth(request)
        for m in _pool_models_payload()["data"]:
            if m["id"] == model_id:
                return m
        raise HTTPException(status_code=404, detail="model not found: " + model_id)

    # ---------- 管理接口（GET）----------
    @app.get("/api/status")
    def api_status(request: Request):
        _admin_auth(request)
        return srv._status_payload()

    @app.get("/api/pool")
    def api_pool(request: Request):
        _admin_auth(request)
        return srv.admin_accounts()

    @app.get("/api/models/admin")
    def api_models_admin(request: Request):
        _admin_auth(request)
        return srv.admin_models()

    @app.get("/api/quota")
    def api_quota(request: Request, name: str = ""):
        _admin_auth(request)
        return srv.quota(name)

    @app.get("/api/keys")
    def api_keys(request: Request):
        _admin_auth(request)
        with srv.keys_lock:
            out = [{"id": k["id"], "name": k["name"], "key_masked": mask_key(k.get("key", "")),
                    "key": k.get("key", ""), "created": k.get("created", 0),
                    "enabled": k.get("enabled", True)} for k in srv.keys]
        return {"keys": out, "total": len(out)}

    @app.get("/api/usage")
    def api_usage(request: Request, days: int = 7):
        _admin_auth(request)
        return {"days": days, "usage": srv._aggregate_usage(days)}

    @app.get("/api/checkin")
    def api_checkin(request: Request):
        _admin_auth(request)
        with srv.checkin_lock:
            results = list(srv.last_checkin.values())
        return {"results": results,
                "enabled": cfg["checkin"].get("enabled", True),
                "hour": cfg["checkin"].get("hour", 9),
                "scene": cfg["checkin"].get("scene", ""),
                "server_time": time.strftime("%Y-%m-%d %H:%M:%S")}

    @app.get("/api/overview")
    def api_overview(request: Request):
        _admin_auth(request)
        st = srv._status_payload()
        quota = srv.quota()
        usage7 = srv._aggregate_usage(7)
        today = srv._today_stats()
        return {
            "gateway": st,
            "accounts_enabled": st["total"],
            "quota": quota,
            "today_chars": today["chars"],
            "today_tokens_est": sum(u["today_tokens"] for u in usage7),
            "usage_today_requests": sum(u["today_requests"] for u in usage7),
            "usage_tokens_7d": sum(u["tokens"] for u in usage7),
            "requests_today": today["requests"],
            "avg_latency_ms": today["avg_latency_ms"],
        }

    @app.get("/api/accounts")
    def api_accounts(request: Request):
        _admin_auth(request)
        accounts = srv._load_accounts_file()
        items = [{"name": a.get("name", ""), "device_id": a.get("device_id", ""),
                  "web_id": a.get("web_id", ""), "note": a.get("note", ""),
                  "mobile": a.get("mobile", ""), "nickname": a.get("nickname", ""),
                  "enabled": a.get("enabled", True)} for a in accounts]
        return {"accounts": items}

    @app.get("/api/logs")
    def api_logs(request: Request, limit: int = 50):
        _admin_auth(request)
        return {"logs": srv._read_logs(min(max(limit, 1), 500))}

    @app.get("/api/settings")
    def api_settings(request: Request):
        _admin_auth(request)
        return {
            "listen": cfg["listen"],
            "gw_base": cfg["listen"],
            "gw_key_set": bool(srv.keys),
            "accounts_file": srv.accounts_path(),
            "keys_file": srv.keys_path(),
            "usage_file": srv.usage_path(),
            "default_model": cfg["default_model"],
            "checkin_enabled": cfg["checkin"].get("enabled", True),
            "work_mode_enabled": cfg["work_mode"].get("enabled", True),
            "work_mode_bot_id": cfg["work_mode"].get("bot_id", ""),
            "work_mode_mode_id": cfg["work_mode"].get("mode_id", ""),
            "multimodal": True,
        }

    @app.get("/api/models")
    def api_models(request: Request):
        _admin_auth(request)
        items = [{"id": m} for m in model_list(cfg)]
        return {"models": items, "items": items}

    # ---------- 独立登录页（可作为链接分发） ----------
    @app.get("/login", response_class=HTMLResponse)
    def login_page():
        path = os.path.join(WEB_DIR, "login.html")
        try:
            with open(path, "r", encoding="utf-8") as f:
                return HTMLResponse(f.read())
        except OSError:
            return HTMLResponse(
                "<!doctype html><meta charset=utf-8><h1>login.html 未找到</h1>",
                status_code=500)

    # ---------- 管理接口（POST）----------
    @app.post("/api/accounts")
    async def api_upsert_account(request: Request):
        _admin_auth(request)
        b = await request.json()
        name = (b.get("name") or "").strip()
        cookie = (b.get("cookie") or "").strip()
        if not name or not cookie:
            raise HTTPException(status_code=400, detail="name/cookie 必填")
        reload_res = srv._upsert_account_file(name, cookie, b.get("device_id", ""),
                                              b.get("web_id", ""), b.get("note", ""), True)
        return {"ok": True, "reload": reload_res}

    @app.post("/api/accounts/{name}/toggle")
    def api_toggle_account(name: str, request: Request):
        _admin_auth(request)
        reload_res, val = srv._toggle_account_file(name)
        return {"ok": True, "enabled": val, "reload": reload_res}

    # ---------- 浏览器内登录（手机号 / 验证码 / 扫码都走弹窗） ----------
    @app.get("/api/login/browser/status")
    def api_login_browser_status(request: Request):
        _admin_auth(request)
        client = _browser_client(request)
        if client is None:
            target = os.environ.get("DOUBAO_CDP_URL", DEFAULT_CDP_URL)
            return {"running": False, "logged_in": False, "mode": "cdp",
                    "cdp_url": target}
        return {"running": True, "logged_in": bool(client.is_ready),
                "needs_captcha": bool(getattr(client, "needs_captcha", False)),
                "mode": "cdp" if getattr(client, "cdp_url", "") else "bundled",
                "cdp_url": getattr(client, "cdp_url", "") or ""}

    @app.post("/api/login/browser/open")
    async def api_login_browser_open(request: Request):
        _admin_auth(request)
        client = _browser_client(request)
        if client is None:
            raise HTTPException(status_code=503,
                                detail="浏览器还没启动：先点「启动浏览器」")
        try:
            shown = await client.open_login_dialog()
        except Exception as e:
            raise HTTPException(status_code=500, detail="打开登录框失败: %s" % e)
        return {"ok": True, "dialog": bool(shown), "logged_in": bool(client.is_ready)}

    @app.post("/api/login/browser/recheck")
    async def api_login_browser_recheck(request: Request):
        _admin_auth(request)
        client = _browser_client(request)
        if client is None:
            raise HTTPException(status_code=503,
                                detail="浏览器还没启动：先点「启动浏览器」")
        try:
            ok = await client.recheck_login()
        except Exception as e:
            raise HTTPException(status_code=500, detail="检测登录态失败: %s" % e)
        return {"ok": True, "logged_in": bool(ok)}

    @app.post("/api/accounts/from-browser")
    async def api_account_from_browser(request: Request):
        """把网页反代浏览器当前的登录 Cookie 直接写入号池，免手工复制。"""
        _admin_auth(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        client = _browser_client(request)
        if client is None:
            raise HTTPException(status_code=503, detail="网页反代未开启：先「多模态」里开启浏览器")
        if not client.is_ready:
            raise HTTPException(status_code=400,
                                detail="浏览器未登录：先在窗口里完成登录（手机号/扫码），再点「检测并抓取」")
        try:
            cookies = await client.get_cookies_dict()
        except Exception as e:
            raise HTTPException(status_code=500, detail="读取浏览器 Cookie 失败: %s" % e)
        if not (cookies or {}).get("sessionid"):
            raise HTTPException(status_code=400,
                                detail="浏览器里还没有真正的登录态（缺 sessionid）：先在窗口里完成登录")
        cookie = "; ".join("%s=%s" % (k, v) for k, v in (cookies or {}).items())
        if not cookie:
            raise HTTPException(status_code=400, detail="没有读到 doubao 域 Cookie")
        name = (body.get("name") or "").strip() or "browser-main"
        reload_res = srv._upsert_account_file(name, cookie, "", "", "导入自网页反代登录", True,
                                              local_app_id="497858")
        logf("从浏览器导入账号 %s（%d 个 cookie）", name, len(cookies))
        return {"ok": True, "account": {"name": name, "cookie_len": len(cookie)},
                "reload": reload_res}

    @app.post("/api/accounts/{name}/sync-browser")
    async def api_account_sync_browser(name: str, request: Request):
        """把号池里某个账号的 Cookie 注入网页反代浏览器（一次扫码两边都登录）。"""
        _admin_auth(request)
        client = _browser_client(request)
        if client is None:
            raise HTTPException(status_code=503, detail="网页反代未开启：先「多模态」里开启浏览器")
        cookie = _account_cookie(name)
        if not cookie:
            raise HTTPException(status_code=404, detail="号池里没有账号 %s" % name)
        cookies = _parse_cookie_str(cookie)
        if not cookies:
            raise HTTPException(status_code=400, detail="账号 %s 的 Cookie 为空" % name)
        try:
            ok = await client.inject_cookies_and_reload(cookies)
        except Exception as e:
            raise HTTPException(status_code=500, detail="注入 Cookie 失败: %s" % e)
        return {"ok": True, "logged_in": bool(ok), "cookies": len(cookies)}

    @app.post("/api/keys")
    async def api_create_key(request: Request):
        _admin_auth(request)
        b = await request.json()
        name = (b.get("name") or "").strip() or ("key-" + random_hex(3))
        k = {"id": "k" + random_hex(4), "name": name, "key": "sk-" + random_hex(16),
             "created": int(time.time()), "enabled": True}
        with srv.keys_lock:
            srv.keys.append(k)
        srv._save_keys()
        return {"key": k}

    @app.post("/api/checkin")
    def api_run_checkin(request: Request, name: str = ""):
        _admin_auth(request)
        res = srv._run_checkin_all(name)
        return {"results": res, "total": len(res)}

    # ---------- Cookie 保活 ----------
    @app.get("/api/keepalive")
    def api_keepalive(request: Request):
        _admin_auth(request)
        ka = cfg.get("keepalive", {})
        with srv.keepalive_lock:
            last = dict(srv.last_keepalive)
        return {"enabled": ka.get("enabled", True),
                "interval": ka.get("interval", "6h"),
                "interval_seconds": int(cfg.get("_keepalive_sec", 21600)),
                "warmup_seconds": int(cfg.get("_keepalive_warmup", 60)),
                "url": srv.KEEPALIVE_URL,
                "last": last,
                "server_time": time.strftime("%Y-%m-%d %H:%M:%S")}

    @app.post("/api/keepalive")
    def api_run_keepalive(request: Request):
        _admin_auth(request)
        res = srv._keepalive_all()
        if res is None:
            return {"busy": True, "results": [], "total": 0, "ok": 0}
        return {"results": res, "total": len(res),
                "ok": len([x for x in res if x.get("ok")])}

    # ---------- 本地 CLI 服务保活（豆包「本地电脑」常驻执行端）----------
    @app.get("/api/local-cli/service")
    def api_local_cli_service(request: Request):
        _admin_auth(request)
        return local_cli.service_snapshot(cfg)

    @app.post("/api/local-cli/service/start")
    def api_local_cli_service_start(request: Request):
        _admin_auth(request)
        return local_cli.service_start(cfg)

    @app.post("/api/local-cli/service/stop")
    def api_local_cli_service_stop(request: Request):
        _admin_auth(request)
        return local_cli.service_stop(cfg)

    @app.post("/api/models/test")
    async def api_model_test(request: Request):
        _admin_auth(request)
        b = await request.json()
        started = time.time()
        model = b.get("model", "")
        req = {"model": model or cfg["default_model"],
               "metadata": {"conversation_id": "model-test-" + (model or "x")},
               "messages": [{"role": "user", "content": "只回一个字：好"}]}
        raw = json.dumps(req, ensure_ascii=False).encode("utf-8")
        payload, err = await asyncio.to_thread(srv.chat_whole, req, raw, "")
        if err:
            return {"ok": False, "error": err[:200],
                    "latency_ms": int((time.time() - started) * 1000)}
        text = ((payload.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        bad = any(k in (text or "") for k in ("出了点问题", "稍后重试", "系统繁忙"))
        return {"ok": not bad, "reply": text,
                "latency_ms": int((time.time() - started) * 1000),
                "error": "上游返回错误话术" if bad else ""}

    @app.post("/api/test")
    async def api_test(request: Request):
        """控制台测试台：号池流式 chat（SSE 透传）。"""
        _admin_auth(request)
        b = await request.json()
        req = {"model": b.get("model") or cfg["default_model"],
               "stream": True,
               "metadata": {"conversation_id": b.get("conversation_id") or "panel-test"},
               "messages": [{"role": "user", "content": b.get("message") or "你好"}]}
        if b.get("reasoning_effort"):
            req["reasoning_effort"] = b["reasoning_effort"]
        if b.get("work_mode") is not None and b.get("work_mode") != "":
            req["work_mode"] = b["work_mode"]
        raw = json.dumps(req, ensure_ascii=False).encode("utf-8")
        return StreamingResponse(srv.chat_stream_gen(req, raw, ""),
                                 media_type="text/event-stream")

    # ---------- 号池扫码（我们自己的 QR 逻辑）----------
    @app.post("/api/qr")
    async def api_qr_start(request: Request):
        _admin_auth(request)
        data, code = srv.qr_start()
        return JSONResponse(data, status_code=code)

    @app.get("/api/qr/{qid}")
    def api_qr_poll(qid: str, request: Request):
        _admin_auth(request)
        data, code = srv.qr_poll(qid)
        return JSONResponse(data, status_code=code)

    # ---------- 管理接口（DELETE）----------
    @app.delete("/api/accounts/{name}")
    def api_delete_account(name: str, request: Request):
        _admin_auth(request)
        srv._delete_account_file(name)
        return {"ok": True, "reload": {"total": srv.pool.length()}}

    @app.delete("/api/keys/{kid}")
    def api_delete_key(kid: str, request: Request):
        _admin_auth(request)
        with srv.keys_lock:
            srv.keys = [k for k in srv.keys if k["id"] != kid]
        srv._save_keys()
        return {"ok": True, "id": kid}

    # ---------- 兼容协议：Anthropic /v1/messages、OpenAI Responses、内置 MCP ----------
    @app.post("/v1/messages")
    async def anthropic_messages(request: Request):
        key_id = _pool_auth(request)
        try:
            areq = await request.json()
        except Exception:
            return JSONResponse(anthropic_error(400, "请求体不是合法 JSON"), status_code=400)
        if not isinstance(areq, dict) or not areq.get("messages"):
            return JSONResponse(anthropic_error(400, "messages 不能为空"), status_code=400)
        try:
            ireq = anthropic_to_internal(areq, cfg)
        except ValueError as e:
            return JSONResponse(anthropic_error(400, str(e)), status_code=400)
        raw = json.dumps(ireq, ensure_ascii=False).encode("utf-8")
        if ireq.get("stream"):
            return StreamingResponse(anthropic_stream_gen(srv, ireq, raw, key_id),
                                     media_type="text/event-stream")
        status, payload = await asyncio.to_thread(anthropic_whole_response, srv, ireq, raw, key_id)
        return JSONResponse(payload, status_code=status)

    @app.post("/v1/responses")
    @app.post("/responses")
    async def openai_responses(request: Request):
        key_id = _pool_auth(request)
        try:
            rreq = await request.json()
        except Exception:
            return JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request_error",
                                           "code": "bad_json"}}, status_code=400)
        try:
            ireq = responses_to_internal(rreq if isinstance(rreq, dict) else {}, cfg)
        except ValueError as e:
            return JSONResponse({"error": {"message": str(e), "type": "invalid_request_error",
                                           "code": "bad_input"}}, status_code=400)
        raw = json.dumps(ireq, ensure_ascii=False).encode("utf-8")
        if ireq.get("stream"):
            return StreamingResponse(responses_stream_gen(srv, ireq, raw, key_id),
                                     media_type="text/event-stream")
        status, payload = await asyncio.to_thread(responses_whole_response, srv, ireq, raw, key_id)
        return JSONResponse(payload, status_code=status)

    @app.post("/mcp")
    @app.get("/mcp")
    async def mcp_endpoint(request: Request):
        tok = _bearer(request) or (request.query_params.get("token") or "").strip()
        if not mcp_authorized(cfg, tok, _is_loopback(request)):
            return JSONResponse({"jsonrpc": "2.0", "error": {
                "code": -32001, "message": "MCP 端点仅限本机或携带 mcp.token 访问"}}, status_code=403)
        if request.method == "GET":
            return Response(status_code=200, media_type="text/event-stream")
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "error": {"code": -32700, "message": "parse error"}})
        if isinstance(body, dict):
            logf("mcp_rpc method=%s", body.get("method", ""))
        if isinstance(body, dict) and body.get("method") == "tools/call":
            status, payload = await asyncio.to_thread(mcp_handle, cfg, body)
        else:
            status, payload = mcp_handle(cfg, body)
        if payload is None:
            return Response(status_code=202)
        return JSONResponse(payload, status_code=status)

    # ---------- 本地执行：把本机 doubao CLI 包装成 OpenAI 兼容端点（/v1/local/*）----------
    # 兼容部分客户端：Base URL 不以 /v1 结尾时会自动补成 <base>/v1/models、<base>/v1/chat/completions，
    # 所以同时接受 /v1/local/v1/*（以及误写成 /local/v1/*）的别名。
    @app.get("/v1/local/status")
    @app.get("/v1/local/v1/status")
    @app.get("/local/v1/status")
    def local_cli_status(request: Request):
        _pool_auth(request)
        return local_cli.status(cfg)

    @app.get("/v1/local/models")
    @app.get("/v1/local/v1/models")
    @app.get("/local/v1/models")
    def local_cli_models(request: Request):
        _pool_auth(request)
        return local_cli.list_models(cfg)

    @app.post("/v1/local/chat/completions")
    @app.post("/v1/local/v1/chat/completions")
    @app.post("/local/v1/chat/completions")
    async def local_cli_chat(request: Request):
        key_id = _pool_auth(request)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"message": "请求体不是合法 JSON",
                                           "type": "invalid_request_error", "code": "bad_json"}},
                                status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": {"message": "请求体必须是 JSON 对象",
                                           "type": "invalid_request_error"}},
                                status_code=400)
        # 兼容不发送 workspace 字段的客户端（如 opencode）：可用 X-Local-Workspace 头或 ?workspace= 指定
        ws_hint = (request.headers.get("x-local-workspace")
                   or request.query_params.get("workspace") or "").strip()
        if ws_hint and not (body.get("workspace") or "").strip():
            body["workspace"] = ws_hint
        # OpenCode Desktop 每次请求都带稳定的会话头 x-opencode-session / x-session-id；
        # 用它做会话映射 key，避免历史被压缩/首条消息变化后误判为新对话而新建豆包会话
        csid = (request.headers.get("x-opencode-session")
                or request.headers.get("x-session-id")
                or request.headers.get("x-conversation-id") or "").strip()
        if csid:
            body["_client_session_id"] = csid
        try:
            local_cli.build_command(cfg, body)
        except Exception as e:
            return JSONResponse({"error": {"message": str(e), "type": "invalid_request_error"}},
                                status_code=400)
        if body.get("stream"):
            return StreamingResponse(local_cli.stream_chat(cfg, srv, body, key_id),
                                     media_type="text/event-stream")
        payload, err = await asyncio.to_thread(local_cli.chat_whole, cfg, srv, body, key_id)
        if err:
            return JSONResponse({"error": {"message": err, "type": "api_error",
                                           "code": "local_cli_error"}}, status_code=502)
        return JSONResponse(payload)

    app = _wrap_pool_chat_dispatch(app, cfg, srv)
    wrapped = _wrap_cors(app, cfg)
    # 启动 CLI 本地服务保活线程（local_cli.service_keepalive 开启时生效）
    try:
        local_cli.service_manager_start(cfg)
    except Exception:
        pass
    return wrapped, srv
