"""Manually open and stop the local Research Radar web service (no console window)."""

import json
import logging
import os
from pathlib import Path
import socket
import threading
from urllib.request import urlopen
import webbrowser
from ctypes import POINTER, Structure, WINFUNCTYPE, c_int, c_long, c_void_p, c_wchar_p, sizeof, windll
from ctypes.wintypes import BOOL, HWND, LPARAM, UINT, WPARAM

ROOT = Path(__file__).resolve().parent
PORT = 8765
DEFAULT_PROXY = "http://127.0.0.1:7897"
TITLE = "云原生前沿 · Research Radar"
OPEN_PAGE, STOP_SERVER = 100, 101
ALLOW_DIALOG_CANCELLATION = 0x0008
BUTTON_CLICKED = 2
DialogCallback = WINFUNCTYPE(c_long, HWND, UINT, WPARAM, LPARAM, LPARAM)


class DialogButton(Structure):
    _pack_ = 1
    _fields_ = [("id", c_int), ("text", c_wchar_p)]


class DialogConfig(Structure):
    _pack_ = 1
    _fields_ = [
        ("size", UINT), ("parent", HWND), ("instance", c_void_p),
        ("flags", UINT), ("common_buttons", UINT), ("title", c_wchar_p),
        ("main_icon", c_void_p), ("heading", c_wchar_p), ("content", c_wchar_p),
        ("button_count", UINT), ("buttons", POINTER(DialogButton)), ("default_button", c_int),
        ("radio_count", UINT), ("radio_buttons", POINTER(DialogButton)), ("default_radio", c_int),
        ("verification", c_wchar_p), ("expanded_info", c_wchar_p), ("expanded_label", c_wchar_p),
        ("collapsed_label", c_wchar_p), ("footer_icon", c_void_p), ("footer", c_wchar_p),
        ("callback", DialogCallback), ("callback_data", LPARAM), ("width", UINT),
    ]


def show_message(message, parent=None):
    windll.user32.MessageBoxW(HWND(parent), message, TITLE, 0x30)


def open_page(url, parent=None):
    if not webbrowser.open(url):
        show_message(f"未能打开浏览器。请在浏览器中访问 {url}", parent)


def configure_environment():
    os.chdir(ROOT)
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("RADAR_EVAL_WORKERS", "3")
    if DEFAULT_PROXY and not os.environ.get("HTTP_PROXY"):
        try:
            with socket.create_connection(("127.0.0.1", 7897), timeout=0.6):
                os.environ["HTTP_PROXY"] = DEFAULT_PROXY
                os.environ["HTTPS_PROXY"] = DEFAULT_PROXY
                existing_no = os.environ.get("NO_PROXY", "")
                os.environ["NO_PROXY"] = ",".join(filter(None, [existing_no, "localhost", "127.0.0.1", "::1"]))
        except OSError:
            pass


def is_busy(radar):
    if radar.is_collecting():
        return True
    if getattr(radar.personalizer, "running", None) and radar.personalizer.running.is_set():
        return True
    if getattr(radar, "paper_library", None) and getattr(radar.paper_library, "running", None) and radar.paper_library.running.is_set():
        return True
    if getattr(radar, "ranking_history", None) and radar.ranking_history.running.is_set():
        return True
    return False


def show_controls(radar, url):
    @DialogCallback
    def handle_button(parent, notification, button, lparam, data):
        if notification == BUTTON_CLICKED:
            if button == OPEN_PAGE:
                open_page(url, parent)
                return 1
            if is_busy(radar):
                show_message("请等网页上的采集或 AI 评估完成后再停止服务。", parent)
                return 1
        return 0

    buttons = (DialogButton * 2)((OPEN_PAGE, "打开网页"), (STOP_SERVER, "停止服务"))
    config = DialogConfig(
        size=sizeof(DialogConfig),
        flags=ALLOW_DIALOG_CANCELLATION,
        title=TITLE,
        heading="网页服务运行中",
        content=url,
        button_count=len(buttons),
        buttons=buttons,
        default_button=OPEN_PAGE,
        callback=handle_button,
    )
    show_dialog = windll.comctl32.TaskDialogIndirect
    show_dialog.argtypes = (POINTER(DialogConfig), POINTER(c_int), POINTER(c_int), POINTER(BOOL))
    show_dialog.restype = c_long
    result = show_dialog(config, None, None, None)
    if result < 0:
        raise OSError(f"无法显示启动窗口，错误码 0x{result & 0xffffffff:08X}")


def check_existing_server(base_url):
    try:
        with urlopen(base_url + "api/status", timeout=1.5) as response:
            payload = json.load(response)
        return isinstance(payload, dict) and "activity" in payload and "ai" in payload
    except (OSError, ValueError):
        return False


def main():
    configure_environment()
    base_url = f"http://127.0.0.1:{PORT}/"
    landing_url = f"http://127.0.0.1:{PORT}/brief"

    if check_existing_server(base_url):
        open_page(landing_url)
        return

    try:
        from werkzeug.serving import make_server
        from radar.core import Radar, load_github_token
        from radar.web import create_app
    except ImportError as exc:
        show_message(f"启动失败：缺少依赖 ({exc})。\n请先运行一次 start.cmd 安装虚拟环境。")
        return

    logging.basicConfig(level=logging.WARNING)
    load_github_token()
    radar = Radar()
    app = create_app(radar)

    try:
        server = make_server("127.0.0.1", PORT, app, threaded=True)
    except OSError as error:
        if check_existing_server(base_url):
            open_page(landing_url)
            return
        show_message(f"无法打开本地端口 {PORT}，请检查是否已有服务占用该端口。\n{error}")
        return

    threading.Thread(target=radar.warmup, name="entry-cache-warmup", daemon=True).start()
    worker = threading.Thread(target=server.serve_forever, name="radar-web", daemon=True)
    try:
        worker.start()
        open_page(landing_url)
        show_controls(radar, landing_url)
    except OSError as error:
        show_message(str(error))
    finally:
        if worker.is_alive():
            server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
