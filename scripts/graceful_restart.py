# -*- coding: utf-8 -*-
"""Y2A-Auto 优雅重启脚本。

流程（按用户要求固化）：
  1. 暂停下载调度、暂停上传调度（通过官方接口，状态持久化到 config.json）
  2. 等待当前活动任务（采集信息/翻译/下载/上传）全部结束
  3. 停止旧服务进程
  4. 以干净环境（去除沙箱注入变量、注入 Deno PATH）后台启动新进程
  5. 新进程健康检查通过后，恢复下载/上传调度

用法：
  python scripts/graceful_restart.py           # 完整流程
  python scripts/graceful_restart.py --dry-run # 只做暂停→汇报→恢复，不重启
环境变量：
  PORT                        服务端口（默认 5300）
  GRACEFUL_TIMEOUT_SECONDS    等待活动任务结束的最长秒数（默认 3600，超时打印警告后继续重启）
"""
import os
import json
import sys
import time
import urllib.request
import sqlite3
import subprocess

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get("PORT", "5300"))
BASE = f"http://localhost:{PORT}"
TIMEOUT = float(os.environ.get("GRACEFUL_TIMEOUT_SECONDS", "3600"))
ACTIVE_STATES = ("fetching_info", "tagging", "downloading", "uploading")


def http_post(path, payload):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status


def health_ok():
    try:
        with urllib.request.urlopen(BASE + "/", timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def pause_all():
    for ep in ("/tasks/download_pause", "/tasks/upload_pause"):
        try:
            code = http_post(ep, {"paused": True})
            print(f"[1/5] 已暂停调度 {ep} -> HTTP {code}")
        except Exception as exc:
            print(f"[1/5] 暂停 {ep} 失败（继续）: {exc}")


def resume_all():
    for ep in ("/tasks/download_pause", "/tasks/upload_pause"):
        try:
            code = http_post(ep, {"paused": False})
            print(f"[5/5] 已恢复调度 {ep} -> HTTP {code}")
        except Exception as exc:
            print(f"[5/5] 恢复 {ep} 失败（请手动在页面恢复）: {exc}")


def active_tasks():
    con = sqlite3.connect(os.path.join(BASE_DIR, "db", "tasks.db"))
    try:
        rows = con.execute(
            "SELECT status, COUNT(*) FROM tasks WHERE status IN (?, ?, ?, ?) GROUP BY status",
            ACTIVE_STATES,
        ).fetchall()
        return dict(rows)
    finally:
        con.close()


def wait_active_tasks_drain():
    deadline = time.time() + TIMEOUT
    while True:
        act = active_tasks()
        if not act:
            print("[2/5] 当前没有活动任务，可以重启")
            return True
        remaining = deadline - time.time()
        if remaining <= 0:
            print(f"[2/5] 等待超时（{int(TIMEOUT)}s），仍有活动任务 {act}，按策略继续重启")
            return False
        print(f"[2/5] 等待活动任务结束: {act}（剩余 {int(remaining)}s）", flush=True)
        time.sleep(15)


def find_service_pids():
    """返回所有匹配 app.py 的运行中进程 PID（多实例时全部找出，避免漏杀）。"""
    cmd = (
        'powershell -NoProfile -Command "Get-CimInstance Win32_Process '
        "-Filter \\\"Name = 'python.exe'\\\" | Where-Object { $_.CommandLine -match 'app\\\\.py' } "
        '| Select-Object -ExpandProperty ProcessId"'
    )
    out = subprocess.check_output(cmd, shell=True, text=True)
    return [int(line.strip()) for line in out.splitlines() if line.strip().isdigit()]


def wait_port_free(timeout_seconds=20):
    """等旧实例完全释放端口再启动新实例，避免新旧实例抢端口互相残杀。"""
    import socket
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            sock = socket.create_connection(("127.0.0.1", PORT), timeout=1)
            sock.close()
            time.sleep(0.5)
        except Exception:
            print("[3/5] 端口已释放")
            return True
    print(f"[3/5] 端口 {PORT} 在 {timeout_seconds}s 内仍未释放，继续尝试启动")
    return False


def stop_service(pids):
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], check=True, capture_output=True)
            print(f"[3/5] 已停止旧服务进程 PID {pid}")
        except subprocess.CalledProcessError as exc:
            print(f"[3/5] 停止 PID {pid} 失败（可能已退出）: {exc}")
    wait_port_free()


def start_service():
    env = dict(os.environ)
    for key in ("NODE_OPTIONS", "PYTHONPATH", "PYTHONSTARTUP"):
        env.pop(key, None)
    env["PATH"] = r"C:\Users\chenkui\tools\deno" + os.pathsep + env.get("PATH", "")
    env["PORT"] = str(PORT)
    python = r"C:\Program Files\Python\Python312\python.exe"
    boot_log = open(os.path.join(BASE_DIR, "temp", "boot.log"), "ab")
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [python, "-u", "app.py"],
        cwd=BASE_DIR,
        env=env,
        stdout=boot_log,
        stderr=boot_log,
        creationflags=flags,
    )
    print("[4/5] 新服务进程已启动，等待健康检查...")
    for _ in range(40):
        time.sleep(3)
        if health_ok():
            print(f"[4/5] 服务健康检查通过（http://localhost:{PORT}/）")
            return True
    print("[4/5] 健康检查超时，请查看 temp/boot.log")
    return False


def main():
    dry_run = "--dry-run" in sys.argv
    pause_all()
    act = active_tasks()
    if dry_run:
        print(f"[dry-run] 活动任务: {act}；跳过重启，直接恢复调度")
        resume_all()
        return
    wait_active_tasks_drain()
    pids = find_service_pids()
    if not pids:
        print("[3/5] 未找到运行中的 app.py 进程，跳过停止步骤")
        wait_port_free()
    else:
        stop_service(pids)
        time.sleep(3)
    if start_service():
        time.sleep(2)
        resume_all()
        print("优雅重启完成")
    else:
        print("新进程未通过健康检查；下载/上传调度保持暂停状态，请排查 temp/boot.log 后手动恢复")


if __name__ == "__main__":
    main()
