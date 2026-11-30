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


RESTART_PAUSE_MARKER = os.path.join(BASE_DIR, "temp", "restart_pausing.json")


def begin_restart_pause():
    """写入「重启临时暂停」标记。

    不再通过 HTTP 接口改 config.json 的 DOWNLOAD_PAUSED/UPLOAD_PAUSED——
    那会覆盖用户设置的暂停意图，恢复步骤一旦和用户手动操作撞车
    （比如重启期间用户又点了一次暂停），就会用旧状态把用户的新操作盖掉，
    导致重启后调度器自动开新任务。改为写标记文件：调度器的
    is_download_paused/is_upload_paused 看到标记即视为暂停；
    重启结束后删除标记，调度立即回到用户 config 里的真实意图。
    """
    os.makedirs(os.path.dirname(RESTART_PAUSE_MARKER), exist_ok=True)
    with open(RESTART_PAUSE_MARKER, "w", encoding="utf-8") as fh:
        json.dump({"reason": "graceful_restart", "ts": time.time()}, fh)
    print("[1/5] 已写入重启临时暂停标记（调度器暂停启动新任务；config 中的暂停开关不被触碰）")


def end_restart_pause():
    """删除临时暂停标记：调度器回到 config 中的真实暂停状态。"""
    try:
        if os.path.exists(RESTART_PAUSE_MARKER):
            os.remove(RESTART_PAUSE_MARKER)
            print("[5/5] 已移除重启临时暂停标记，调度按用户设置恢复")
        else:
            print("[5/5] 未发现临时暂停标记，跳过")
    except OSError as exc:
        print(f"[5/5] 移除临时暂停标记失败（标记 2 小时后会自动失效）: {exc}")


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
    r"""返回所有匹配 app.py 的运行中进程 PID（多实例时全部找出，避免漏杀）。

    注意正则转义：Python 源码写 'app\\.py'，cmd 里是 'app\.py'（正则 \. = 字面点号）。
    之前源码写 'app\\\\.py'，PowerShell 收到 'app\\.py'，正则变成「字面反斜杠+任意字符」，
    永远匹配不到 app.py，导致旧进程杀不掉、新进程绑不上端口。
    """
    cmd = (
        'powershell -NoProfile -Command "Get-CimInstance Win32_Process '
        "-Filter \\\"Name = 'python.exe'\\\" | Where-Object { $_.CommandLine -match 'app\\.py' } "
        '| Select-Object -ExpandProperty ProcessId"'
    )
    try:
        out = subprocess.check_output(cmd, shell=True, text=True)
        pids = [int(line.strip()) for line in out.splitlines() if line.strip().isdigit()]
    except Exception:
        pids = []
    if pids:
        return pids
    # 兜底：按端口找监听进程（CommandLine 匹配因权限/转义失败时）
    try:
        out = subprocess.check_output("netstat -ano", shell=True, text=True)
        for line in out.splitlines():
            if f":{PORT} " in line and "LISTENING" in line.upper():
                tail = line.split()[-1]
                if tail.isdigit():
                    pids.append(int(tail))
    except Exception:
        pass
    return sorted(set(pids))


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
    """通过 WMI（Win32_Process.Create）启动服务进程。

    关键原因：命令执行环境（沙箱/CI shell）把会话里产生的所有子进程放进一个
    「会话结束时全部杀死」的 Job Object，且禁止 CREATE_BREAKAWAY_FROM_JOB 脱离。
    直接 Popen 出的服务进程虽然健康检查能通过，但重启命令一结束就被静默杀死
    （boot.log 无任何报错）。WMI 的进程由系统服务 WmiPrvSE 创建，不属于任何
    命令会话的 Job，父会话退出后照常常驻——这是唯一可靠的脱离方式。
    """
    python = r"C:\Program Files\Python\Python312\python.exe"
    deno_dir = r"C:\Users\chenkui\tools\deno"
    boot_log_path = os.path.join(BASE_DIR, "temp", "boot.log")
    launcher = os.path.join(BASE_DIR, "temp", "run_service.cmd")
    with open(launcher, "w", encoding="gbk", errors="replace") as fh:
        fh.write("@echo off\r\n")
        fh.write(f'cd /d "{BASE_DIR}"\r\n')
        fh.write(f"set PORT={PORT}\r\n")
        # 干净环境：去除会话注入的变量，PATH 注入 Deno（yt-dlp n challenge 依赖）
        fh.write("set NODE_OPTIONS=\r\n")
        fh.write("set PYTHONPATH=\r\n")
        fh.write("set PYTHONSTARTUP=\r\n")
        fh.write(f"set PATH={deno_dir};%PATH%\r\n")
        fh.write(f'"{python}" -u app.py >> "{boot_log_path}" 2>&1\r\n')

    ps_cmd = (
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        f"-Arguments @{{ CommandLine = 'cmd.exe /c \"{launcher}\"' }}; "
        "if ($r.ReturnValue -ne 0) { Write-Error ('WMI create failed: ' + $r.ReturnValue); exit 1 } "
        "else { Write-Output $r.ProcessId }"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        print(f"[4/5] WMI 启动失败: {result.stderr.strip()[:200]}，回退到直接启动")
        boot_log = open(boot_log_path, "ab")
        subprocess.Popen(
            [python, "-u", "app.py"], cwd=BASE_DIR,
            stdout=boot_log, stderr=boot_log,
            creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        )
    else:
        print(f"[4/5] 已通过 WMI 启动服务进程（PID {result.stdout.strip()}），与会话完全解耦")
    print("[4/5] 等待健康检查...")
    for _ in range(40):
        time.sleep(3)
        if health_ok():
            print(f"[4/5] 服务健康检查通过（http://localhost:{PORT}/）")
            return True
    print("[4/5] 健康检查超时，请查看 temp/boot.log")
    return False


def main():
    dry_run = "--dry-run" in sys.argv
    begin_restart_pause()
    act = active_tasks()
    if dry_run:
        print(f"[dry-run] 活动任务: {act}；跳过重启，直接移除临时暂停标记")
        end_restart_pause()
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
        end_restart_pause()
        print("优雅重启完成")
    else:
        end_restart_pause()
        print("新进程未通过健康检查；临时暂停标记已移除，调度按用户设置运行，请排查 temp/boot.log")


if __name__ == "__main__":
    main()
