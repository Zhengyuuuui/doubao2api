# -*- coding: utf-8 -*-
"""图片输入：从消息中提取图片引用、抓取/校验、上传到豆包 ImageX 并注册为资源附件。"""
import base64
import binascii
import datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
import zlib
import struct

from ..util import logf, new_uuid, random_hex, short_hash

MAX_IMAGES_PER_REQUEST = 10
MAX_IMAGE_BYTES = 15 << 20


# ---------------------------------------------------------------------------
# 从消息中提取图片引用
# ---------------------------------------------------------------------------
def _msg_image_refs(content):
    refs = []
    if not isinstance(content, list):
        return refs
    for part in content:
        if not isinstance(part, dict):
            continue
        typ = str(part.get("type") or "").strip().lower()
        if typ in ("image_url", "input_image"):
            iu = part.get("image_url")
            if isinstance(iu, str) and iu.strip():
                refs.append({"url": iu.strip()})
            elif isinstance(iu, dict) and isinstance(iu.get("url"), str) and iu["url"].strip():
                refs.append({"url": iu["url"].strip()})
        elif typ == "image":
            src = part.get("source")
            if isinstance(src, dict):
                st = str(src.get("type") or "").strip().lower()
                if st == "base64" and str(src.get("data") or "").strip():
                    refs.append({"media_type": str(src.get("media_type") or "").strip(),
                                 "base64": str(src["data"]).strip()})
                elif st == "url" and str(src.get("url") or "").strip():
                    refs.append({"url": str(src["url"]).strip()})
    return refs


def extract_image_refs(msgs, only_last_turn=False):
    msgs = msgs or []
    if only_last_turn:
        last_start = len(msgs)
        for i in range(len(msgs) - 1, -1, -1):
            r = str(msgs[i].get("role") or "").strip().lower()
            if r in ("user", "tool"):
                last_start = i
            else:
                break
        if last_start >= len(msgs):
            return []
        out = []
        for i in range(last_start, len(msgs)):
            out.extend(_msg_image_refs(msgs[i].get("content")))
        return out
    all_refs = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        r = str(m.get("role") or "").strip().lower()
        if r in ("user", "tool"):
            all_refs.extend(_msg_image_refs(m.get("content")))
    return all_refs


# ---------------------------------------------------------------------------
# 安全校验 / 解码 / 抓取
# ---------------------------------------------------------------------------
def _is_private_ip(ip):
    try:
        ip = ipaddress.ip_address(ip)
    except ValueError:
        return True
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global


def _is_disallowed_host(host):
    h = (host or "").strip().lower().rstrip(".")
    return h == "" or h == "localhost" or h.endswith(".local")


def _validate_remote_url(u):
    if not u.scheme in ("http", "https"):
        raise ValueError("图片 URL 仅支持 http/https")
    host = u.hostname or ""
    if _is_disallowed_host(host):
        raise ValueError("禁止访问本机或内网图片地址")
    try:
        ip = ipaddress.ip_address(host)
        if _is_private_ip(str(ip)):
            raise ValueError("禁止访问内网 IP 图片地址")
    except ValueError as e:
        if "禁止" in str(e):
            raise
    return host


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_remote_image(url, timeout=20, max_bytes=MAX_IMAGE_BYTES):
    u = urllib.parse.urlsplit(url)
    _validate_remote_url(u)
    host = u.hostname or ""
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        raise ValueError("图片域名解析失败")
    if not infos:
        raise ValueError("图片域名解析失败")
    for info in infos:
        addr = info[4][0]
        if _is_private_ip(addr):
            raise ValueError("图片域名解析到内网地址，已拦截")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/147.0.0.0 Safari/537.36"})
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise ValueError("远程图片返回 HTTP %d" % e.code)
    except Exception as e:
        raise ValueError("下载远程图片失败: %s" % e)
    try:
        if resp.status < 200 or resp.status >= 300:
            raise ValueError("远程图片返回 HTTP %d" % resp.status)
        data = resp.read(max_bytes + 1)
    finally:
        try:
            resp.close()
        except Exception:
            pass
    if len(data) > max_bytes:
        raise ValueError("远程图片超过 15MB 限制")
    ct = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
    return ct.lower(), data


def _decode_base64_payload(raw):
    cleaned = "".join(ch for ch in raw if ch not in "\r\n \t")
    if len(cleaned) > (MAX_IMAGE_BYTES * 4) // 3 + 1024:
        raise ValueError("base64 图片体积超过 15MB 上限")
    try:
        return base64.b64decode(cleaned, validate=False)
    except (binascii.Error, ValueError):
        raise ValueError("无效的 base64 编码")


def _decode_data_uri(uri):
    comma = uri.find(",")
    if comma < 0:
        raise ValueError("无效的 data URI")
    meta = uri[len("data:"):comma]
    payload = uri[comma + 1:]
    if ";base64" not in meta.lower():
        raise ValueError("data URI 必须为 base64 编码")
    mime_hint = meta.split(";")[0].strip()
    return mime_hint, _decode_base64_payload(payload)


def detect_image_mime(data, hint=""):
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    h = (hint or "").strip().lower()
    if h.startswith("image/"):
        if h in ("image/png",):
            return "image/png", "png"
        if h in ("image/jpeg", "image/jpg"):
            return "image/jpeg", "jpg"
        if h == "image/gif":
            return "image/gif", "gif"
        if h == "image/webp":
            return "image/webp", "webp"
    raise ValueError("仅支持 PNG / JPEG / GIF / WebP")


def sniff_image_dimensions(data, mime):
    try:
        if mime == "image/png":
            if len(data) >= 24 and data[12:16] == b"IHDR":
                w, h = struct.unpack(">II", data[16:24])
                return int(w), int(h)
        elif mime == "image/gif":
            if len(data) >= 10:
                w, h = struct.unpack("<HH", data[6:10])
                return int(w), int(h)
        elif mime == "image/jpeg":
            i = 2
            n = len(data)
            while i + 9 < n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                if i + 4 > n:
                    break
                seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if i + 9 <= n:
                        h, w = struct.unpack(">HH", data[i + 5:i + 9])
                        return int(w), int(h)
                    break
                if seglen < 2:
                    break
                i += 2 + seglen
        elif mime == "image/webp":
            if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                chunk = data[12:16]
                if chunk == b"VP8X":
                    w = 1 + (data[24] | (data[25] << 8) | (data[26] << 16))
                    h = 1 + (data[27] | (data[28] << 8) | (data[29] << 16))
                    return w, h
                if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
                    w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
                    h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
                    return w, h
                if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
                    bits = struct.unpack("<I", data[21:25])[0]
                    return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    except Exception:
        pass
    return 0, 0


def prepare_image_inputs(refs):
    """把图片引用解析成二进制输入，返回 [{data, mime_type, ext, filename, width, height}]。"""
    if not refs:
        return []
    if len(refs) > MAX_IMAGES_PER_REQUEST:
        raise ValueError("单次请求图片数量超过上限（最多 %d 张）" % MAX_IMAGES_PER_REQUEST)
    out = []
    for idx, ref in enumerate(refs):
        hint = ""
        try:
            if ref.get("base64"):
                hint = ref.get("media_type") or ""
                data = _decode_base64_payload(ref["base64"])
            else:
                url = ref.get("url") or ""
                low = url.lower()
                if low.startswith("data:"):
                    hint, data = _decode_data_uri(url)
                elif low.startswith("http://") or low.startswith("https://"):
                    hint, data = _fetch_remote_image(url)
                else:
                    raise ValueError("格式不支持（仅支持 data:image/...;base64 或 http/https 图片链接）")
        except ValueError as e:
            raise ValueError("第 %d 张图片解析失败: %s" % (idx + 1, e))
        if not data:
            raise ValueError("第 %d 张图片内容为空" % (idx + 1))
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("第 %d 张图片超过 15MB 大小限制" % (idx + 1))
        try:
            mime, ext = detect_image_mime(data, hint)
        except ValueError as e:
            raise ValueError("第 %d 张图片类型不受支持: %s" % (idx + 1, e))
        w, h = sniff_image_dimensions(data, mime)
        out.append({"data": data, "mime_type": mime, "ext": ext,
                    "filename": "image_%d.%s" % (idx + 1, ext), "width": w, "height": h})
    return out


# ---------------------------------------------------------------------------
# 上传到豆包 ImageX 并注册
# ---------------------------------------------------------------------------
def _aws_escape(s):
    out = []
    for b in str(s).encode("utf-8"):
        ch = chr(b)
        if ch.isalnum() or ch in "-_.":
            out.append(ch)
        elif ch == "~":
            out.append("~")
        else:
            out.append("%%%02X" % b)
    return "".join(out)


def _imagex_query(params):
    return "&".join("%s=%s" % (_aws_escape(k), _aws_escape(params[k])) for k in sorted(params))


def _hmac_sha256(key, data):
    return hmac.new(key, data.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(b):
    return hashlib.sha256(b).hexdigest()


def sign_imagex_request(method, params, creds, body=b"", now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    ts = now.strftime("%Y%m%dT%H%M%SZ")
    day = ts[:8]
    scope = day + "/cn-north-1/imagex/aws4_request"
    body = body or b""
    body_hash = _sha256_hex(body)
    hdrs = {"x-amz-date": ts, "x-amz-security-token": creds.get("session_token", "")}
    if body:
        hdrs["x-amz-content-sha256"] = body_hash
    names = sorted(hdrs)
    canon_hdrs = "".join("%s:%s\n" % (k, hdrs[k]) for k in names)
    signed_hdrs = ";".join(names)
    canonical = "\n".join([method.upper(), "/", _imagex_query(params), canon_hdrs, signed_hdrs, body_hash])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", ts, scope, _sha256_hex(canonical.encode("utf-8"))])
    k_date = _hmac_sha256(("AWS4" + creds.get("secret_key", "")).encode("utf-8"), day)
    k_region = _hmac_sha256(k_date, "cn-north-1")
    k_service = _hmac_sha256(k_region, "imagex")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    sig = hmac.new(k_signing, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    hdrs["Authorization"] = ("AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s" %
                             (creds.get("access_key", ""), scope, signed_hdrs, sig))
    return hdrs


def _allowed_upload_base(host, imagex, base_url):
    h = (host or "").strip()
    if not h or any(c in h for c in "/@?#\\ \t\r\n"):
        raise ValueError("上游返回非法上传域名: %r" % h)
    if ":" in h:
        raise ValueError("上游返回带端口的非法上传域名: %r" % h)
    parsed = urllib.parse.urlsplit("https://" + h)
    if parsed.username or parsed.password or parsed.port or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("上游返回非法上传域名: %r" % h)
    if (parsed.hostname or "").lower() != h.lower():
        raise ValueError("上游返回非法上传域名: %r" % h)
    lower = h.lower()
    if imagex:
        if lower not in ("imagex.bytedanceapi.com", "imagex.volcengineapi.com"):
            raise ValueError("不受支持的 ImageX 域名: %r" % host)
        return "https://" + lower
    for sfx in (".snssdk.com", ".byteimg.com", ".volces.com"):
        if len(lower) > len(sfx) and lower.endswith(sfx):
            return "https://" + lower
    raise ValueError("不受支持的图片存储域名: %r" % host)


def _escape_uri_path(uri):
    return "/".join(urllib.parse.quote(seg, safe="") for seg in str(uri).split("/"))


def _extract_cookie(cookie, key):
    for part in (cookie or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() == key:
                return v.strip()
    return ""


def _http_json(url, method="POST", body=None, headers=None, timeout=30, raw=False):
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        raw_bytes = resp.read(2 << 20)
        status = resp.status
    except urllib.error.HTTPError as e:
        raw_bytes = e.read(2 << 20) if e.fp else b""
        status = e.code
    if raw:
        return status, raw_bytes
    try:
        return status, json.loads(raw_bytes.decode("utf-8", "replace") or "{}")
    except ValueError:
        return status, {"_raw": raw_bytes.decode("utf-8", "replace")[:300]}


def _attachment(img):
    fmt = (img.get("mime_type") or "image/png").split("/")[-1] or "png"
    return {
        "type": 1,
        "identifier": img.get("identifier", ""),
        "image": {
            "name": img.get("filename", ""),
            "uri": img.get("uri", ""),
            "image_ori": {
                "url": "",
                "width": img.get("width", 0),
                "height": img.get("height", 0),
                "format": fmt,
                "url_formats": {},
            },
        },
        "parse_state": 1,
        "review_state": 1,
        "upload_status": 1,
        "progress": 100,
        "src": "",
    }


def upload_image(cfg, acct, chat_url, img):
    """走完豆包 4 步图片上传协议，返回带 attachment 的 UploadedImage 字典。"""
    u = urllib.parse.urlsplit(chat_url)
    base = "%s://%s" % (u.scheme, u.netloc)
    raw_query = u.query
    cookie = acct.get("cookie") or ""
    ua = (cfg.get("upstream") or {}).get("user_agent") or "Mozilla/5.0"
    csrf = _extract_cookie(cookie, "passport_csrf_token")

    def api_post(path, payload):
        url = base + path + (("?" + raw_query) if raw_query else "")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": base,
            "Referer": base + "/chat/",
            "agw-js-conv": "str",
            "User-Agent": ua,
            "Cookie": cookie,
        }
        if csrf:
            headers["X-Tt-Passport-Csrf-Token"] = csrf
        status, data = _http_json(url, "POST", payload, headers, timeout=30)
        if status != 200:
            raise ValueError("豆包图片接口返回 HTTP %d: %s" % (status, str(data)[:200]))
        if not isinstance(data, dict):
            raise ValueError("豆包图片接口返回非 JSON")
        if data.get("code") not in (0, "0", None):
            raise ValueError("豆包图片接口报错(%s): %s" % (data.get("code"), data.get("msg")))
        d = data.get("data")
        if not isinstance(d, dict):
            raise ValueError("豆包图片接口未返回 data")
        return d

    prep = api_post("/alice/resource/prepare_upload",
                    {"tenant_id": "5", "scene_id": "5", "resource_type": 2})
    upload_host = prep.get("upload_host") or ""
    service_id = prep.get("service_id") or ""
    imagex_base = _allowed_upload_base(upload_host, True, base)
    auth = prep.get("upload_auth_token") if isinstance(prep.get("upload_auth_token"), dict) else {}
    creds = {"access_key": auth.get("access_key", ""), "secret_key": auth.get("secret_key", ""),
             "session_token": auth.get("session_token", "")}
    if not service_id or not creds["access_key"] or not creds["secret_key"] or not creds["session_token"]:
        raise ValueError("prepare_upload 返回凭证不完整")

    data = img["data"]
    ext = "." + img.get("ext", "png")
    apply_params = {
        "Action": "ApplyImageUpload", "Version": "2018-08-01", "ServiceId": service_id,
        "FileSize": str(len(data)), "FileExtension": ext,
        "s": random_hex(3), "device_platform": "web",
    }
    headers = sign_imagex_request("GET", apply_params, creds, b"")
    status, applied = _http_json(imagex_base + "/?" + _imagex_query(apply_params), "GET", None,
                                 headers, timeout=30)
    if status != 200:
        raise ValueError("ApplyImageUpload 返回 HTTP %d" % status)
    if (applied.get("ResponseMetadata") or {}).get("Error"):
        raise ValueError("ApplyImageUpload 被上游拒绝")
    addr = ((applied.get("Result") or {}).get("UploadAddress") or {})
    hosts = addr.get("UploadHosts") or []
    infos = addr.get("StoreInfos") or []
    session_key = addr.get("SessionKey") or ""
    if not hosts or not infos or not session_key:
        raise ValueError("ApplyImageUpload 未返回上传地址")
    store_uri = infos[0].get("StoreUri") or ""
    store_auth = infos[0].get("Auth") or ""
    if not store_uri or not store_auth or store_uri.startswith("/") or ".." in store_uri:
        raise ValueError("ApplyImageUpload 返回非法 StoreUri")
    upload_base = _allowed_upload_base(hosts[0], False, base)

    put_url = upload_base + "/upload/v1/" + _escape_uri_path(store_uri)
    put_headers = {
        "Authorization": store_auth,
        "Content-CRC32": "%08x" % (zlib.crc32(data) & 0xFFFFFFFF),
        "Content-Type": "application/octet-stream",
    }
    status, put_bytes = _http_json(put_url, "POST", data, put_headers, timeout=60, raw=True)
    if status != 200:
        raise ValueError("图片存储上传返回 HTTP %d" % status)
    try:
        put_res = json.loads(put_bytes.decode("utf-8", "replace") or "{}")
    except ValueError:
        raise ValueError("图片存储上传返回非 JSON")
    if isinstance(put_res, dict) and put_res.get("code") is not None:
        cs = str(put_res.get("code"))
        if cs not in ("0", "2000"):
            raise ValueError("图片存储上传被拒绝(code=%s)" % cs)

    commit_params = {"Action": "CommitImageUpload", "Version": "2018-08-01", "ServiceId": service_id}
    commit_body = json.dumps({"SessionKey": session_key}).encode("utf-8")
    headers = sign_imagex_request("POST", commit_params, creds, commit_body)
    headers["Content-Type"] = "application/json"
    status, committed = _http_json(imagex_base + "/?" + _imagex_query(commit_params), "POST",
                                   commit_body, headers, timeout=30)
    if status != 200:
        raise ValueError("CommitImageUpload 返回 HTTP %d" % status)
    if (committed.get("ResponseMetadata") or {}).get("Error"):
        raise ValueError("CommitImageUpload 被拒绝")
    results = ((committed.get("Result") or {}).get("Results") or [])
    if not results or results[0].get("UriStatus") != 2000:
        raise ValueError("CommitImageUpload 未确认图片状态")

    identifier = random_hex(16)
    md5hex = hashlib.md5(data).hexdigest()
    fmt = (img.get("mime_type") or "image/png").split("/")[-1] or "png"
    reg = api_post("/alice/resource/register", {
        "tenant_id": "5", "scene_id": "5",
        "resource_list": [{
            "uri": store_uri, "resource_type": 2,
            "meta": {"image_meta": {
                "data": {"md5": md5hex, "identifier": identifier},
                "parse_extra": {},
                "image_info": {"file_name": img.get("filename", ""), "format": fmt,
                               "size": len(data)},
            }},
        }],
    })
    rec = reg.get(store_uri)
    if not isinstance(rec, dict) or not rec.get("resource_id"):
        raise ValueError("register 未返回 resource_id")

    out = {
        "uri": store_uri, "identifier": identifier, "filename": img.get("filename", ""),
        "mime_type": img.get("mime_type", "image/png"),
        "width": img.get("width", 0), "height": img.get("height", 0),
    }
    out["attachment"] = _attachment(out)
    return out


def upload_images(cfg, acct, chat_url, inputs):
    out = []
    for img in inputs:
        out.append(upload_image(cfg, acct, chat_url, img))
    return out
