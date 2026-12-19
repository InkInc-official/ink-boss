"""x11class のテスト。X11(DISPLAY)が無い環境ではスキップする。
xvfb-run python3 -m pytest tests/test_x11class.py で実行できる。"""
import ctypes
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

pytestmark = pytest.mark.skipif(not os.environ.get("DISPLAY"), reason="needs X11")


def _make_window(x, d, cls: bytes, pid: int) -> int:
    root = x.XDefaultRootWindow(d)
    x.XCreateSimpleWindow.restype = ctypes.c_ulong
    x.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int] + [ctypes.c_uint] * 3 + [ctypes.c_ulong] * 2
    w = x.XCreateSimpleWindow(d, root, 0, 0, 50, 50, 0, 0, 0)
    x.XInternAtom.restype = ctypes.c_ulong
    a_class = x.XInternAtom(d, b"WM_CLASS", 0)
    a_pid = x.XInternAtom(d, b"_NET_WM_PID", 0)
    x.XChangeProperty(d, w, a_class, 31, 8, 0, cls, len(cls))
    buf = ctypes.c_ulong(pid)
    x.XChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    x.XChangeProperty(d, w, a_pid, 6, 32, 0, ctypes.byref(buf), 1)
    x.XSync(d, 0)
    return w


def _read_class(x11class, x, d, w):
    a_class = x.XInternAtom(d, b"WM_CLASS", 0)
    v, _ = x11class._get_prop(x, d, w, a_class, 31, 64)
    return v


def test_retag_only_matching_pid_and_class():
    import x11class
    x = x11class._load()
    d = x.XOpenDisplay(None)
    assert d
    me = os.getpid()
    w_mine = _make_window(x, d, b"electron\0electron\0", me)
    w_other_pid = _make_window(x, d, b"electron\0electron\0", me + 12345)
    w_other_cls = _make_window(x, d, b"firefox\0Firefox\0", me)

    assert x11class.retag_once(d, {me}) == 1
    assert _read_class(x11class, x, d, w_mine) == x11class.NEW_CLASS
    assert _read_class(x11class, x, d, w_other_pid) == b"electron\0electron\0"
    assert _read_class(x11class, x, d, w_other_cls) == b"firefox\0Firefox\0"
    # 2回目は書き換え済みなので0件
    assert x11class.retag_once(d, {me}) == 0
    x.XCloseDisplay(d)


def test_run_exits_when_pid_gone_and_survives_no_display(monkeypatch):
    import x11class
    calls = {"n": 0}

    def getter():
        calls["n"] += 1
        return os.getpid() if calls["n"] < 3 else None

    x11class.run(getter, interval=0.01)
    assert calls["n"] == 3
    monkeypatch.delenv("DISPLAY")
    x11class.run(lambda: 1, interval=0.01)  # DISPLAY無しなら即return
