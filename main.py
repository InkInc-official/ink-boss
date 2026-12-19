"""
main.py - エントリーポイント
Ink Boss / Ink Inc.

起動コマンド:
    cd ~/InkTools/ink-boss
    pkill -f vite; fuser -k 5173/tcp 5174/tcp 2>/dev/null; sleep 1
    npm run dev --prefix frontend &
    sleep 4
    python3 main.py
"""

import os
import sys

def _setup_stdio() -> None:
    """標準出力・標準エラーを、日本語（cp932にない文字を含む）でも落ちないようにする。

    ・exe（PyInstaller）で起動したWindows版: コンソールが無いため、ログを
      %APPDATA%\\ink-boss\\ink-boss.log へUTF-8で書く（不具合調査用）。
      以前は終了時の print に含まれる「—」がcp932で書けず、終了時にエラー
      ダイアログが出ていた。
    ・それ以外: 文字が書けなくても落ちないよう errors="replace" にする。"""
    try:
        if getattr(sys, "frozen", False) and sys.platform == "win32":
            from platform_paths import config_dir
            d = config_dir()
            d.mkdir(parents=True, exist_ok=True)
            lp = d / "ink-boss.log"
            if lp.exists() and lp.stat().st_size > 5 * 1024 * 1024:
                lp.replace(d / "ink-boss.log.old")
            f = open(lp, "a", encoding="utf-8", errors="replace", buffering=1)
            sys.stdout = f
            sys.stderr = f
            import time as _time
            print(f"\n===== Ink Boss 起動 {_time.strftime('%Y-%m-%d %H:%M:%S')} =====", flush=True)
        else:
            for _s in (sys.stdout, sys.stderr):
                if _s is not None and hasattr(_s, "reconfigure"):
                    _s.reconfigure(errors="replace")
    except Exception:
        pass


_setup_stdio()

# QtPy(pywebview)がPyQt6ではなくPySide6を選ぶように固定（両方入っていても衝突しない）
os.environ.setdefault("QT_API", "pyside6")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# IME設定：すべてのimport・QApplication生成より前に必須
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
from ime import setup_ime, log_ime_env, dump_ime_debug_info
_ime_backend = setup_ime()
print(f"[IME] backend={_ime_backend}", flush=True)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Chromiumフラグ（QApplication生成前に追加）
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
_chromium_flags = (
    ["--ozone-platform-hint=auto", "--enable-features=UseOzonePlatform"]
    if sys.platform.startswith("linux") else []  # ozoneはLinux(X11/Wayland)専用
)
for _flag in _chromium_flags:
    if _flag not in sys.argv:
        sys.argv.append(_flag)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Qt / pywebview
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
import webview
import json # ここを追加
from pathlib import Path
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QIcon
from PySide6.QtCore import Qt, QTimer

from config import load_config, save_config
from bridge import ViewBridge, install_dialog_raiser
from api    import InkBossAPI
from window import on_shown, get_rect, get_screen_rect
from electron_bridge import ElectronEngine
from updater import check_update, download_and_install, CURRENT_VERSION
import winctl

# QApplication
log_ime_env("Qt本体（QApplication生成直前。QtWebEngineProcessもこの環境を継承）")
qt_app = QApplication.instance() or QApplication(sys.argv)
install_dialog_raiser(qt_app)
icon_path = Path(__file__).parent / "frontend" / "public" / "icon.png"
if icon_path.exists():
    qt_app.setWindowIcon(QIcon(str(icon_path)))

# 設定・ブリッジ
config = load_config()
print(f"[main] Config loaded after load_config(): {json.dumps(config, ensure_ascii=False)}", flush=True)
bridge = ViewBridge(qt_app, config)

# 第15章: Electron 常駐ヘルパー（失敗しても Qt のみで継続）
electron_engine = ElectronEngine()
bridge.electron = electron_engine
# Electron側ページ内右クリック「Ink Bossに追加」→ main.js の
# stdoutマーカー行(INK_ELECTRON_ADD_SERVICE)→electron_bridgeの
# バックグラウンドスレッド→Signal経由でQtメインスレッドへ。
electron_engine.on_add_service_requested = lambda url: bridge.electron_add_service_signal.emit(url)
# 【デバッグ専用・調査完了後に削除】IME(fcitx5)不具合の切り分け用。GUI操作を
# 一切行わない（dbus-send呼び出し+ファイル書き込みのみ）ため、Qtメインスレッド
# への切り替え（Signal経由）は不要で、stdout読み取りスレッドから直接呼ぶ。
electron_engine.on_ime_debug_requested = dump_ime_debug_info

# キーボードショートカット（Qtのキー入力 + Electronから転送されたキー入力）
from shortcuts import ShortcutController
from bridge import js_eval as _js_eval
_shortcuts = ShortcutController(
    qt_app,
    js_eval_fn=_js_eval,
    open_settings_fn=lambda: bridge.settings_signal.emit(),
    on_chord_changed=electron_engine.set_chord,
)
_shortcuts.attach_when_ready(lambda: bridge.container)
_shortcuts.extra_actions["quick-switch"] = lambda: bridge.quick_switch_signal.emit()
electron_engine.on_key_requested = lambda code, flags: _shortcuts.electron_key_signal.emit(code, flags)

# Aide幅（set_aide_widthで更新される）
_aide_width = 0

def _get_aide_width() -> int:
    return _aide_width

def _set_aide_width(val: int) -> None:
    global _aide_width
    _aide_width = val


# アクティブ窓の取得・自プロセス窓IDの収集・子孫PID探索は winctl に集約した
# （旧 _get_active_window_id / _descendant_pids / _get_own_window_ids。
# 判定の考え方は winctl のdocstring参照）。


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# ロック画面（ライセンス未認証時）
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
_upd_refs: list = []  # 更新ダイアログの信号オブジェクトをGCされないよう保持


def _check_and_show_update() -> None:
    """アップデートがあればダイアログを表示する"""
    from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QProgressBar
    from PySide6.QtCore import Qt, QThread, Signal, QObject, QTimer

    # バックグラウンドでチェック
    import threading
    result = {}

    def _check():
        result.update(check_update())

    t = threading.Thread(target=_check, daemon=True)
    t.start()
    t.join(timeout=10)  # 最大10秒待つ

    if not result.get("available"):
        return

    latest  = result["latest_version"]
    dl_url  = result["download_url"]
    notes   = result["release_notes"] or "詳細はGitHubをご確認ください。"

    dialog = QDialog()
    dialog.setWindowTitle("Ink Boss アップデート")
    dialog.setMinimumWidth(420)
    dialog.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
    dialog.setStyleSheet("""
        QDialog { background-color: #080810; border: 1px solid rgba(255,255,255,0.1); border-radius: 16px; }
        QLabel  { color: white; border: none; background: transparent; }
        QPushButton#updateBtn {
            background: rgba(100,200,255,0.12); border: 1px solid rgba(100,200,255,0.3);
            border-radius: 10px; padding: 12px; color: rgba(100,200,255,0.9);
            font-size: 14px; font-weight: bold;
        }
        QPushButton#updateBtn:hover { background: rgba(100,200,255,0.2); }
        QPushButton#skipBtn {
            background: transparent; border: 1px solid rgba(255,255,255,0.1);
            border-radius: 10px; padding: 12px; color: rgba(255,255,255,0.35); font-size: 13px;
        }
        QPushButton#skipBtn:hover { color: rgba(255,255,255,0.6); }
        QProgressBar {
            background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
            border-radius: 6px; height: 8px; text-align: center;
        }
        QProgressBar::chunk { background: rgba(100,200,255,0.6); border-radius: 6px; }
    """)
    root = QVBoxLayout(dialog)
    root.setContentsMargins(40, 36, 40, 36)
    root.setSpacing(0)

    title = QLabel("🎉  アップデートがあります")
    title.setStyleSheet("font-size: 16px; font-weight: bold;")
    title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    root.addWidget(title)
    root.addSpacing(10)

    ver_label = QLabel(f"v{CURRENT_VERSION}  →  v{latest}")
    ver_label.setStyleSheet("color: rgba(255,255,255,0.45); font-size: 13px; font-family: monospace;")
    ver_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    root.addWidget(ver_label)
    root.addSpacing(16)

    notes_label = QLabel(notes[:200] + ("..." if len(notes) > 200 else ""))
    notes_label.setStyleSheet(
        "color: rgba(255,255,255,0.4); font-size: 12px;"
        "background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.07);"
        "border-radius: 8px; padding: 10px 12px;"
    )
    notes_label.setWordWrap(True)
    root.addWidget(notes_label)
    root.addSpacing(20)

    progress = QProgressBar()
    progress.setVisible(False)
    progress.setFixedHeight(8)
    root.addWidget(progress)

    status_label = QLabel("")
    status_label.setStyleSheet("color: rgba(255,255,255,0.4); font-size: 12px;")
    status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    root.addWidget(status_label)
    root.addSpacing(16)

    btn_row = QHBoxLayout()
    skip_btn   = QPushButton("後で")
    update_btn = QPushButton("今すぐ更新")
    skip_btn.setObjectName("skipBtn")
    update_btn.setObjectName("updateBtn")
    btn_row.addWidget(skip_btn)
    btn_row.addWidget(update_btn)
    root.addLayout(btn_row)

    skip_btn.clicked.connect(dialog.reject)

    # 画面右上の「✕」。更新中でもいつでも閉じられる（閉じても本体は旧版のまま起動する）。
    close_btn = QPushButton("✕")
    close_btn.setObjectName("closeBtn")
    close_btn.setFixedSize(28, 28)
    close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    close_btn.setStyleSheet(
        "QPushButton#closeBtn{background:transparent;border:none;color:rgba(255,255,255,0.4);font-size:15px;}"
        "QPushButton#closeBtn:hover{color:rgba(255,255,255,0.9);}"
    )
    close_btn.clicked.connect(dialog.reject)
    _hdr = QHBoxLayout()
    _hdr.setContentsMargins(0, 0, 0, 0)
    _hdr.addStretch()
    _hdr.addWidget(close_btn)
    root.insertLayout(0, _hdr)

    # ダイアログの更新はすべてGUIスレッドで行う（ワーカースレッドからは信号で依頼する）
    class _UpdSignals(QObject):
        status = Signal(str)
        progress = Signal(int)
        busy = Signal()
        finished = Signal(str, str)  # kind, message

    sig = _UpdSignals()
    _upd_refs.append(sig)
    state = {"closed": False}
    dialog.finished.connect(lambda *_: state.__setitem__("closed", True))

    def _on_status(msg):
        if not state["closed"]:
            status_label.setText(msg)

    def _on_progress(pct):
        if not state["closed"]:
            progress.setRange(0, 100)
            progress.setValue(pct)

    def _on_busy():
        if not state["closed"]:
            progress.setRange(0, 0)  # 動き続けるバー（インストール中）

    def _relaunch_and_exit():
        import subprocess as _sp
        from sysenv import get_clean_subprocess_env
        try:
            _sp.Popen([sys.executable], start_new_session=True, env=get_clean_subprocess_env())
            os._exit(0)
        except Exception as _e:
            print(f"[Updater] 自動再起動に失敗: {_e}", flush=True)
            status_label.setText("✅ インストール完了。✕を押してから、Ink Bossを起動し直してください。")
            QTimer.singleShot(4000, dialog.accept)

    def _on_finished(kind, message):
        if state["closed"]:
            # 画面を閉じた後に終わった。起動中の本体は止めず、次回起動から新版になる
            print(f"[Updater] 更新処理が終了しました ({kind})", flush=True)
            return
        progress.setRange(0, 100)
        if kind == "win":
            progress.setValue(100)
            status_label.setText("✅ 更新を開始します。自動で再起動します...")
            QTimer.singleShot(2000, lambda: os._exit(0))
        elif kind == "ok":
            progress.setValue(100)
            if getattr(sys, "frozen", False):
                status_label.setText("✅ インストール完了。自動で再起動します...")
                QTimer.singleShot(1500, _relaunch_and_exit)
            else:
                status_label.setText("✅ インストール完了。自動で閉じます。起動し直してください。")
                QTimer.singleShot(3000, dialog.accept)
        else:
            status_label.setText(message)
            update_btn.setEnabled(True)
            skip_btn.setEnabled(True)

    sig.status.connect(_on_status, Qt.ConnectionType.QueuedConnection)
    sig.progress.connect(_on_progress, Qt.ConnectionType.QueuedConnection)
    sig.busy.connect(_on_busy, Qt.ConnectionType.QueuedConnection)
    sig.finished.connect(_on_finished, Qt.ConnectionType.QueuedConnection)

    def on_update():
        if not dl_url:
            status_label.setText("ダウンロードURLが見つかりません。GitHubを確認してください。")
            return
        update_btn.setEnabled(False)
        skip_btn.setEnabled(False)
        progress.setVisible(True)
        progress.setRange(0, 100)
        status_label.setText("ダウンロード中...")

        def _progress(dl, total):
            if total > 0:
                pct = int(dl / total * 100)
                sig.progress.emit(pct)
                sig.status.emit(f"ダウンロード中... {pct}%")

        def _phase(phase):
            if phase == "installing":
                sig.busy.emit()
                sig.status.emit("インストール中です（数分かかることがあります）。✕で閉じても、そのまま続きます。")

        import threading
        def _do():
            try:
                ok = download_and_install(dl_url, _progress, _phase)
            except Exception as _e:
                print(f"[Updater] 予期しないエラー: {_e}", flush=True)
                sig.finished.emit("fail", f"❌ 更新に失敗しました: {_e}")
                return
            if ok and sys.platform == "win32":
                sig.finished.emit("win", "")
            elif ok:
                sig.finished.emit("ok", "")
            else:
                import updater as _upd
                if getattr(_upd, "last_error", "") == "install":
                    pkg = getattr(_upd, "last_package_path", "")
                    hint = f"\n手動で入れる場合: sudo dpkg -i {pkg}" if pkg else ""
                    sig.finished.emit("fail", "❌ インストールが完了しませんでした（認証のキャンセルなど）。もう一度お試しください。" + hint)
                else:
                    sig.finished.emit("fail", "❌ ダウンロードに失敗しました。")

        threading.Thread(target=_do, daemon=True).start()

    update_btn.clicked.connect(on_update)
    dialog.exec()


def main():
    # ── アップデート確認 ────────────────────────
    _check_and_show_update()

    # ── Electron ヘルパー常駐（第15.4章） ──
    try:
        electron_engine.start()
    except Exception as e:
        print(f"[main] ElectronEngine.start failed (Qt only): {e}", flush=True)

    # ── Ink Boss 起動 ───────────────────────────
    api = InkBossAPI(
        config=config,
        bridge=bridge,
        get_rect_fn=get_rect,
        aide_width_getter=_get_aide_width,
        electron=electron_engine,
        get_screen_rect_fn=get_screen_rect,
    )
    _shortcuts.extra_actions["stop-all"] = api.shortcut_hibernate_all
    _shortcuts.extra_actions["hibernate-current"] = api.shortcut_hibernate_current
    api.start_auto_hibernate()
    api.start_overlay_follower()

    # 画面時間アプリ(ZTally)へ、前面のサービスのURL・題名を知らせる（Linuxのみ・任意）。
    # 失敗しても本体の動作には影響しない。INK_BOSS_NO_ZTALLY=1 で無効化。
    try:
        import ztally_report

        def _ztally_service():
            sid = api._active_sid or bridge.active_id
            svc = api._find_service(sid) if sid else None
            return svc, (bridge.urls.get(sid) if sid else None)

        ztally_report.start(_ztally_service, lambda: electron_engine.pid)
    except Exception as e:
        print(f"[main] ztally_report start failed: {e}", flush=True)
    bridge.engine_getter = lambda: api._active_engine
    # 終了は bridge シグナル経由で Qt メインスレッド実行
    bridge.set_shutdown_handler(api._shutdown_for_exit)
    _orig_set = api.set_aide_width
    def _set_aide_width_patched(width):
        global _aide_width
        _aide_width = int(width)
        _orig_set(width)
    api.set_aide_width = _set_aide_width_patched

    def _maybe_hide_foreign_focus_electron(source: str) -> None:
        """今アクティブなウィンドウが自分たち（Qt本体 or Electron）以外の
        場合にのみ hide_all() する。ElectronウィンドウはOS上は別プロセス
        の別ウィンドウなので、その中身（ログインボタン等）をクリックする
        行為自体が「Qtアプリがフォーカスを失った」というApplicationInactive
        を発生させる。これは「無関係な外部アプリに切り替えた」場合と
        区別できないため、無条件でhide_all()すると、Electron内をクリック
        しただけで自分自身を隠してしまう自滅ループになる。
        判定は「アクティブウィンドウのID」対「自分たち（Qt本体・
        Electron）が所有する既知のウィンドウID集合」の比較で行う
        （PIDは経由しない）。以前はPIDで判定していたが、Flatpak等で
        サンドボックスされた外部アプリ（例: Ecosia Browser）は
        _NET_WM_PID にコンテナ内の見かけのPID（2, 3等）を報告するため、
        「無関係な外部アプリ」を正しくPIDで識別できないことが実機で
        判明した。ウィンドウIDそのものはサンドボックス下でも正しく
        採番されるため、この方式に切り替えている。
        active_window_id が None（xdotool失敗等で判定不能）の場合も、
        hide_all()による誤爆を避けるため「隠さない」側に倒す
        （節電目的のhideを多少逃すのは実害が小さいが、誤ってhide
        すると暗転バグになるため）。"""
        import time as _time
        _ts = _time.time()
        if sys.platform == "win32":
            # Windowsでは Electron が Ink Boss のオーナー付き窓になっており、
            # 他アプリが前面のときの前後関係もOSが保つ。通知ベースで隠すと
            # 復帰時の再表示と競合して「消える」不具合の原因になるため行わない。
            return
        if not (electron_engine and electron_engine.is_available() and electron_engine.active_sid):
            print(f"[DIAG-FOCUS] {_ts:.3f} source={source} skipped: no active electron service", flush=True)
            return
        active_id = winctl.get_active_window_id()
        if active_id is None:
            print(f"[DIAG-FOCUS] {_ts:.3f} source={source} active_window_id=None (undetermined) — not hiding", flush=True)
            return
        root_pids = {os.getpid()}
        electron_pid = electron_engine.pid
        if electron_pid:
            root_pids.add(electron_pid)
        own_ids = winctl.get_own_window_ids(root_pids)
        if active_id in own_ids:
            print(f"[DIAG-FOCUS] {_ts:.3f} source={source} active_window_id={active_id} is our own window — not hiding", flush=True)
            return
        print(f"[DIAG-FOCUS] {_ts:.3f} source={source} active_window_id={active_id} is foreign — hiding", flush=True)
        print(f"[main] Foreign focus detected (source={source}, active_window_id={active_id}). Hiding all Electron windows.", flush=True)
        electron_engine.hide_all() # 全てのElectronウィンドウを非表示にする

    # Qtアプリケーションのアクティブ状態変更を監視
    def _on_application_state_changed(state):
        # QApplicationは既にインポートされている
        # Qtは既にインポートされている
        # Qt.ApplicationActive は、ウィンドウがフォアグラウンドにある状態
        if state == Qt.ApplicationState.ApplicationActive:
            if (
                electron_engine
                and electron_engine.is_available()
                and electron_engine.active_sid
                and not electron_engine.is_shown
            ):
                # 既に表示中なら何もしない。ここで毎回 show() を呼ぶと
                # Node側 showService() の win.focus() がOSフォーカスを奪い、
                # メインQtウィンドウが Inactive → hide_all → 復帰後また
                # Active → show()… という自己増殖ループになり得るため
                # （win.focus()自体は新規表示時のキーボード入力に必要なので残す）。
                print(f"[main] App active. Showing Electron '{electron_engine.active_sid}'.", flush=True)
                # api.show_service は ElectronService 側で show を呼ぶのでこれを使う
                # ただし、api.show_service は bounds の計算も伴うため、Qt側の main_window が active でないとダメ
                # 現状は main_window がまだ生成されていないか、bounds が未計算の場合があるので、
                # ElectronEngine に show_only_sid のようなメソッドを追加する方が確実
                # ただし、今回は応急処置としてダミーのboundsを渡し、ElectronEngine 側で無視させる
                electron_engine.show(electron_engine.active_sid, "", 0, 0, 0, 0) # ダミーのbounds
        # Qt.ApplicationInactive は、ウィンドウがバックグラウンドにある状態
        elif state == Qt.ApplicationState.ApplicationInactive:
            _maybe_hide_foreign_focus_electron("applicationStateChanged")

    qt_app.applicationStateChanged.connect(_on_application_state_changed)
    print("[main] applicationStateChanged listener connected.", flush=True)

    # applicationStateChanged は Active⇔Inactive の「変化」時にのみ発火する。
    # Electron内クリックで既にInactiveのまま留まっている状態から、さらに
    # 無関係な外部アプリへ直接切り替えた場合は、Inactive→Inactiveで変化が
    # ないため signal が再発火せず、hide_all() が呼ばれないまま Electron
    # ウィンドウ（alwaysOnTop）が他アプリの上に残ってしまう問題があった。
    # そのため、Electron表示中のみ軽量なポーリングで補完する。
    _electron_focus_poll_timer = QTimer(qt_app)
    _electron_focus_poll_timer.setInterval(1000)
    _electron_focus_poll_timer.timeout.connect(
        lambda: _maybe_hide_foreign_focus_electron("poll") if electron_engine and electron_engine.is_shown else None
    )
    _electron_focus_poll_timer.start()
    print("[main] Electron focus poll timer started (1000ms, active only while shown).", flush=True)

    # DEBインストール版かどうかを自動判定
    import os, http.server, socketserver, threading, atexit
    _dist_dir = Path(__file__).parent / "frontend" / "dist"
    _httpd = None
    if _dist_dir.exists():
        # ランダムポートでローカルHTTPサーバーを立てる
        # ThreadingMixIn 必須（仕様書）
        class _ThreadedHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        os.chdir(str(_dist_dir))
        _handler = http.server.SimpleHTTPRequestHandler
        _handler.log_message = lambda *a: None  # ログ抑制
        _httpd = _ThreadedHTTPServer(("127.0.0.1", 0), _handler)
        _port  = _httpd.server_address[1]
        threading.Thread(target=_httpd.serve_forever, daemon=True).start()
        _url = f"http://127.0.0.1:{_port}/index.html"
    else:
        _url = "http://localhost:5174"
    print(f"[WebView] url={_url}", flush=True)

    # A1: frameless=True → OS タイトルバーなし。操作は React ●●● / TopBar ドラッグ
    window = webview.create_window(
        "Ink Boss",
        url=_url,
        js_api=api,
        width=1280,
        height=850,
        min_size=(800, 600),
        background_color="#080810",
        frameless=True,
        easy_drag=False,
    )
    def _on_shown():
        on_shown(
            window=window,
            bridge=bridge,
            icon_path=icon_path,
            aide_width_getter=_get_aide_width,
        )
        # 自動クローズ（検証用）: INK_BOSS_AUTO_CLOSE_SEC=2 python3 main.py
        # threading.Timer を使う（shown コールバックは Qt メインでないことがある）
        import os as _os
        import threading as _th
        _sec = _os.environ.get("INK_BOSS_AUTO_CLOSE_SEC", "").strip()
        if _sec:
            try:
                delay_s = max(0.5, float(_sec))
            except ValueError:
                delay_s = 2.0
            print(f"[Close] AUTO_CLOSE armed: {delay_s}s (threading.Timer)", flush=True)
            _th.Timer(delay_s, lambda: api.close_window()).start()

    window.events.shown += _on_shown

    # 最小化→復帰・最大化の後に、隠れたElectronオーバーレイを戻す。
    # 復帰直後はウィンドウ位置・サイズがまだ確定していないことがあるため、
    # 少し待ってから再表示する（表示中なら位置・サイズの更新だけで冪等）。
    def _reshow_overlay_soon(*_args):
        import threading as _th2
        _th2.Timer(0.35, api.reshow_active_overlay).start()

    # Windowsでは api.start_overlay_follower が状態から表示を決めるため不要
    # （通知ベースの出し直しと競合して食い違いの元になる）。
    for _ev_name in (() if sys.platform == "win32" else ("shown", "restored", "maximized")):
        try:
            getattr(window.events, _ev_name).__iadd__(_reshow_overlay_soon)
        except Exception as _e:
            print(f"[main] events.{_ev_name} hook failed: {_e}", flush=True)

    # ウィンドウが閉じられたとき（destroy 後）の保険ログ
    def _on_closed():
        print("[Close] webview window closed event", flush=True)

    try:
        window.events.closed += _on_closed
    except Exception:
        pass

    # atexit は「すでに shutdown 済みなら即 return」前提。二重ハング防止。
    def _atexit_shutdown():
        print("[Close] atexit shutdown", flush=True)
        try:
            electron_engine.shutdown(timeout=2.0)
        except Exception as e:
            print(f"[Close] atexit electron: {e}", flush=True)
        try:
            if _httpd is not None:
                _httpd.shutdown()
        except Exception:
            pass

    atexit.register(_atexit_shutdown)

    print("[main] webview.start entering…", flush=True)
    webview.start(gui="qt")
    print("[main] webview.start returned", flush=True)

    # start() が返ったあと、子プロセスや非 daemon スレッドでハングしないよう片付ける
    try:
        electron_engine.shutdown(timeout=2.0)
    except Exception as e:
        print(f"[main] post-start electron shutdown: {e}", flush=True)
    try:
        if _httpd is not None:
            _httpd.shutdown()
    except Exception:
        pass

    print("[main] clean exit path — returning from main()", flush=True)
    # それでも残る場合の最終手段（数百ms以内）
    def _final_exit():
        import time
        time.sleep(0.4)
        print("[main] final os._exit(0)", flush=True)
        os._exit(0)

    threading.Thread(target=_final_exit, daemon=True).start()


if __name__ == "__main__":
    main()
