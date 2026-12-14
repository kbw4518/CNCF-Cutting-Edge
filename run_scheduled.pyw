"""Silent daily runner for Windows Task Scheduler with desktop completion notification."""

from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "run_daily.ps1"
LOG_PATH = ROOT / "data" / "daily-task.log"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def notify(title, message, is_error=False):
    icon = "Error" if is_error else "Info"
    t = title.replace("'", "''")
    m = message.replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.Visible = $true; "
        f"$n.ShowBalloonTip(8000, '{t}', '{m}', [System.Windows.Forms.ToolTipIcon]::{icon}); "
        "Start-Sleep -Seconds 9; "
        "$n.Dispose()"
    )
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=CREATE_NO_WINDOW,
            timeout=20,
        )
    except Exception:
        pass


def append_log(text):
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(text + "\n")


def summarize(run):
    parts = [f"新增 {run.get('new', 0)} 条动态"]
    pers = run.get("personalization") or {}
    if isinstance(pers, dict) and pers.get("processed") is not None:
        parts.append(f"AI 新评 {pers['processed']} 条")
    failed = run.get("failed", 0) or 0
    if failed > 0:
        parts.append(f"{failed} 个来源失败")
    timings = run.get("timings") or {}
    if isinstance(timings, dict) and timings.get("total") is not None:
        parts.append(f"耗时 {round(float(timings['total']))} 秒")
    msg = " · ".join(parts)
    if run.get("status") in ("error", "partial"):
        msg += "（请查看信息源页或日志）"
    return msg


def notify_run(run, returncode):
    if returncode != 0:
        message = summarize(run) if run.get("finished") else "任务未完成，请查看 daily-task.log。"
        notify("云原生前沿 · 每日更新失败", message, is_error=True)
    elif run.get("status") == "partial":
        notify("云原生前沿 · 更新完成（部分待处理）", summarize(run))
    elif run.get("status") == "ok":
        notify("云原生前沿 · 每日更新完成", summarize(run))


def main():
    if "--test-notify" in sys.argv:
        notify("云原生前沿 · 定时任务就绪", "完成每日任务后将在此显示更新结果。")
        return 0
    if "--notify-last" in sys.argv:
        idx = sys.argv.index("--notify-last")
        code = int(sys.argv[idx + 1]) if idx + 1 < len(sys.argv) else 0
        last_path = ROOT / "data" / "last-run.json"
        run = json.loads(last_path.read_text(encoding="utf-8")) if last_path.exists() else {}
        notify_run(run, code)
        return 0

    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    append_log(f"=== [{started}] Scheduled run started ===")
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(SCRIPT),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=7200,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.stdout.strip():
            append_log(proc.stdout.strip())
        if proc.stderr.strip():
            append_log("STDERR:\n" + proc.stderr.strip())
        finished = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        append_log(f"=== [{finished}] Exit code: {proc.returncode} ===\n")

        try:
            run = json.loads(proc.stdout[proc.stdout.index("{"):])
        except ValueError:
            run = {}
        notify_run(run, proc.returncode)
        return proc.returncode
    except Exception as exc:
        append_log(f"ERROR: {type(exc).__name__}: {exc}\n")
        notify("云原生前沿 · 定时任务失败", f"{type(exc).__name__}: {exc}", is_error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
