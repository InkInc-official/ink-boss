"""前面のサービスの URL とタイトルを、画面時間アプリ ZTally に知らせる（任意機能）。

ZTally は、ブラウザ拡張から「いま開いているタブ」の報告を
127.0.0.1:47631 で受け取り、サイト別の時間を数える。Ink Boss も
ブラウザの一種として数えてもらうため、前面のサービスを同じ形式で報告する。

- X11（Linux）専用。前面の窓が Ink Boss 本体（Qt）か Electron 補助エンジンの
  ときだけ、約3秒ごとに送る。ほかのアプリが前面なら何も送らない。
- 送り先は自分のPC内（127.0.0.1）だけ。ZTally が無ければ送信に失敗して
  静かに間隔を空けるだけで、動作に影響しない。
- 環境変数 INK_BOSS_NO_ZTALLY=1 で無効化できる。
- 窓の題名は、ZTally が前面の窓から読む題名と同じ文字列を送る
  （ZTally は題名の先頭一致で報告と窓を結びつけるため）。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from typing import Callable

PORT = 47631
URL = f"http://127.0.0.1:{PORT}/v1/tab"
INTERVAL = 3.0
BACKOFF = 30.0

_XA_CARDINAL = 6
_XA_WINDOW = 33
_XA_STRING = 31


def build_report(
    title: str | None,
    pid: int | None,
    own_pid: int,
    electron_pid: int | None,
    service: dict | None,
    qt_url: str | None,
) -> dict | None:
    """前面の窓の情報から、ZTally へ送る報告を作る。送らないときは None。"""
    if not title or pid is None or not service:
        return None
    if pid == own_pid:
        # Qt 側。本体の題名は表示中のサービスがあるときだけ「Ink Boss - 名前」。
        if not title.startswith("Ink Boss - "):
            return None
        url = qt_url or service.get("url") or ""
    elif electron_pid is not None and pid == electron_pid:
        url = service.get("url") or ""
    else:
        return None
    if not url.startswith(("http://", "https://")):
        return None
    return {
        "url": url,
        "title": title,
        "browser": "chromium",
        "audible": False,
        "incognito": False,
        "audibleTabs": [],
    }


def _post(report: dict) -> bool:
    req = urllib.request.Request(
        URL,
        data=json.dumps(report).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-ZTally": "1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=1.5) as r:
            r.read()
        return True
    except Exception:
        return False


def _active_window_info(x, d):
    """前面の窓の (題名, pid)。取れなければ (None, None)。"""
    import x11class

    root = x.XDefaultRootWindow(d)
    a_active = x.XInternAtom(d, b"_NET_ACTIVE_WINDOW", 0)
    v, f = x11class._get_prop(x, d, root, a_active, _XA_WINDOW, 1)
    if f != 32 or not v or not v[0]:
        return None, None
    w = v[0]
    a_pid = x.XInternAtom(d, b"_NET_WM_PID", 0)
    pv, pf = x11class._get_prop(x, d, w, a_pid, _XA_CARDINAL, 1)
    pid = pv[0] if pf == 32 and pv else None
    a_name = x.XInternAtom(d, b"_NET_WM_NAME", 0)
    a_utf8 = x.XInternAtom(d, b"UTF8_STRING", 0)
    raw, rf = x11class._get_prop(x, d, w, a_name, a_utf8, 256)
    if rf != 8 or not raw:
        a_wm = x.XInternAtom(d, b"WM_NAME", 0)
        raw, rf = x11class._get_prop(x, d, w, a_wm, _XA_STRING, 256)
    title = raw.decode("utf-8", "replace") if rf == 8 and raw else None
    return title, pid


def run(
    get_service: Callable[[], tuple[dict | None, str | None]],
    get_electron_pid: Callable[[], int | None],
    interval: float = INTERVAL,
) -> None:
    if not sys.platform.startswith("linux"):
        return
    if os.environ.get("INK_BOSS_NO_ZTALLY") == "1":
        return
    if not os.environ.get("DISPLAY"):
        return
    try:
        import x11class

        x = x11class._load()
        d = x.XOpenDisplay(None)
    except Exception as e:
        print(f"[ztally_report] unavailable: {e}", flush=True)
        return
    if not d:
        return
    own = os.getpid()
    while True:
        wait = interval
        try:
            title, pid = _active_window_info(x, d)
            service, qt_url = get_service()
            rep = build_report(title, pid, own, get_electron_pid(), service, qt_url)
            if rep is not None and not _post(rep):
                wait = BACKOFF  # ZTally が動いていない。しばらく送らない
        except Exception as e:
            print(f"[ztally_report] error: {e}", flush=True)
            wait = BACKOFF
        time.sleep(wait)


def start(get_service, get_electron_pid) -> threading.Thread:
    t = threading.Thread(target=run, args=(get_service, get_electron_pid), daemon=True, name="ztally_report")
    t.start()
    return t
