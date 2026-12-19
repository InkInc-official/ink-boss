"""X11 上で Electron 補助エンジンのウィンドウの WM_CLASS を "ink-boss" に揃える。

Electron(Chromium) は X11 のウィンドウクラスを実行ファイル名由来の
"electron" に固定し、起動オプション(--class / --name 等)や
app.setName() では変えられない（実機で確認済み）。画面時間アプリ
(ZTally 等) はクラス名でアプリを区別するため、補助ウィンドウが
「Electron」という別アプリとして数えられてしまう。

そこで、補助エンジンのプロセスが持つウィンドウのうち、クラスが
"electron" のままのものを、ウィンドウ作成後に外から書き換える。
追加パッケージは不要（libX11 を ctypes で呼ぶだけ）。
Linux 以外・X11 に繋がらない環境では何もしない。
環境変数 INK_BOSS_NO_CLASS_FIX=1 で無効化できる。
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys
import threading
import time
from typing import Callable

NEW_CLASS = b"ink-boss\0ink-boss\0"
OLD_CLASS = b"electron\0electron\0"

_XA_CARDINAL = 6
_XA_STRING = 31
_MAX_DEPTH = 4  # ルート → WMのフレーム → クライアント … を余裕を持って辿る

_x = None
_handler_ref = None


def _load():
    global _x, _handler_ref
    if _x is not None:
        return _x
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    x = ctypes.CDLL(name)
    vp, ul, ci = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int
    x.XOpenDisplay.restype = vp
    x.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x.XCloseDisplay.argtypes = [vp]
    x.XDefaultRootWindow.restype = ul
    x.XDefaultRootWindow.argtypes = [vp]
    x.XInternAtom.restype = ul
    x.XInternAtom.argtypes = [vp, ctypes.c_char_p, ci]
    x.XQueryTree.restype = ci
    x.XQueryTree.argtypes = [
        vp, ul, ctypes.POINTER(ul), ctypes.POINTER(ul),
        ctypes.POINTER(ctypes.POINTER(ul)), ctypes.POINTER(ctypes.c_uint),
    ]
    x.XGetWindowProperty.restype = ci
    x.XGetWindowProperty.argtypes = [
        vp, ul, ul, ctypes.c_long, ctypes.c_long, ci, ul,
        ctypes.POINTER(ul), ctypes.POINTER(ci), ctypes.POINTER(ul),
        ctypes.POINTER(ul), ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
    ]
    x.XChangeProperty.argtypes = [vp, ul, ul, ul, ci, ci, ctypes.c_char_p, ci]
    x.XFree.argtypes = [vp]
    x.XFlush.argtypes = [vp]
    x.XSync.argtypes = [vp, ci]
    # 消えたウィンドウへのアクセスで BadWindow が出ても、Xlib の既定動作
    # （プロセスごと exit）にならないよう、エラーを握りつぶす。
    errtype = ctypes.CFUNCTYPE(ci, vp, vp)
    _handler_ref = errtype(lambda _d, _e: 0)
    x.XSetErrorHandler.argtypes = [errtype]
    x.XSetErrorHandler(_handler_ref)
    _x = x
    return x


def _get_prop(x, d, win, atom, req_type, length):
    """プロパティの生バイト列と format を返す。無ければ (None, 0)。"""
    actual_type = ctypes.c_ulong()
    fmt = ctypes.c_int()
    nitems = ctypes.c_ulong()
    after = ctypes.c_ulong()
    data = ctypes.POINTER(ctypes.c_ubyte)()
    rc = x.XGetWindowProperty(
        d, win, atom, 0, length, 0, req_type,
        ctypes.byref(actual_type), ctypes.byref(fmt), ctypes.byref(nitems),
        ctypes.byref(after), ctypes.byref(data),
    )
    if rc != 0 or not data or nitems.value == 0:
        if data:
            x.XFree(data)
        return None, 0
    try:
        if fmt.value == 32:
            vals = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))
            return [vals[i] for i in range(nitems.value)], 32
        if fmt.value == 8:
            return ctypes.string_at(data, nitems.value), 8
        return None, 0
    finally:
        x.XFree(data)


def _windows(x, d, root, depth=_MAX_DEPTH):
    if depth <= 0:
        return
    r, p = ctypes.c_ulong(), ctypes.c_ulong()
    kids = ctypes.POINTER(ctypes.c_ulong)()
    n = ctypes.c_uint()
    if not x.XQueryTree(d, root, ctypes.byref(r), ctypes.byref(p), ctypes.byref(kids), ctypes.byref(n)):
        return
    try:
        children = [kids[i] for i in range(n.value)] if kids else []
    finally:
        if kids:
            x.XFree(kids)
    for w in children:
        yield w
        yield from _windows(x, d, w, depth - 1)


def retag_once(d, pids: set[int]) -> int:
    """pids のプロセスが持つ、クラスが electron のままのウィンドウを書き換える。
    書き換えた数を返す。"""
    x = _load()
    root = x.XDefaultRootWindow(d)
    a_class = x.XInternAtom(d, b"WM_CLASS", 0)
    a_pid = x.XInternAtom(d, b"_NET_WM_PID", 0)
    changed = 0
    for w in _windows(x, d, root):
        cls, f = _get_prop(x, d, w, a_class, _XA_STRING, 64)
        if f != 8 or cls != OLD_CLASS:
            continue
        pv, f = _get_prop(x, d, w, a_pid, _XA_CARDINAL, 1)
        if f != 32 or not pv or pv[0] not in pids:
            continue
        x.XChangeProperty(d, w, a_class, _XA_STRING, 8, 0, NEW_CLASS, len(NEW_CLASS))
        changed += 1
    if changed:
        x.XFlush(d)
    x.XSync(d, 0)
    return changed


def run(pid_getter: Callable[[], int | None], interval: float = 2.0) -> None:
    """pid_getter が None を返す（エンジン終了）まで、interval 秒ごとに書き換える。
    X11 に繋がらない・ライブラリが無い場合は静かに終了する。"""
    if not sys.platform.startswith("linux"):
        return
    if os.environ.get("INK_BOSS_NO_CLASS_FIX") == "1":
        return
    if not os.environ.get("DISPLAY"):
        return
    try:
        x = _load()
        d = x.XOpenDisplay(None)
    except Exception as e:
        print(f"[x11class] unavailable: {e}", flush=True)
        return
    if not d:
        return
    try:
        while True:
            pid = pid_getter()
            if pid is None:
                break
            try:
                retag_once(d, {pid})
            except Exception as e:
                print(f"[x11class] retag error: {e}", flush=True)
            time.sleep(interval)
    finally:
        try:
            x.XCloseDisplay(d)
        except Exception:
            pass


def start(pid_getter: Callable[[], int | None], interval: float = 2.0) -> threading.Thread:
    t = threading.Thread(target=run, args=(pid_getter, interval), daemon=True, name="x11class")
    t.start()
    return t
