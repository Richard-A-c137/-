#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数字衣橱 × PixPin 本地桥
------------------------
用途：让浏览器里的衣橱页面能一键调起 PixPin 截图 + OCR，并把识别文字回传给页面。

原理：
  1. 页面点「PixPin 截图识别」→ 请求本服务 /ocr
  2. 本服务调用 PixPin 命令行脚本 pixpin.screenShotAndCopyOcr()（截图后识别并把文字复制到剪贴板）
  3. 本服务轮询 Windows 剪贴板，等到新文字出现后返回给页面

说明：
  - 仅监听 127.0.0.1，不对外网开放；只读写剪贴板，不落盘、不上传。
  - PixPin 命令行不回传识别结果，因此只能通过剪贴板中转（官方文档明确说明）。
  - 依赖：纯 Python 标准库 + Windows API（ctypes），无需安装任何第三方包。

用法：
  python pixpin_bridge.py            # 启动并自动打开页面
  python pixpin_bridge.py --no-open  # 只启动服务
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = 17650
DEFAULT_TIMEOUT = 40.0         # 等待用户框选 + OCR 的最长秒数
POLL = 0.25
NO_TEXT_GRACE = 6.0            # 剪贴板动过但没有文字时，再等多久就判定 no_text
STALE_GRACE = 5.0              # 陈旧锁判定冗余量（超过 timeout+该值即抢占）

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE_CANDIDATES = ["wardrobe-v6.html", "我的数字衣橱.html", "index.html"]

# ---------- PixPin 定位 ----------
PIXPIN_CANDIDATES = [
    r"D:\apps\win11_maxxing\PixPin\PixPin.exe",
    r"C:\Program Files\PixPin\PixPin.exe",
    r"C:\Program Files (x86)\PixPin\PixPin.exe",
]
OCR_SCRIPT = "pixpin.screenShotAndCopyOcr();"


def find_pixpin():
    for p in PIXPIN_CANDIDATES:
        if os.path.isfile(p):
            return p
    env = os.environ.get("PIXPIN_PATH", "").strip()
    if env and os.path.isfile(env):
        return env
    return ""


# ---------- 剪贴板 ----------
CF_UNICODETEXT = 13
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wt.BOOL
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wt.DWORD
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalUnlock.restype = wt.BOOL


def clip_seq():
    return int(user32.GetClipboardSequenceNumber())


def read_clipboard_text():
    for _ in range(12):
        if user32.OpenClipboard(None):
            try:
                h = user32.GetClipboardData(CF_UNICODETEXT)
                if not h:
                    return ""
                ptr = kernel32.GlobalLock(h)
                if not ptr:
                    return ""
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(h)
            finally:
                user32.CloseClipboard()
        time.sleep(0.05)
    return ""


# ---------- 核心动作 ----------
_ocr_lock = threading.Lock()   # 同一时间只允许一次截图识别
_ocr_state = {"token": "", "started": 0.0}   # 当前在途任务（含抢占者）的 token 与开始时刻
_ocr_lock_holder = ""          # 真正持有 _ocr_lock 的 token，用于"只释放自己的锁"
_ocr_cancel = {}               # token -> threading.Event，在途任务的取消信号
_ocr_guard = threading.Lock()  # 保护 _ocr_state / _ocr_lock_holder / _ocr_cancel


def _register_cancel(token):
    ev = threading.Event()
    with _ocr_guard:
        _ocr_cancel[token] = ev
    return ev


def _unregister_cancel(token):
    with _ocr_guard:
        _ocr_cancel.pop(token, None)


def _cancel_one(token):
    """给指定 token 的在途任务发取消信号；返回是否命中。"""
    if not token:
        return False
    with _ocr_guard:
        ev = _ocr_cancel.get(token)
    if ev is None:
        return False
    ev.set()
    return True


def _cancel_all():
    """给所有在途任务发取消信号；返回被通知的任务数。"""
    with _ocr_guard:
        events = list(_ocr_cancel.values())
    for ev in events:
        ev.set()
    return len(events)


def trigger_pixpin_ocr():
    exe = find_pixpin()
    if not exe:
        return False, "未找到 PixPin.exe，可在环境变量 PIXPIN_PATH 中指定路径"
    try:
        subprocess.Popen([exe, "-r", OCR_SCRIPT],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, ""
    except Exception as e:                                    # noqa: BLE001
        return False, "调用 PixPin 失败：%s" % e


def wait_clipboard(seq0, text0, timeout, ev=None):
    """等到剪贴板出现新的非空文字；返回 (ok, text, err)。

    err 取值：cancelled（收到取消信号）/ no_text（剪贴板动过但始终没有文字）/
    timeout（等满了仍无动静）。
    """
    deadline = time.time() + timeout
    base = (text0 or "").strip()
    saw_change = False
    change_at = 0.0
    while time.time() < deadline:
        if ev is not None and ev.is_set():
            return False, "", "cancelled"
        time.sleep(POLL)
        try:
            seq = clip_seq()
            t = read_clipboard_text().strip()
        except Exception:                      # noqa: BLE001 读剪贴板偶发失败不终止等待
            continue
        if t:
            if seq != seq0 or t != base:
                return True, t, ""
            continue
        # 剪贴板序列号变了却没有文本（例如复制的是图片），记下"动过"的痕迹
        if not saw_change and seq != seq0:
            saw_change = True
            change_at = time.time()
        if saw_change and (time.time() - change_at) >= NO_TEXT_GRACE:
            return False, "", "no_text"
    return False, "", "timeout"


def do_ocr(timeout=DEFAULT_TIMEOUT, dry_run=False, token=""):
    global _ocr_lock_holder
    started = time.time()
    token = (token or "").strip() or uuid.uuid4().hex[:12]

    acquired = _ocr_lock.acquire(blocking=False)
    if not acquired:
        with _ocr_guard:
            hold_token = _ocr_state.get("token", "")
            hold_started = float(_ocr_state.get("started", 0.0) or 0.0)
        age = (time.time() - hold_started) if hold_started else 0.0
        if hold_started and age > (timeout + STALE_GRACE):
            # 陈旧锁：旧任务早已超期（多为前端放弃、后端仍在死等），抢占继续执行
            sys.stdout.write(
                "[%s] warn: 陈旧锁，token=%s 已占用 %.1fs > %.1fs，本次请求抢占执行\n"
                % (time.strftime("%H:%M:%S"), hold_token or "-", age, timeout + STALE_GRACE))
            _cancel_one(hold_token)      # 顺手让残留任务尽快退出
        else:
            return 409, {"ok": False, "error": "busy",
                         "message": "上一次识别还没结束",
                         "elapsed": 0.0, "token": token}

    ev = _register_cancel(token)
    with _ocr_guard:
        if acquired:
            _ocr_lock_holder = token
        _ocr_state["token"] = token
        _ocr_state["started"] = started
    try:
        seq0 = clip_seq()
        text0 = read_clipboard_text()
        if not dry_run:
            ok, err = trigger_pixpin_ocr()
            if not ok:
                return 500, {"ok": False, "error": "pixpin_not_found", "message": err,
                             "elapsed": round(time.time() - started, 1), "token": token}
        ok, text, err = wait_clipboard(seq0, text0, timeout, ev)
        elapsed = round(time.time() - started, 1)
        if not ok:
            if err == "cancelled":
                msg = "已取消本次识别"
            elif err == "no_text":
                msg = "剪贴板有更新但拿不到文字（已框选但未识别出文字，请重拍或改用 Ctrl+1 复制文字）"
            else:
                msg = "没有从剪贴板拿到新文字（可能是未框选、取消截图，或识别窗口未点「复制文本」）"
            return 200, {"ok": False, "error": err, "message": msg,
                         "elapsed": elapsed, "token": token}
        return 200, {"ok": True, "text": text, "chars": len(text),
                     "elapsed": elapsed, "token": token}
    finally:
        _unregister_cancel(token)
        with _ocr_guard:
            if _ocr_state.get("token") == token:
                _ocr_state["token"] = ""
                _ocr_state["started"] = 0.0
            # 只释放属于自己的锁：旧任务不得解掉新任务（或抢占者之后的任务）的锁
            owns = (_ocr_lock_holder == token)
            if owns:
                _ocr_lock_holder = ""
        if owns:
            try:
                _ocr_lock.release()
            except RuntimeError:
                pass



# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "WardrobePixPinBridge/1.0"

    def log_message(self, fmt, *args):      # 精简日志
        sys.stdout.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/ping":
            exe = find_pixpin()
            self._json(200, {
                "ok": True,
                "service": "wardrobe-pixpin-bridge",
                "pixpin": os.path.basename(exe) if exe else "",
                "pixpinExe": exe,
                "pixpinFound": bool(exe),
            })
            return

        if path == "/cancel":
            token = qs.get("token", [""])[0].strip()
            if token:
                hit = _cancel_one(token)
                self._json(200, {"ok": True, "cancelled": True,
                                 "hit": hit, "token": token})
            else:
                cnt = _cancel_all()
                self._json(200, {"ok": True, "cancelled": "all", "pending": cnt})
            return

        if path == "/ocr":
            try:
                timeout = float(qs.get("timeout", [DEFAULT_TIMEOUT])[0])
            except ValueError:
                timeout = DEFAULT_TIMEOUT
            timeout = max(5.0, min(timeout, 60.0))
            dry = qs.get("dry", ["0"])[0] in ("1", "true", "yes")
            token = qs.get("token", [""])[0].strip()
            code, obj = do_ocr(timeout=timeout, dry_run=dry, token=token)
            self._json(code, obj)
            return

        if path == "/clipboard":
            self._json(200, {"ok": True, "text": read_clipboard_text()})
            return

        if path in ("/", "/index.html") or path.lower().endswith(".html"):
            page = self._find_page(path)
            if page:
                with open(page, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            else:
                self._send(404, "页面文件未找到，请把本脚本与 wardrobe-v6.html 放在同一目录。",
                           "text/plain; charset=utf-8")
            return

        self._send(404, "not found", "text/plain; charset=utf-8")

    def _find_page(self, path):
        if path not in ("/", "/index.html"):
            name = os.path.basename(path)
            cand = os.path.join(HERE, name)
            if os.path.isfile(cand):
                return cand
        for name in PAGE_CANDIDATES:
            cand = os.path.join(HERE, name)
            if os.path.isfile(cand):
                return cand
        return ""


def main():
    no_open = "--no-open" in sys.argv
    exe = find_pixpin()
    print("=" * 56)
    print(" 数字衣橱 × PixPin 本地桥")
    print(" 地址 : http://%s:%d/" % (HOST, PORT))
    print(" PixPin: %s" % (exe or "未找到（请设置环境变量 PIXPIN_PATH）"))
    print(" 说明 : 仅监听本机回环地址，只读写剪贴板，不上传任何内容")
    print("=" * 56)

    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    if not no_open:
        threading.Timer(1.0, lambda: webbrowser.open("http://%s:%d/" % (HOST, PORT))).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    try:
        main()
    except OSError as e:
        print("启动失败：%s（端口 %d 可能已被另一个桥占用）" % (e, PORT))
        input("按回车退出…")
