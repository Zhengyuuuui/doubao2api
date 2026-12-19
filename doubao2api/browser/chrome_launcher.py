# -*- coding: utf-8 -*-
"""用本机 Chrome 的调试端口当浏览器后端（默认 9366）。

优先复用已经在跑的 Chrome：只要 ``http://127.0.0.1:<port>/json/version`` 有响应
就直接连，不下载、不启动任何额外内核。端口没人监听时，才用本机已安装的
Chrome/Chromium 以 ``--remote-debugging-port`` 拉起一个新实例。
"""
import os
import shutil
import subprocess
import time
import urllib.request
from urllib.parse import urlsplit

DEFAULT_CDP_URL = "http://127.0.0.1:9366"

_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def chrome_binary() -> str:
    """返回本机 Chrome/Chromium 可执行文件路径，找不到返回空串。"""
    env = os.environ.get("DOUBAO_CHROME_BIN", "").strip()
    if env and os.path.exists(env):
        return env
    for path in _CANDIDATES:
        if os.path.exists(path):
            return path
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def cdp_alive(cdp_url: str, timeout: float = 2.0) -> bool:
    """调试端口是否可连（有 /json/version 且 HTTP 200）。"""
    base = (cdp_url or "").rstrip("/")
    if not base:
        return False
    try:
        with urllib.request.urlopen(base + "/json/version", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def ensure_chrome(cdp_url: str, profile_dir: str, wait: float = 25.0):
    """确保调试端口可用。返回 (ok, 说明)。

    - 端口已在监听：直接复用，不动用户现有 Chrome；
    - 端口空闲：用本机 Chrome 以调试模式拉起（独立 profile，不影响日常浏览器）。
    """
    if cdp_alive(cdp_url):
        return True, "already-running"

    binary = chrome_binary()
    if not binary:
        return False, "没找到 Chrome/Chromium，可设置 DOUBAO_CHROME_BIN 指向可执行文件"

    port = urlsplit(cdp_url).port or 9366
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except OSError as exc:
        return False, "profile 目录不可用: %s" % exc

    args = [
        binary,
        "--remote-debugging-port=%d" % port,
        "--user-data-dir=%s" % profile_dir,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "https://www.doubao.com/",
    ]
    try:
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception as exc:
        return False, "启动 Chrome 失败: %s" % exc

    deadline = time.time() + max(5.0, wait)
    while time.time() < deadline:
        if cdp_alive(cdp_url):
            return True, "launched"
        time.sleep(0.5)
    return False, "Chrome 已拉起，但调试端口 %d 没响应（可能被现有 Chrome 实例接管）" % port
