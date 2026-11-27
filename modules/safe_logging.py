"""控制台日志安全层。

背景（2026-11-25 生产故障）：
    Windows 控制台一旦进入「标记/选择」模式、输出被暂停，或承载它的
    cmd 窗口异常，任何对 sys.stdout 的写入都会永久阻塞。原来的
    logging.StreamHandler 在写控制台时持有 handler 锁，于是：

        worker 线程 -> 写控制台(阻塞) -> 持有日志锁
        其余所有线程(含每个 HTTP 请求线程) -> 等日志锁 -> 全进程假死

    表现为：进程还在、端口还在监听、日志文件还在写，但网页一直转圈。

解法：
    控制台输出改成「有界队列 + 后台单线程写」，业务线程只做入队
    （非阻塞，队列满了直接丢弃）。这样控制台即使彻底卡死，最多丢
    控制台日志，绝不阻塞业务线程和 HTTP 请求。
"""

import logging
import queue
import sys
import threading

# 控制台待写队列长度。控制台正常时远用不满；卡死时靠它兜住突增日志。
_CONSOLE_QUEUE_SIZE = 2000
# 丢弃日志的告警间隔（条），避免刷屏
_DROP_WARN_EVERY = 500

_console_writer_started = False
_console_writer_lock = threading.Lock()
_console_queue = None


class NonBlockingConsoleHandler(logging.Handler):
    """把日志丢进有界队列，由后台线程统一写控制台。

    与 logging.StreamHandler 的唯一区别：emit() 不做任何 IO。
    """

    def __init__(self, level=logging.NOTSET):
        super().__init__(level)
        _ensure_console_writer()

    def emit(self, record):
        try:
            msg = self.format(record)
            try:
                _console_queue.put_nowait(msg)
            except queue.Full:
                _count_dropped()
        except Exception:
            # 日志系统自身绝不允许向外抛异常
            pass


_dropped = 0
_dropped_lock = threading.Lock()


def _count_dropped():
    """只做内存计数。任何 IO 都必须留在 writer 线程，否则等于把阻塞点搬回业务线程。"""
    global _dropped
    with _dropped_lock:
        _dropped += 1


def get_dropped_count():
    return _dropped


def _report_dropped(amount):
    """由 writer 线程调用：把丢弃告警落到独立文件，不经过 logging。"""
    try:
        import os
        import time
        logs_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'logs')
        os.makedirs(logs_dir, exist_ok=True)
        with open(os.path.join(logs_dir, 'console_dropped.log'), 'a', encoding='utf-8') as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 控制台输出阻塞，累计丢弃 {amount} 条控制台日志（文件日志不受影响）\n")
    except Exception:
        pass


def _ensure_console_writer():
    """启动（或复用）唯一的控制台写线程。"""
    global _console_writer_started, _console_queue
    if _console_writer_started:
        return
    with _console_writer_lock:
        if _console_writer_started:
            return
        _console_queue = queue.Queue(maxsize=_CONSOLE_QUEUE_SIZE)
        t = threading.Thread(target=_console_writer_loop, name='console-log-writer', daemon=True)
        t.start()
        _console_writer_started = True


def _console_writer_loop():
    """单线程写控制台。这里允许阻塞，因为它是唯一会碰控制台的线程。

    stream 每次动态取 sys.stdout：colorama 等库可能在 handler 创建之后
    才替换 sys.stdout（包装成 StreamWrapper），缓存的对象会写不到屏幕上。
    """
    _last_report = 0
    while True:
        msg = None
        try:
            msg = _console_queue.get()
            if msg is None:
                break
            stream = getattr(sys, 'stdout', None)
            if stream is None:
                continue
            stream.write(msg + '\n')
            stream.flush()
        except Exception:
            # 控制台不可用：丢弃本条，继续消费队列，保证队列不长期塞满
            continue
        finally:
            try:
                _console_queue.task_done()
            except Exception:
                pass
            # 丢弃告警只在这里写文件，绝不占用业务线程
            current = _dropped
            if current and current - _last_report >= _DROP_WARN_EVERY:
                _last_report = current
                _report_dropped(current)


def install(logger=None):
    """把指定 logger 上所有 StreamHandler 换成非阻塞版本。

    不传参数时处理 root logger。返回被替换的个数。
    """
    target = logger or logging.getLogger()
    replaced = 0
    for h in list(target.handlers):
        if type(h) is logging.StreamHandler:
            target.removeHandler(h)
            level = h.level
            fmt = h.formatter
            new_h = NonBlockingConsoleHandler(level=level)
            if fmt is not None:
                new_h.setFormatter(fmt)
            target.addHandler(new_h)
            replaced += 1
    return replaced


def install_all():
    """扫描全部已注册 logger，统一替换控制台 handler。"""
    total = 0
    for name in list(logging.Logger.manager.loggerDict.keys()):
        obj = logging.Logger.manager.loggerDict.get(name)
        if isinstance(obj, logging.Logger):
            total += install(obj)
    total += install()
    return total


def disable_console_quickedit():
    """关闭 Windows 控制台的「快速编辑」模式。

    快速编辑是本次假死的直接诱因：鼠标在窗口里点一下就进入选择状态，
    所有输出被挂起。关掉后，误点窗口不会再冻结服务。
    """
    if sys.platform != 'win32':
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        STD_INPUT_HANDLE = -10
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080

        h = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        if h in (0, -1):
            return False
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        new_mode = (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE
        if new_mode == mode.value:
            return True
        return bool(kernel32.SetConsoleMode(h, new_mode))
    except Exception:
        return False
