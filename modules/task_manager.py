#!/usr/bin/env python
# -*- coding: utf-8 -*-

import os
import sys
import time
import json
import uuid
import sqlite3
import html
import logging
import shutil
import threading
import gc
import shlex
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
import re
import math
import unicodedata
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.executors.pool import ThreadPoolExecutor as APSchedulerThreadPoolExecutor
from apscheduler.schedulers.base import SchedulerNotRunningError
import queue
from .utils import get_app_root_dir, get_app_subdir
from .ffmpeg_manager import get_ffmpeg_path, get_ffprobe_path
from .subtitle_style import (
    apply_style_overrides,
    parse_style_overrides,
    diagnose_style,
)
from .video_encoder_params import (
    VUI_REPORT_NOTHING,
    VUI_REPORT_USER_NO_VUI,
    VUI_REPORT_USER_OWNS_CODEC,
    VUI_REPORT_USER_VUI,
    VUI_REPORT_WRITTEN,
    build_audio_params,
    build_encoder_params,
    custom_params_vui_report,
    format_quality_value,
    normalize_color_metadata,
    normalize_cpu_codec,
    parse_encoder_config,
    private_param_option_name,
    recommend_quality,
    resolve_color_metadata,
)
from .notifications import (
    EVENT_TASK_ADDED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_FAILED,
    NotificationEvent,
    emit_notification_event,
)
from .tag_presets import (
    BILIBILI_TAG_LIMIT,
    PLATFORM_ACFUN,
    PLATFORM_BILIBILI,
    PLATFORM_DOUYIN,
    is_preset_tags_effective,
    merge_tags,
    parse_preset_tags,
    resolve_upload_tags,
)
from .concurrency import get_download_concurrency, get_upload_concurrency
from .download_rate_controller import get_download_rate_controller
import subprocess
from typing import Any, Dict
from werkzeug.security import safe_join

# --- subprocess 句柄管理（yt-dlp / ffmpeg 用）---
_ACTIVE_PROCESSES = {}
_ACTIVE_PROCESSES_LOCK = threading.Lock()

def register_active_process(task_id, process):
    with _ACTIVE_PROCESSES_LOCK:
        _ACTIVE_PROCESSES[str(task_id)] = process

def unregister_active_process(task_id, process=None):
    with _ACTIVE_PROCESSES_LOCK:
        current = _ACTIVE_PROCESSES.get(str(task_id))
        if current is not None and (process is None or current is process):
            _ACTIVE_PROCESSES.pop(str(task_id), None)

def terminate_active_process(task_id):
    with _ACTIVE_PROCESSES_LOCK:
        proc = _ACTIVE_PROCESSES.get(str(task_id))
    if proc is None or proc.poll() is not None:
        return False
    try:
        proc.terminate()
        return True
    except Exception:
        return False

def _get_memory_usage_percent():
    try:
        try:
            import psutil
        except Exception:
            return 50.0
        memory = psutil.virtual_memory()
        return memory.percent
    except ImportError:
        return 50.0
    except Exception:
        return 50.0

def _should_reduce_concurrency():
    memory_percent = _get_memory_usage_percent()
    return memory_percent > 80.0

DB_DIR = get_app_subdir('db')
os.makedirs(DB_DIR, exist_ok=True)
DB_PATH = os.path.join(DB_DIR, 'tasks.db')
LOGS_DIR = get_app_subdir('logs')
DOWNLOADS_DIR = get_app_subdir('downloads')
PROCESS_TERMINATE_WAIT_SECONDS = 5
DB_CONNECT_TIMEOUT_SECONDS = 10
DB_BUSY_TIMEOUT_MS = 30000
DB_WRITE_RETRY_TIMES = 5
DB_WRITE_RETRY_SLEEP_SECONDS = 0.2
METADATA_TRANSLATION_ERROR_CATEGORY = 'metadata_translation_failed'
CONTENT_MODERATION_ERROR_CATEGORY = 'content_moderation_failed'

EMBED_TIMEOUT_MIN_SECONDS = 1800
EMBED_TIMEOUT_MAX_SECONDS = 10800
EMBED_TIMEOUT_X265_FACTOR = 5.0
EMBED_TIMEOUT_MAX_SECONDS_X265 = 28800

def _convert_vtt_text_to_srt_text(vtt_content: str) -> str:
    def _normalize_newlines(text: str) -> str:
        normalized = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
        if normalized.startswith('\ufeff'):
            normalized = normalized[1:]
        return normalized

    def _time_to_ms(value: str) -> int:
        hours, minutes, seconds = str(value).split(':')
        whole_seconds, milliseconds = str(seconds).split('.')
        return (int(hours) * 3600000 + int(minutes) * 60000 + int(whole_seconds) * 1000 + int(milliseconds))

    def _clean_text_line(line: str) -> str:
        text = html.unescape(str(line or ''))
        text = re.sub(r'<\d{2}:\d{2}:\d{2}\.\d{3}>', '', text)
        text = re.sub(r'</?[^>]+>', '', text)
        text = re.sub(r'{[^}]*}', '', text)
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    def _dedupe_lines(lines):
        result, seen = [], set()
        for line in lines:
            normalized = str(line or '').strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            result.append(normalized)
        return result

    def _select_cue_text(cleaned_lines):
        unique_lines = _dedupe_lines(cleaned_lines)
        if not unique_lines:
            return ''
        if len(unique_lines) == 1:
            return unique_lines[0]
        longest_line = max(unique_lines, key=lambda item: (len(item), item))
        if all(line in longest_line for line in unique_lines):
            return longest_line
        return '\n'.join(unique_lines)

    content = _normalize_newlines(vtt_content)
    blocks = re.split(r'\n\s*\n+', content.strip())
    cues = []

    for block in blocks:
        lines = [line.rstrip() for line in block.split('\n')]
        if not lines:
            continue
        first_line = lines[0].strip()
        upper_first_line = first_line.upper()
        if (upper_first_line.startswith('WEBVTT') or first_line.startswith('Kind:')
            or first_line.startswith('Language:') or first_line.startswith('X-TIMESTAMP-MAP=')
            or upper_first_line.startswith('NOTE') or upper_first_line == 'STYLE' or upper_first_line == 'REGION'):
            continue
        time_line_index = None
        for index, line in enumerate(lines):
            if '-->' in line:
                time_line_index = index
                break
        if time_line_index is None:
            continue
        time_match = re.search(r'(?P<start>\d{2}:\d{2}:\d{2}\.\d{3})\s*-->\s*(?P<end>\d{2}:\d{2}:\d{2}\.\d{3})', lines[time_line_index])
        if not time_match:
            continue
        payload_lines = lines[time_line_index + 1:]
        has_inline_timestamps = any(re.search(r'<\d{2}:\d{2}:\d{2}\.\d{3}>', raw_line or '') for raw_line in payload_lines)
        cleaned_lines = [_clean_text_line(line) for line in payload_lines]
        text = _select_cue_text(cleaned_lines)
        if not text:
            continue
        start = time_match.group('start')
        end = time_match.group('end')
        cues.append({'start': start, 'end': end, 'text': text, 'has_inline_timestamps': has_inline_timestamps, 'duration_ms': max(0, _time_to_ms(end) - _time_to_ms(start))})

    if not cues:
        return ''
    optimized_cues = []
    consumed_indices = set()
    youtube_like = any(cue['has_inline_timestamps'] for cue in cues)
    if youtube_like:
        for index, cue in enumerate(cues):
            if cue['has_inline_timestamps'] or cue['duration_ms'] > 120 or index == 0:
                continue
            previous_cue = cues[index - 1]
            if not previous_cue['has_inline_timestamps']:
                continue
            optimized_cues.append({'start': previous_cue['start'], 'end': cue['end'], 'text': cue['text']})
            consumed_indices.add(index - 1)
            consumed_indices.add(index)
        for index, cue in enumerate(cues):
            if index in consumed_indices or not cue['text']:
                continue
            optimized_cues.append({'start': cue['start'], 'end': cue['end'], 'text': cue['text']})
    else:
        optimized_cues = [{'start': cue['start'], 'end': cue['end'], 'text': cue['text']} for cue in cues if cue['text']]

    optimized_cues.sort(key=lambda cue: (_time_to_ms(cue['start']), _time_to_ms(cue['end'])))
    deduped_cues = []
    for cue in optimized_cues:
        if deduped_cues and deduped_cues[-1]['text'] == cue['text']:
            if _time_to_ms(cue['end']) > _time_to_ms(deduped_cues[-1]['end']):
                deduped_cues[-1]['end'] = cue['end']
            continue
        deduped_cues.append(cue)

    srt_blocks = []
    for index, cue in enumerate(deduped_cues, 1):
        srt_blocks.append(f"{index}\n{cue['start'].replace('.', ',')} --> {cue['end'].replace('.', ',')}\n{cue['text']}")
    return '\n\n'.join(srt_blocks).strip()


class TaskCancelledError(Exception):
    pass


class TaskDeferredError(Exception):
    """任务被推迟（不是失败也不是取消）：当前不满足启动条件，原样退回等待队列。

    两种场景：
    - 「下载暂停」：任务跑到下载阶段时发现下载被暂停，退回 pending 等恢复；
    - 「YouTube 限流」：连续请求触发风控，退回 pending 并冷却一段时间再重试。
    两者都绝不能落成 failed。后者需要保留退避说明，所以允许调用方显式要求
    不要清空 error_message / error_category / error_at。
    """

    def __init__(self, message='', keep_error_message=False):
        super().__init__(message)
        self.keep_error_message = bool(keep_error_message)


# ---------------------------------------------------------------------------
# 全局「暂停下载」开关
# - 语义：已经在下载的任务自然跑完；不再启动新的下载。
# - 状态持久化到 config.json（DOWNLOAD_PAUSED），重启服务后保持暂停。
# - 运行时用模块级变量缓存，避免每次调度/每个任务都去读一遍配置文件。
# ---------------------------------------------------------------------------
_DOWNLOAD_PAUSE_LOCK = threading.Lock()
_download_paused = False
_download_pause_state_loaded = False


def _load_download_pause_state():
    """首次访问时从配置文件读一次，避免依赖模块加载顺序。"""
    global _download_paused, _download_pause_state_loaded
    try:
        from .config_manager import load_config
        _download_paused = bool(load_config().get('DOWNLOAD_PAUSED', False))
    except Exception as exc:  # 配置读不到时保持「未暂停」，不影响正常调度
        logger.debug(f"读取 DOWNLOAD_PAUSED 失败，按未暂停处理: {exc}")
    _download_pause_state_loaded = True


def is_download_paused():
    """当前是否处于「暂停下载」状态。"""
    global _download_pause_state_loaded
    if not _download_pause_state_loaded:
        with _DOWNLOAD_PAUSE_LOCK:
            if not _download_pause_state_loaded:
                _load_download_pause_state()
    return bool(_download_paused) or _restart_pause_marker_active()


def _restart_pause_marker_active():
    """优雅重启脚本的「临时暂停」标记是否存在（超过 2 小时视为残留，自动清理）。

    重启脚本用这个标记代替直接改 config.json 的暂停开关：排空期间调度器看到
    标记就不再启动新任务，而用户在 config 里的真实暂停意图全程不被触碰——
    重启结束后删掉标记即可按用户原意恢复，不会发生「恢复步骤覆盖用户手动暂停」
    的竞态。
    """
    marker = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'temp', 'restart_pausing.json')
    try:
        if not os.path.exists(marker):
            return False
        if time.time() - os.path.getmtime(marker) > 7200:
            try:
                os.remove(marker)
            except OSError:
                pass
            return False
        return True
    except OSError:
        return False


def set_download_paused(paused, persist=True):
    """切换「暂停下载」状态；persist=True 时同步写入 config.json。"""
    global _download_paused, _download_pause_state_loaded
    with _DOWNLOAD_PAUSE_LOCK:
        _download_paused = bool(paused)
        _download_pause_state_loaded = True
    if persist:
        try:
            from .config_manager import update_config
            update_config({'DOWNLOAD_PAUSED': bool(paused)})
        except Exception as exc:
            logger.warning(f"保存暂停下载状态失败（本次运行内存中的状态仍然生效）: {exc}")
    logger.info("下载调度：%s", "已暂停（在跑的下载会自然结束，不再启动新的下载）" if _download_paused else "已恢复，继续启动下载任务")
    return _download_paused


# --- 下载背压：准备上传积压保护 ---
# 目的：上传通道（单线程/低并发）比下载慢，若下载不停，ready_for_upload 会无限堆积，
# 任务页也难以分辨哪些真正在等上传。规则：
#   准备上传任务数 >= DOWNLOAD_BACKPRESSURE_HIGH（默认 10）→ 自动暂停下载调度
#   （已在跑的下载自然跑完，上传不受影响）；之后等积压 < DOWNLOAD_BACKPRESSURE_LOW
#   （默认 5）再自动恢复下载。带迟滞区间，避免在阈值附近来回抖动。
DOWNLOAD_BACKPRESSURE_HIGH = max(1, int(os.environ.get("DOWNLOAD_READY_BACKPRESSURE_HIGH", "10") or 10))
DOWNLOAD_BACKPRESSURE_LOW = max(0, int(os.environ.get("DOWNLOAD_READY_BACKPRESSURE_LOW", "5") or 5))
_DOWNLOAD_BACKPRESSURE_BLOCKED = [False]


def _count_ready_for_upload_tasks() -> int:
    """统计当前处于 ready_for_upload 的任务数；查询失败按 0 处理（不阻断调度）。"""
    try:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = ?",
                (TASK_STATES['READY_FOR_UPLOAD'],)
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception as exc:
        logger.debug(f"[下载背压] 统计准备上传任务数失败（按 0 处理）: {exc}")
        return 0


def _download_backpressure_should_block() -> tuple:
    """根据积压数与迟滞状态判断是否暂停新下载。返回 (是否阻断, 准备上传数量)。"""
    ready_count = _count_ready_for_upload_tasks()
    if _DOWNLOAD_BACKPRESSURE_BLOCKED[0]:
        if ready_count < DOWNLOAD_BACKPRESSURE_LOW:
            _DOWNLOAD_BACKPRESSURE_BLOCKED[0] = False
            logger.info(
                f"[下载背压] 准备上传 {ready_count} 个（< {DOWNLOAD_BACKPRESSURE_LOW}），自动恢复下载调度"
            )
            return False, ready_count
        return True, ready_count
    if ready_count >= DOWNLOAD_BACKPRESSURE_HIGH:
        _DOWNLOAD_BACKPRESSURE_BLOCKED[0] = True
        logger.info(
            f"[下载背压] 准备上传积压 {ready_count} 个（>= {DOWNLOAD_BACKPRESSURE_HIGH}），"
            "自动暂停下载（在跑的下载会自然结束，上传不受影响；积压降回 "
            f"< {DOWNLOAD_BACKPRESSURE_LOW} 时自动恢复）"
        )
        return True, ready_count
    return False, ready_count


# ---------------------------------------------------------------------------
# 全局「暂停上传」开关（与「暂停下载」对称，两个通道可独立启停）
# - 语义：已经在上传的任务自然跑完；不再启动新的上传。下载调度不受影响。
# - 状态持久化到 config.json（UPLOAD_PAUSED），重启服务后保持暂停。
# ---------------------------------------------------------------------------
_UPLOAD_PAUSE_LOCK = threading.Lock()
_upload_paused = False
_upload_pause_state_loaded = False


def _load_upload_pause_state():
    """首次访问时从配置文件读一次，避免依赖模块加载顺序。"""
    global _upload_paused, _upload_pause_state_loaded
    try:
        from .config_manager import load_config
        _upload_paused = bool(load_config().get('UPLOAD_PAUSED', False))
    except Exception as exc:  # 配置读不到时保持「未暂停」，不影响正常调度
        logger.debug(f"读取 UPLOAD_PAUSED 失败，按未暂停处理: {exc}")
    _upload_pause_state_loaded = True


def is_upload_paused():
    """当前是否处于「暂停上传」状态（含到点的定时暂停自动触发）。"""
    global _upload_pause_state_loaded
    if not _upload_pause_state_loaded:
        with _UPLOAD_PAUSE_LOCK:
            if not _upload_pause_state_loaded:
                _load_upload_pause_state()
    # 定时暂停懒检查：计划时间已到时在这里自动触发（幂等，代价是一次时间比较）
    try:
        _consume_scheduled_upload_pause_if_due()
    except Exception as exc:
        logger.debug(f"定时暂停上传到点检查异常（忽略）: {exc}")
    return bool(_upload_paused) or _restart_pause_marker_active()


def set_upload_paused(paused, persist=True):
    """切换「暂停上传」状态；persist=True 时同步写入 config.json。"""
    global _upload_paused, _upload_pause_state_loaded
    with _UPLOAD_PAUSE_LOCK:
        _upload_paused = bool(paused)
        _upload_pause_state_loaded = True
    if persist:
        try:
            from .config_manager import update_config
            update_config({'UPLOAD_PAUSED': bool(paused)})
        except Exception as exc:
            logger.warning(f"保存暂停上传状态失败（本次运行内存中的状态仍然生效）: {exc}")
    logger.info("上传调度：%s", "已暂停（在跑的上传会自然结束，不再启动新的上传）" if _upload_paused else "已恢复，继续启动上传任务")
    return _upload_paused


# ---------------------------------------------------------------------------
# 「定时暂停上传」：用户选定一个时间，到点后自动进入与手动「暂停上传」完全一致
# 的状态（在跑的上传自然跑完，不再启动新的上传；下载队列不受影响）。
# - 计划时间持久化到 config.json（UPLOAD_SCHEDULED_PAUSE_AT，ISO 字符串），
#   重启服务后仍然生效（超过计划时间后才首次检查会立即补触发）。
# - 到点检查挂在 is_upload_paused() 的懒检查上：pump_upload_queue 每 30 秒扫描、
#   每次上传收尾等高频路径都会调用它，无需独立定时线程也能可靠触发。
# - 手动「暂停上传 / 开始上传」不清除计划；需要取消请显式调用取消接口。
# ---------------------------------------------------------------------------
_UPLOAD_SCHEDULED_LOCK = threading.Lock()
_upload_scheduled_pause_at = None  # datetime 或 None
_upload_scheduled_state_loaded = False


def _load_scheduled_upload_pause_state():
    """首次访问时从配置文件读一次，避免依赖模块加载顺序。"""
    global _upload_scheduled_pause_at, _upload_scheduled_state_loaded
    _upload_scheduled_pause_at = None
    try:
        from datetime import datetime as _dt
        from .config_manager import load_config
        raw = load_config().get('UPLOAD_SCHEDULED_PAUSE_AT')
        if raw:
            _upload_scheduled_pause_at = _dt.fromisoformat(str(raw))
    except Exception as exc:  # 配置损坏时忽略计划，不影响正常调度
        logger.debug(f"读取 UPLOAD_SCHEDULED_PAUSE_AT 失败，忽略定时暂停计划: {exc}")
        _upload_scheduled_pause_at = None
    _upload_scheduled_state_loaded = True


def get_scheduled_upload_pause():
    """当前设定的定时暂停上传时间（datetime）或 None。"""
    global _upload_scheduled_state_loaded
    if not _upload_scheduled_state_loaded:
        with _UPLOAD_SCHEDULED_LOCK:
            if not _upload_scheduled_state_loaded:
                _load_scheduled_upload_pause_state()
    return _upload_scheduled_pause_at


def set_scheduled_upload_pause(at_dt):
    """设置/取消定时暂停上传时间。at_dt 传 datetime 设置计划，传 None 取消。"""
    global _upload_scheduled_pause_at, _upload_scheduled_state_loaded
    with _UPLOAD_SCHEDULED_LOCK:
        _upload_scheduled_pause_at = at_dt
        _upload_scheduled_state_loaded = True
    try:
        from .config_manager import update_config
        update_config({'UPLOAD_SCHEDULED_PAUSE_AT': at_dt.isoformat() if at_dt else None})
    except Exception as exc:
        logger.warning(f"保存定时暂停上传计划失败（本次运行内存中的状态仍然生效）: {exc}")
    if at_dt:
        logger.info(f"上传调度：将于 {at_dt.strftime('%Y-%m-%d %H:%M:%S')} 自动暂停上传（在跑的上传会自然跑完，不再启动新的上传）")
    else:
        logger.info("上传调度：已取消定时暂停上传计划")
    return _upload_scheduled_pause_at


def _consume_scheduled_upload_pause_if_due():
    """到点检查：计划时间已到则自动暂停上传并清除计划。返回是否触发。"""
    global _upload_scheduled_pause_at
    at_dt = get_scheduled_upload_pause()
    if at_dt is None:
        return False
    from datetime import datetime as _dt
    if _dt.now() < at_dt:
        return False
    # 到点了：先在锁内原子清除计划（防止并发线程重复触发），再执行暂停
    with _UPLOAD_SCHEDULED_LOCK:
        if _upload_scheduled_pause_at is None or _dt.now() < _upload_scheduled_pause_at:
            return False  # 计划已被其他线程处理或被改成了更晚的时间
        _upload_scheduled_pause_at = None
    try:
        from .config_manager import update_config
        update_config({'UPLOAD_SCHEDULED_PAUSE_AT': None})
    except Exception as exc:
        logger.debug(f"清除 UPLOAD_SCHEDULED_PAUSE_AT 失败（忽略）: {exc}")
    if not is_upload_paused():
        set_upload_paused(True)
        logger.info("定时暂停上传：计划时间已到，已自动暂停上传（在跑的上传会自然跑完，不再启动新的上传）")
    else:
        logger.info("定时暂停上传：计划时间已到，上传本就处于暂停状态，计划已清除")
    return True


# ---------------------------------------------------------------------------
# 单任务绕过全局暂停（「单独启动」）
# - 全局暂停下载/上传时，用户仍可对个别任务点「开始」：该任务加入绕过名单后，
#   流水线里的暂停检查点对它放行，其余任务照常被拦住。
# - 名单只存内存：任务线程收尾（process_task finally）时自动清除；
#   服务重启后名单为空，恢复为纯全局暂停语义。
# ---------------------------------------------------------------------------
_TASK_PAUSE_BYPASS_LOCK = threading.Lock()
_TASK_PAUSE_BYPASS = set()


def request_pause_bypass(task_id):
    """把任务加入「绕过全局暂停」名单（用户单独启动该任务时调用）。"""
    if not task_id:
        return False
    with _TASK_PAUSE_BYPASS_LOCK:
        _TASK_PAUSE_BYPASS.add(task_id)
    logger.info(f"任务 {task_id[:8]} 已加入单独启动名单（绕过全局暂停）")
    return True


def clear_pause_bypass(task_id):
    """把任务移出「绕过全局暂停」名单（幂等）。"""
    if not task_id:
        return False
    with _TASK_PAUSE_BYPASS_LOCK:
        return _TASK_PAUSE_BYPASS.discard(task_id) or True


def task_pause_bypass_active(task_id):
    """该任务是否被单独启动（绕过全局暂停）。"""
    if not task_id:
        return False
    with _TASK_PAUSE_BYPASS_LOCK:
        return task_id in _TASK_PAUSE_BYPASS


_TASK_CANCEL_FLAGS = {}
_TASK_CANCEL_LOCK = threading.Lock()
_ACTIVE_TASK_IDS = set()
_ACTIVE_TASKS_LOCK = threading.Lock()
_TASK_SCHEDULING_LOCK = threading.RLock()

def get_task_cancel_event(task_id):
    if not task_id:
        return None
    with _TASK_CANCEL_LOCK:
        event = _TASK_CANCEL_FLAGS.get(task_id)
        if not event:
            event = threading.Event()
            _TASK_CANCEL_FLAGS[task_id] = event
        return event

def request_task_cancel(task_id):
    event = get_task_cancel_event(task_id)
    if event:
        event.set()
    return event

def is_task_cancelled(task_id):
    if not task_id:
        return False
    with _TASK_CANCEL_LOCK:
        event = _TASK_CANCEL_FLAGS.get(task_id)
        return bool(event and event.is_set())

def clear_task_cancel(task_id, clear_flag=True):
    if not task_id or not clear_flag:
        return
    with _TASK_CANCEL_LOCK:
        _TASK_CANCEL_FLAGS.pop(task_id, None)

# 「暂停」标记：与取消标记共用一把锁。任务因取消而收尾时，若存在暂停标记
# 则落「已暂停」（可继续），否则才落「失败」。
_TASK_PAUSE_FLAGS = set()

def request_task_pause(task_id):
    if not task_id:
        return False
    with _TASK_CANCEL_LOCK:
        _TASK_PAUSE_FLAGS.add(task_id)
    return True

def is_task_pause_requested(task_id):
    if not task_id:
        return False
    with _TASK_CANCEL_LOCK:
        return task_id in _TASK_PAUSE_FLAGS

def clear_task_pause(task_id):
    if not task_id:
        return
    with _TASK_CANCEL_LOCK:
        _TASK_PAUSE_FLAGS.discard(task_id)

# 「并发让位」标记：并发上限被调小后，超出上限的任务会被中断。
# 与取消标记共用一把锁；任务收尾时若存在该标记，落「准备上传」并插队到队列最前面，
# 而不是落「失败」——用户只是把并发调小了，任务本身没出错。
_TASK_PREEMPT_FLAGS = set()

def request_task_preempt(task_id):
    if not task_id:
        return False
    with _TASK_CANCEL_LOCK:
        _TASK_PREEMPT_FLAGS.add(task_id)
    return True

def is_task_preempt_requested(task_id):
    if not task_id:
        return False
    with _TASK_CANCEL_LOCK:
        return task_id in _TASK_PREEMPT_FLAGS

def clear_task_preempt(task_id):
    if not task_id:
        return
    with _TASK_CANCEL_LOCK:
        _TASK_PREEMPT_FLAGS.discard(task_id)


# 最近一次执行「并发让位」的时间戳，用于给恢复逻辑一个短暂冷却期：
# 刚让位的线程可能还在收尾（子进程没被立刻杀掉），马上恢复会叠加出
# 「上限 1 却有好几个任务在跑」的假象，进而反复让位、反复恢复。
_PREEMPT_LAST_TS = 0.0
# 等待处理队列的排序指纹：顺序没变就不重复刷日志
_LAST_PENDING_ORDER_SIG = None


def task_has_downloaded_video(task):
    """任务是否已经有下载完成的成品视频（决定中断后该回「准备上传」还是「等待处理」）。"""
    path = (task or {}).get('video_path_local')
    return bool(str(path or '').strip())


def preempt_landing_status(task_id, task=None):
    """并发让位后任务的落点。

    已经下完成品 → 「准备上传」并插队，等配额恢复后直接上传；
    还没下载完 → 回「等待处理」队首，等配额恢复后从断点继续下载。
    不能让没视频的任务落到「准备上传」：那种任务永远传不上去，只会把上传队列塞满。
    """
    if task is None:
        try:
            task = get_task(task_id) or {}
        except Exception:
            task = {}
    if task_has_downloaded_video(task):
        return TASK_STATES['READY_FOR_UPLOAD']
    return TASK_STATES['PENDING']


def _mark_task_active(task_id: str) -> bool:
    if not task_id:
        return False
    with _ACTIVE_TASKS_LOCK:
        if task_id in _ACTIVE_TASK_IDS:
            return False
        _ACTIVE_TASK_IDS.add(task_id)
        return True

def _mark_task_inactive(task_id: str) -> None:
    if not task_id:
        return
    with _ACTIVE_TASKS_LOCK:
        _ACTIVE_TASK_IDS.discard(task_id)

def _is_task_active(task_id: str) -> bool:
    if not task_id:
        return False
    with _ACTIVE_TASKS_LOCK:
        return task_id in _ACTIVE_TASK_IDS

def is_task_active(task_id: str) -> bool:
    """公开接口：任务线程是否正在运行（含排队等待上传配额的阶段）。"""
    return _is_task_active(task_id)

def _get_active_task_ids() -> set:
    with _ACTIVE_TASKS_LOCK:
        return set(_ACTIVE_TASK_IDS)

def _raise_if_cancelled(task_id, task_logger=None):
    if is_task_cancelled(task_id):
        if task_logger:
            task_logger.info("检测到任务取消请求，终止任务执行")
        raise TaskCancelledError("任务已取消")

raise_if_cancelled = _raise_if_cancelled
is_task_cancel_requested = is_task_cancelled

os.makedirs(LOGS_DIR, exist_ok=True)
os.makedirs(DOWNLOADS_DIR, exist_ok=True)

TASK_STATES = {
    'PENDING': 'pending',
    'DOWNLOADING': 'downloading',
    'DOWNLOADED': 'downloaded',
    'ASR_TRANSCRIBING': 'asr_transcribing',
    'TRANSLATING_SUBTITLE': 'translating_subtitle',
    'ENCODING_VIDEO': 'encoding_video',
    'TRANSLATING': 'translating',
    'TAGGING': 'tagging',
    'PARTITIONING': 'partitioning',
    'MODERATING': 'moderating',
    'AWAITING_REVIEW': 'awaiting_manual_review',
    'SCHEDULED_UPLOAD': 'scheduled_upload',
    'READY_FOR_UPLOAD': 'ready_for_upload',
    'UPLOADING': 'uploading',
    'COMPLETED': 'completed',
    'FAILED': 'failed',
    'PAUSED': 'paused'
}

PROCESSING_STATES = [
    'fetching_info', 'info_fetched', TASK_STATES['TRANSLATING'], TASK_STATES['TAGGING'],
    TASK_STATES['PARTITIONING'], TASK_STATES['MODERATING'], TASK_STATES['DOWNLOADING'],
    TASK_STATES['DOWNLOADED'], TASK_STATES['ASR_TRANSCRIBING'], TASK_STATES['TRANSLATING_SUBTITLE'],
    TASK_STATES['ENCODING_VIDEO'], TASK_STATES['UPLOADING'],
]

# ---------------------------------------------------------------------------
# YouTube 限流退避
# 批量任务放开队列时容易在几十秒内打满请求，YouTube 会直接返回
# "This content isn't available, try again later. The current session has been
# rate-limited by YouTube for up to an hour"。此时任务不是真的坏了，等风控窗口
# 过去就能继续，所以退回 pending 并冷却，而不是落成 failed 让用户手工重试。
# 退避时长按命中次数递增；超过上限才真正判失败（避免无限排队）。
RATE_LIMIT_BACKOFF_MINUTES = (30, 45, 60, 90, 120)
RATE_LIMIT_MAX_ATTEMPTS = 5
_RATE_LIMIT_ATTEMPT_RE = re.compile(r'限流退避\s*(\d+)\s*/\s*(\d+)')

RATE_LIMIT_ERROR_SIGNALS = (
    'rate-limited by youtube',
    'rate limited by youtube',
    'rate-limit',
    'too many requests',
    'http error 429',
)


def is_rate_limited_error(text) -> bool:
    """判断错误文本是否是 YouTube 限流（风控）而不是内容真的不可用。"""
    lower = str(text or '').lower()
    return any(signal in lower for signal in RATE_LIMIT_ERROR_SIGNALS)


def _rate_limit_attempts(task) -> int:
    """已退避次数，从 error_message 里的「限流退避 n/m」标记解析。"""
    match = _RATE_LIMIT_ATTEMPT_RE.search(str((task or {}).get('error_message') or ''))
    if not match:
        return 0
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return 0


def _rate_limit_backoff_minutes(attempts) -> int:
    try:
        value = int(attempts or 1)
    except (TypeError, ValueError):
        value = 1
    index = min(max(value - 1, 0), len(RATE_LIMIT_BACKOFF_MINUTES) - 1)
    return RATE_LIMIT_BACKOFF_MINUTES[index]


def rate_limit_retry_ready(task) -> bool:
    """处于限流冷却期的任务是否已到期；非限流任务恒为 True。"""
    if str((task or {}).get('error_category') or '') != 'rate_limited':
        return True
    raw_at = str((task or {}).get('error_at') or '').strip()
    if not raw_at:
        return True
    try:
        hit_at = datetime.strptime(raw_at[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return True
    delay = _rate_limit_backoff_minutes(_rate_limit_attempts(task))
    return datetime.now() >= hit_at + timedelta(minutes=delay)


def mark_rate_limit_backoff(task_id, error_text, task_logger=None) -> bool:
    """把被限流的任务退回等待队列并冷却；超过重试上限返回 False（交给调用方判失败）。"""
    task = get_task(task_id) or {}
    attempts = _rate_limit_attempts(task) + 1
    if attempts > RATE_LIMIT_MAX_ATTEMPTS:
        return False
    delay = _rate_limit_backoff_minutes(attempts)
    message = (
        f"YouTube 限流退避 {attempts}/{RATE_LIMIT_MAX_ATTEMPTS}："
        f"约 {delay} 分钟后自动重试（原始错误: {str(error_text or '')[:120]}）"
    )
    update_task(
        task_id,
        status=TASK_STATES['PENDING'],
        error_message=message,
        error_category='rate_limited',
        error_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        upload_progress=None,
    )
    if task_logger:
        task_logger.warning(message)
    return True


def clear_rate_limit_backoff(task_id, task_logger=None):
    """任务重新跑起来/成功时清掉限流标记，避免下次误判为仍在冷却。"""
    task = get_task(task_id) or {}
    if str(task.get('error_category') or '') != 'rate_limited':
        return
    try:
        update_task(task_id, error_category=None, error_at=None, error_message=None, silent=True)
    except Exception as exc:
        if task_logger:
            task_logger.debug(f"清除限流退避标记失败（忽略）: {exc}")

PIPELINE_CHECKPOINT_FIELD = 'pipeline_checkpoint'
PIPELINE_STAGE_FETCH_INFO = 'fetch_info'
PIPELINE_STAGE_TRANSLATE_CONTENT = 'translate_content'
PIPELINE_STAGE_GENERATE_TAGS = 'generate_tags'
PIPELINE_STAGE_RECOMMEND_PARTITION = 'recommend_partition'
PIPELINE_STAGE_MODERATE_CONTENT = 'moderate_content'
PIPELINE_STAGE_DOWNLOAD_VIDEO = 'download_video'
PIPELINE_STAGE_TRANSLATE_SUBTITLE = 'translate_subtitle'
PIPELINE_STAGE_UPLOAD_TO_ACFUN = 'upload_to_acfun'

PIPELINE_STAGE_ORDER = [
    PIPELINE_STAGE_FETCH_INFO, PIPELINE_STAGE_TRANSLATE_CONTENT, PIPELINE_STAGE_GENERATE_TAGS,
    PIPELINE_STAGE_RECOMMEND_PARTITION, PIPELINE_STAGE_MODERATE_CONTENT, PIPELINE_STAGE_DOWNLOAD_VIDEO,
    PIPELINE_STAGE_TRANSLATE_SUBTITLE, PIPELINE_STAGE_UPLOAD_TO_ACFUN,
]

UPLOAD_TARGET_ACFUN = 'acfun'
UPLOAD_TARGET_BILIBILI = 'bilibili'
UPLOAD_TARGET_DOUYIN = 'douyin'
UPLOAD_TARGET_BOTH = 'both'
UPLOAD_TARGET_BILI_DOUYIN = 'bili_douyin'  # bilibili + 抖音 同时并行上传
VALID_UPLOAD_TARGETS = {
    UPLOAD_TARGET_ACFUN, UPLOAD_TARGET_BILIBILI, UPLOAD_TARGET_DOUYIN,
    UPLOAD_TARGET_BOTH, UPLOAD_TARGET_BILI_DOUYIN,
}

PARTITION_FIELD_MAP = {
    UPLOAD_TARGET_ACFUN: {'recommended': 'recommended_partition_id_acfun', 'selected': 'selected_partition_id_acfun'},
    UPLOAD_TARGET_BILIBILI: {'recommended': 'recommended_partition_id_bilibili', 'selected': 'selected_partition_id_bilibili'},
    # 抖音没有分区概念；映射到 AcFun 字段仅为了让分区推荐流程可跑通（推荐结果抖音上传不使用）
    UPLOAD_TARGET_DOUYIN: {'recommended': 'recommended_partition_id_acfun', 'selected': 'selected_partition_id_acfun'},
    # 含 bilibili 的组合用 B站分区字段
    UPLOAD_TARGET_BOTH: {'recommended': 'recommended_partition_id_bilibili', 'selected': 'selected_partition_id_bilibili'},
    UPLOAD_TARGET_BILI_DOUYIN: {'recommended': 'recommended_partition_id_bilibili', 'selected': 'selected_partition_id_bilibili'},
}

_RESUME_RECOVERY_DONE = False

def normalize_upload_target(upload_target):
    target = str(upload_target or '').strip().lower()
    if target not in VALID_UPLOAD_TARGETS:
        return UPLOAD_TARGET_ACFUN
    return target

def resolve_cookie_file_path(path_value, default_relative_path, service_name="Cookie", logger_obj=None, allow_json_txt_fallback=False):
    raw_path = str(path_value or default_relative_path or '').strip()
    if not raw_path:
        return ''
    app_root = get_app_root_dir()
    resolved_path = raw_path if os.path.isabs(raw_path) else os.path.join(app_root, raw_path)
    resolved_path = os.path.normpath(resolved_path)
    if os.path.exists(resolved_path):
        return resolved_path
    if not allow_json_txt_fallback:
        return resolved_path
    base, ext = os.path.splitext(resolved_path)
    ext_lower = ext.lower()
    if ext_lower == '.json':
        alt_candidates = [base + '.txt']
    elif ext_lower == '.txt':
        alt_candidates = [base + '.json']
    else:
        alt_candidates = [resolved_path + '.json', resolved_path + '.txt']
    for alt_path in alt_candidates:
        if not os.path.exists(alt_path):
            continue
        target_logger = logger_obj if logger_obj is not None else logger
        try:
            target_logger.warning(f"{service_name} Cookies路径 {resolved_path} 不存在，自动回退到兼容路径: {alt_path}")
        except Exception:
            pass
        return alt_path
    return resolved_path

def resolve_youtube_cookies_path(config, logger_obj=None):
    target_logger = logger_obj if logger_obj is not None else logger
    configured_path = str((config or {}).get('YOUTUBE_COOKIES_PATH', 'cookies/yt_cookies.txt') or '').strip()
    resolved_path = resolve_cookie_file_path(configured_path, 'cookies/yt_cookies.txt', service_name='YouTube', logger_obj=target_logger)
    if os.path.isfile(resolved_path):
        return resolved_path
    app_root = get_app_root_dir()
    file_name = os.path.basename(configured_path or 'yt_cookies.txt')
    legacy_candidates = [os.path.join(app_root, 'config', file_name)]
    if getattr(sys, 'frozen', False) and configured_path and not os.path.isabs(configured_path):
        legacy_candidates.append(os.path.join(app_root, '_internal', configured_path))
    normalized_target = os.path.normcase(os.path.normpath(resolved_path))
    seen = {normalized_target}
    for candidate in legacy_candidates:
        normalized_candidate = os.path.normcase(os.path.normpath(candidate))
        if normalized_candidate in seen:
            continue
        seen.add(normalized_candidate)
        if not os.path.isfile(candidate):
            continue
        target_logger.warning("配置的YouTube Cookies文件不存在，临时回退到旧版路径: %s；请重新上传或同步 Cookies 以迁移到配置路径。", candidate)
        return candidate
    target_logger.warning("指定的YouTube Cookies文件不存在: %s", resolved_path)
    return None

def _get_task_upload_target(task, fallback=UPLOAD_TARGET_ACFUN):
    if not task:
        return normalize_upload_target(fallback)
    task_target = task.get('upload_target')
    if not task_target:
        return normalize_upload_target(fallback)
    return normalize_upload_target(task_target)

def _task_has_upload_response(task, upload_target=None):
    if not task:
        return False
    target = normalize_upload_target(upload_target or task.get('upload_target'))
    if target == UPLOAD_TARGET_BOTH:
        return bool(task.get('acfun_upload_response')) and bool(task.get('bilibili_upload_response'))
    if target == UPLOAD_TARGET_BILI_DOUYIN:
        return bool(task.get('bilibili_upload_response')) and bool(task.get('douyin_upload_response'))
    if target == UPLOAD_TARGET_BILIBILI:
        return bool(task.get('bilibili_upload_response'))
    if target == UPLOAD_TARGET_DOUYIN:
        return bool(task.get('douyin_upload_response'))
    return bool(task.get('acfun_upload_response'))

def _task_has_platform_upload_response(task, platform):
    if not task:
        return False
    p = normalize_upload_target(platform)
    if p == UPLOAD_TARGET_BILIBILI:
        return bool(task.get('bilibili_upload_response'))
    if p == UPLOAD_TARGET_DOUYIN:
        return bool(task.get('douyin_upload_response'))
    return bool(task.get('acfun_upload_response'))

def _build_task_notification_payload(task, overrides=None) -> dict:
    merged_task = dict(task or {})
    if overrides:
        merged_task.update(overrides)
    return {
        'task_id': str(merged_task.get('id') or '').strip(),
        'youtube_url': str(merged_task.get('youtube_url') or '').strip(),
        'upload_target': normalize_upload_target(merged_task.get('upload_target')),
        'status': str(merged_task.get('status') or '').strip(),
        'video_title_original': str(merged_task.get('video_title_original') or '').strip(),
        'video_title_translated': str(merged_task.get('video_title_translated') or '').strip(),
        'error_message': str(merged_task.get('error_message') or '').strip(),
        'asr_warning_message': str(merged_task.get('asr_warning_message') or '').strip(),
        'subtitle_warning_message': str(merged_task.get('subtitle_warning_message') or '').strip(),
        'acfun_uploaded': bool(merged_task.get('acfun_upload_response')),
        'bilibili_uploaded': bool(merged_task.get('bilibili_upload_response')),
        'douyin_uploaded': bool(merged_task.get('douyin_upload_response')),
    }

def _get_upload_platforms_for_target(upload_target):
    target = normalize_upload_target(upload_target)
    if target == UPLOAD_TARGET_BOTH:
        return [UPLOAD_TARGET_ACFUN, UPLOAD_TARGET_BILIBILI]
    if target == UPLOAD_TARGET_BILI_DOUYIN:
        return [UPLOAD_TARGET_BILIBILI, UPLOAD_TARGET_DOUYIN]
    if target == UPLOAD_TARGET_BILIBILI:
        return [UPLOAD_TARGET_BILIBILI]
    if target == UPLOAD_TARGET_DOUYIN:
        return [UPLOAD_TARGET_DOUYIN]
    return [UPLOAD_TARGET_ACFUN]

def _get_effective_metadata_limits(upload_target):
    target = normalize_upload_target(upload_target)
    if target in (UPLOAD_TARGET_BILIBILI, UPLOAD_TARGET_BILI_DOUYIN):
        return {'title_limit': 80, 'description_limit': 2000}
    if target == UPLOAD_TARGET_DOUYIN:
        return {'title_limit': 55, 'description_limit': 1000}
    return {'title_limit': 50, 'description_limit': 1000}

def _get_pending_upload_platforms(task, upload_target=None):
    if not task:
        return []
    target = normalize_upload_target(upload_target or task.get('upload_target'))
    platforms = _get_upload_platforms_for_target(target)
    return [p for p in platforms if not _task_has_platform_upload_response(task, p)]

def _has_partial_upload_success(task, upload_target=None):
    if not task:
        return False
    target = normalize_upload_target(upload_target or task.get('upload_target'))
    platforms = _get_upload_platforms_for_target(target)
    if len(platforms) <= 1:
        return False
    has_success = any(_task_has_platform_upload_response(task, p) for p in platforms)
    has_pending = any(not _task_has_platform_upload_response(task, p) for p in platforms)
    return has_success and has_pending

def _get_partition_field_name(platform: str, field_type: str) -> str:
    p = normalize_upload_target(platform)
    return PARTITION_FIELD_MAP.get(p, PARTITION_FIELD_MAP[UPLOAD_TARGET_ACFUN]).get(field_type, '')

def _get_task_partition_id(task, platform, prefer_selected=True):
    if not task:
        return ''
    selected_field = _get_partition_field_name(platform, 'selected')
    recommended_field = _get_partition_field_name(platform, 'recommended')
    selected_value = str(task.get(selected_field) or '').strip()
    recommended_value = str(task.get(recommended_field) or '').strip()
    if prefer_selected:
        if selected_value: return selected_value
        if recommended_value: return recommended_value
    else:
        if recommended_value: return recommended_value
        if selected_value: return selected_value
    return ''

def _safe_json_loads(value, default):
    try:
        if value is None: return default
        if isinstance(value, (dict, list)): return value
        s = str(value).strip()
        if not s: return default
        return json.loads(s)
    except Exception:
        return default

def _normalize_tags_list(value):
    parsed = _safe_json_loads(value, [])
    if not isinstance(parsed, list): return []
    tags = []
    for tag in parsed:
        tag_text = str(tag or '').strip()
        if tag_text: tags.append(tag_text)
    return tags

def _as_bool(value):
    if isinstance(value, bool): return value
    if isinstance(value, (int, float)): return value != 0
    return str(value).strip().lower() in ('true', '1', 'on', 'yes')

def _as_int(value, default, minimum=None):
    try:
        result = int(str(value).strip()) if value is not None else int(default)
    except Exception:
        result = int(default)
    if minimum is not None: result = max(int(minimum), result)
    return result

def _normalize_task_text(value) -> str:
    return str(value or '').strip()

def _get_missing_required_translation_fields(task, config) -> list:
    if not task: return []
    missing_fields = []
    if _as_bool(config.get('TRANSLATE_TITLE', True)) and _normalize_task_text(task.get('video_title_original')):
        if not _normalize_task_text(task.get('video_title_translated')):
            missing_fields.append('title')
    if _as_bool(config.get('TRANSLATE_DESCRIPTION', True)) and _normalize_task_text(task.get('description_original')):
        if not _normalize_task_text(task.get('description_translated')):
            missing_fields.append('description')
    return missing_fields

def _build_missing_translation_review_message(field_names) -> str:
    labels = {'title': '标题', 'description': '简介'}
    normalized_fields = [str(f).strip() for f in (field_names or []) if f is not None and str(f).strip()]
    readable = [labels.get(f, f) for f in normalized_fields]
    if not readable: return "自动翻译未完成，任务已转入人工审核。"
    return f"自动翻译未完成：{'、'.join(readable)}仍缺少有效译文，任务已转入人工审核。"

SUBTITLE_QC_DISABLED = 'disabled'

def _is_asr_subtitle_artifact(task_id, subtitle_path) -> bool:
    try:
        name = os.path.basename(str(subtitle_path or '')).lower()
    except Exception:
        return False
    if not name: return False
    if name.startswith('asr_'): return True
    return name == f"asr_{str(task_id or '').lower()}.srt"

def _candidate_subtitle_paths(task, task_dir: str) -> list:
    paths = []
    if isinstance(task, dict):
        for key in ('subtitle_path_original', 'subtitle_path_translated'):
            value = str(task.get(key) or '').strip()
            if value: paths.append(value)
    for ext in ('.srt', '.vtt'):
        paths.append(os.path.join(task_dir, f"asr_{os.path.basename(task_dir)}{ext}"))
    try:
        for name in os.listdir(task_dir):
            if isinstance(name, str) and name.lower().endswith(('.srt', '.vtt')):
                paths.append(os.path.join(task_dir, name))
    except Exception:
        pass
    seen = set()
    unique_paths = []
    for path in paths:
        if path and path not in seen:
            seen.add(path)
            unique_paths.append(path)
    return unique_paths

def _is_asr_enabled(config: dict) -> bool:
    return _as_bool(config.get('SPEECH_RECOGNITION_ENABLED', False))

def _subtitle_block_reasons(config: dict, quality_state, qc_failed, *, qc_cleared: bool = False, qc_enabled=None, qc_reason=None) -> list:
    asr_blocks = _as_bool(config.get('ASR_FAILURE_BLOCKS_EMBED', True))
    if qc_enabled is None:
        qc_enabled = _as_bool(config.get('SUBTITLE_QC_ENABLED', True))
    qc_active = bool(qc_enabled)
    state = str(quality_state or '').strip().lower()
    qc_unavailable = str(qc_reason or '').strip().lower() == 'qc_unavailable'
    reasons = []
    if state == 'failed' and asr_blocks: reasons.append('asr_quality_failed')
    if qc_active and not qc_cleared:
        if qc_unavailable:
            if asr_blocks: reasons.append('subtitle_qc_rejected')
        elif _as_bool(qc_failed):
            reasons.append('subtitle_qc_rejected')
    if state == 'degraded' and asr_blocks and qc_active and not qc_cleared:
        reasons.append('asr_quality_degraded_without_strict_qc')
    return reasons

SUBTITLE_BLOCK_WARNING_MESSAGES = {
    'asr_quality_failed': 'asr_failed_block_embed',
    'asr_quality_degraded_without_strict_qc': 'asr_degraded_block_embed',
    'subtitle_qc_rejected': 'subtitle_qc_rejected',
    'qc_unavailable': 'qc_unavailable',
}

def _block_reason_to_warning(reason) -> str:
    return SUBTITLE_BLOCK_WARNING_MESSAGES.get(str(reason or '').strip(), 'asr_failed_block_embed')

SUBTITLE_BLOCK_WARNING_VALUES = frozenset(SUBTITLE_BLOCK_WARNING_MESSAGES.values())

def _is_subtitle_stage_rejected(task, config=None) -> bool:
    if not task: return False
    if config is None: return _subtitle_rejection_recorded_on_task(task)
    return not _subtitle_embed_allowed(config, task.get('subtitle_quality_state'), task.get('subtitle_qc_failed'), qc_reason=task.get('subtitle_qc_reason'))

def _subtitle_rejection_recorded_on_task(task) -> bool:
    if not task: return False
    if task.get('subtitle_qc_failed') == 1: return True
    if str(task.get('subtitle_quality_state') or '').strip().lower() == 'failed': return True
    warning = str(task.get('subtitle_warning_message') or '').strip().lower()
    return warning in SUBTITLE_BLOCK_WARNING_VALUES

def _subtitle_embed_allowed(config: dict, quality_state, qc_failed, *, qc_cleared: bool = False, qc_enabled=None, qc_reason=None, task_logger=None) -> bool:
    reasons = _subtitle_block_reasons(config, quality_state, qc_failed, qc_cleared=qc_cleared, qc_enabled=qc_enabled, qc_reason=qc_reason)
    if not reasons: return True
    if task_logger is not None:
        try:
            task_logger.warning("字幕烧录被门控拦截: quality_state=%s, qc_failed=%s, qc_cleared=%s, asr_blocks=%s, qc_enabled=%s, reasons=%s",
                str(quality_state or '').strip().lower() or 'ok', bool(_as_bool(qc_failed)), bool(qc_cleared),
                bool(_as_bool(config.get('ASR_FAILURE_BLOCKS_EMBED', True))), bool(_as_bool(config.get('SUBTITLE_QC_ENABLED', True)) if qc_enabled is None else qc_enabled), reasons)
        except Exception:
            pass
    return False

def _qc_result_allows_embed(qc_result, config) -> bool:
    if qc_result is True or qc_result is SUBTITLE_QC_DISABLED: return True
    if qc_result is None: return not _as_bool((config or {}).get('ASR_FAILURE_BLOCKS_EMBED', True))
    return False

def _parse_pipeline_checkpoint(raw_value):
    data = _safe_json_loads(raw_value, {})
    if not isinstance(data, dict): data = {}
    completed = data.get('completed', [])
    if not isinstance(completed, list): completed = []
    completed_set = {str(x) for x in completed if x and str(x) in set(PIPELINE_STAGE_ORDER)}
    return {'version': int(data.get('version', 1) or 1), 'completed': sorted(completed_set, key=lambda s: PIPELINE_STAGE_ORDER.index(s)), 'updated_at': data.get('updated_at')}

def _infer_completed_stages_from_task(task, config=None):
    if not task: return set()
    completed = set()
    if task.get('metadata_json_path_local') or task.get('video_title_original') or task.get('description_original'):
        completed.add(PIPELINE_STAGE_FETCH_INFO)
    # 仅当「原文已采集」且「按配置必需的翻译字段」全部存在有效译文时，才推断翻译阶段已完成。
    # 只看「任一非空」会把「标题有译文但简介为空」的历史半成品误判为已完成；
    # 只看「必需字段是否缺失」又会在原文尚未采集时（新任务刚创建、标题/简介都为空）把
    # 「暂无可译字段」误判为「翻译已完成」：检查点被持久化后，fetch_info 采集到原文就会
    # 跳过翻译，最终在 _ensure_required_translations_ready 处因译文缺失转入人工审核。
    # 因此必须先确认至少有一个原文存在，再判断译文是否齐全。
    has_source_text = bool(
        _normalize_task_text(task.get('video_title_original')) or
        _normalize_task_text(task.get('description_original'))
    )
    if has_source_text and not _get_missing_required_translation_fields(task, config if config is not None else {}):
        completed.add(PIPELINE_STAGE_TRANSLATE_CONTENT)
    if task.get('tags_generated') is not None:
        completed.add(PIPELINE_STAGE_GENERATE_TAGS)
    if (task.get('recommended_partition_id_acfun') or task.get('selected_partition_id_acfun') or task.get('recommended_partition_id_bilibili') or task.get('selected_partition_id_bilibili')):
        completed.add(PIPELINE_STAGE_RECOMMEND_PARTITION)
    if task.get('moderation_result') or task.get('status') == TASK_STATES['AWAITING_REVIEW']:
        completed.add(PIPELINE_STAGE_MODERATE_CONTENT)
    video_path = task.get('video_path_local')
    if task.get('status') == TASK_STATES['DOWNLOADED']:
        completed.add(PIPELINE_STAGE_DOWNLOAD_VIDEO)
    elif isinstance(video_path, str) and video_path and os.path.exists(video_path):
        completed.add(PIPELINE_STAGE_DOWNLOAD_VIDEO)
    subtitle_rejected = _is_subtitle_stage_rejected(task, config)
    subtitle_keys = ('subtitle_path_translated',) if subtitle_rejected else ('subtitle_path_original', 'subtitle_path_translated')
    for key in subtitle_keys:
        p = task.get(key)
        if isinstance(p, str) and p and os.path.exists(p):
            completed.add(PIPELINE_STAGE_TRANSLATE_SUBTITLE)
            break
    upload_target = _get_task_upload_target(task)
    if _task_has_upload_response(task, upload_target) or task.get('status') == TASK_STATES['COMPLETED']:
        completed.add(PIPELINE_STAGE_UPLOAD_TO_ACFUN)
    return completed

def _get_completed_stages(task, config=None):
    cp = _parse_pipeline_checkpoint(task.get(PIPELINE_CHECKPOINT_FIELD) if task else None)
    completed = set(cp.get('completed', []) or [])
    completed |= _infer_completed_stages_from_task(task, config)
    if _is_subtitle_stage_rejected(task, config):
        completed.discard(PIPELINE_STAGE_TRANSLATE_SUBTITLE)
    return completed

def _persist_pipeline_checkpoint(task_id, completed_stages):
    stages = [s for s in PIPELINE_STAGE_ORDER if s in set(completed_stages or set())]
    payload = {'version': 1, 'completed': stages, 'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    update_task(task_id, silent=True, **{PIPELINE_CHECKPOINT_FIELD: json.dumps(payload, ensure_ascii=False)})

def _mark_stage_done(task_id, completed_stages, stage):
    if stage in completed_stages: return completed_stages
    completed_stages = set(completed_stages or set())
    completed_stages.add(stage)
    _persist_pipeline_checkpoint(task_id, completed_stages)
    return completed_stages

def recover_interrupted_tasks_to_pending():
    processing_states = PROCESSING_STATES
    conn = get_db_connection()
    try:
        placeholders = ','.join(['?'] * len(processing_states))
        cursor = conn.execute(
            f'SELECT * FROM tasks WHERE status IN ({placeholders})',
            tuple(processing_states),
        )
        rows = cursor.fetchall() or []
        if not rows: return 0
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        recovered = 0
        to_upload = 0
        for row in rows:
            task_id = row['id']
            task_dict = dict(row)
            upload_target = normalize_upload_target(row['upload_target'])
            has_acfun_resp = bool(row['acfun_upload_response'])
            has_bilibili_resp = bool(row['bilibili_upload_response'])
            has_douyin_resp = bool(row['douyin_upload_response']) if 'douyin_upload_response' in row.keys() else False
            if upload_target == UPLOAD_TARGET_BOTH:
                has_upload_resp = has_acfun_resp and has_bilibili_resp
                has_partial_upload_resp = has_acfun_resp != has_bilibili_resp
            elif upload_target == UPLOAD_TARGET_BILI_DOUYIN:
                # 并行组合：一个平台成功、另一个未完成时，重新入队只补传未完成的平台
                # （_get_pending_upload_platforms 会按各自 response 过滤），而不是标记失败
                has_upload_resp = has_bilibili_resp and has_douyin_resp
                has_partial_upload_resp = False
            elif upload_target == UPLOAD_TARGET_BILIBILI:
                has_upload_resp = has_bilibili_resp
                has_partial_upload_resp = False
            elif upload_target == UPLOAD_TARGET_DOUYIN:
                has_upload_resp = has_douyin_resp
                has_partial_upload_resp = False
            else:
                has_upload_resp = has_acfun_resp
                has_partial_upload_resp = False
            # 把中断时的已下载比例固化下来：老任务只有 upload_progress 里的百分比文本，
            # 一旦被后续流程清空就再也算不出「下载了多少」，重启后排序会退化成原始顺序。
            progress_ratio = _download_progress_ratio({
                'video_path_local': row['video_path_local'],
                'download_progress': row['download_progress'],
                'status': row['status'],
                'upload_progress': row['upload_progress'],
            })
            ratio_value = progress_ratio if progress_ratio > 0 else None
            if has_upload_resp:
                conn.execute('UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?', (TASK_STATES['COMPLETED'], now_str, task_id))
                recovered += 1
                continue
            if has_partial_upload_resp:
                conn.execute('UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?', (TASK_STATES['FAILED'], now_str, task_id))
                recovered += 1
                continue
            # 上传中断 / 下载已完成只差上传：直接回上传队列（独立于下载并发），
            # 不能再落成 pending 去和下载任务抢「下载并发数量」配额。
            if row['status'] == TASK_STATES['UPLOADING'] or task_can_enter_upload_queue(task_dict):
                conn.execute(
                    '''UPDATE tasks SET status = ?, updated_at = ?, download_progress = COALESCE(download_progress, ?),
                       upload_progress = ?, error_message = NULL, error_at = NULL, preempted = 0,
                       queue_priority = 1, queue_position = NULL WHERE id = ?''',
                    (TASK_STATES['READY_FOR_UPLOAD'], now_str, ratio_value, QUEUE_WAITING_MARK, task_id),
                )
                recovered += 1
                to_upload += 1
                continue
            conn.execute('''UPDATE tasks SET status = ?, updated_at = ?, download_progress = COALESCE(download_progress, ?), subtitle_qc_failed = 0, subtitle_qc_reason = NULL, subtitle_qc_score = NULL, subtitle_qc_checked_at = NULL, subtitle_quality_state = NULL, asr_warning_message = NULL, subtitle_warning_message = NULL WHERE id = ?''', (TASK_STATES['PENDING'], now_str, ratio_value, task_id))
            recovered += 1
        conn.commit()
        if recovered:
            logger.info(f"断点续跑：已恢复 {recovered} 个处理中任务（其中 {to_upload} 个已下载完成、转入上传队列）")
        return recovered
    except Exception as e:
        logger.warning(f"断点续跑：恢复处理中任务失败（忽略）：{e}")
        return 0
    finally:
        conn.close()

def setup_logger(name):
    logger = logging.getLogger(name)
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        log_file = os.path.join(LOGS_DIR, f'{name}.log')
        file_handler = RotatingFileHandler(log_file, maxBytes=52428800, backupCount=20, encoding='utf-8')
        file_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        file_handler.setLevel(logging.INFO)
        logger.addHandler(file_handler)
        # 非阻塞控制台输出：控制台卡死时不阻塞任务线程（详见 modules/safe_logging.py）
        from modules.safe_logging import NonBlockingConsoleHandler
        console_handler = NonBlockingConsoleHandler()
        console_handler.setFormatter(file_formatter)
        console_handler.setLevel(logging.INFO)
        logger.addHandler(console_handler)
    return logger

logger = setup_logger('task_manager')

# ---------------------------------------------------------------------------
# AI 配置兜底
#
# TaskProcessor.config 是服务启动时的一份配置快照。历史上出现过快照里的
# OPENAI_API_KEY 变成空值（运行期某次局部配置刷新覆盖所致）的情况，结果
# 每个任务的标签生成 / 标题翻译都静默降级为「缺少OpenAI配置」，表面上
# 一切正常、实际 AI 功能全哑。这里做一层兜底：快照里没有密钥时，回退去
# 读磁盘上的 config/config.json，避免因为一份过期的快照废掉 AI 能力。
# ---------------------------------------------------------------------------
_OPENAI_CONFIG_KEYS = (
    'OPENAI_API_KEY',
    'OPENAI_BASE_URL',
    'OPENAI_MODEL_NAME',
    'OPENAI_THINKING_ENABLED',
    'OPENAI_TIMEOUT_SECONDS',
    'FALLBACK_OPENAI_API_KEY',
    'FALLBACK_OPENAI_BASE_URL',
    'FALLBACK_OPENAI_MODEL_NAME',
)
_OPENAI_BACKFILL_WARNED = False


def _backfill_openai_config(config):
    """补齐缺失的 AI 配置项。仅当快照里没有 API Key 时才读磁盘。"""
    global _OPENAI_BACKFILL_WARNED
    cfg = dict(config or {})
    if str(cfg.get('OPENAI_API_KEY') or '').strip():
        return cfg
    try:
        from modules.config_manager import load_config as _load_config_from_disk
        disk = _load_config_from_disk() or {}
    except Exception as exc:
        logger.warning(f"运行时配置缺少 OpenAI 密钥，且回读磁盘配置失败：{exc}")
        return cfg
    filled = []
    for key in _OPENAI_CONFIG_KEYS:
        if not str(cfg.get(key) or '').strip() and str(disk.get(key) or '').strip():
            cfg[key] = disk[key]
            filled.append(key)
    if 'OPENAI_API_KEY' in filled and not _OPENAI_BACKFILL_WARNED:
        _OPENAI_BACKFILL_WARNED = True
        logger.warning(
            "运行时配置快照缺少 OPENAI_API_KEY，已自动回退使用 config/config.json 中的最新值"
            "（建议排查运行期是否有残缺配置覆盖，或重启服务刷新配置快照）"
        )
    return cfg

_TASK_EVENT_SUBSCRIBERS = set()
_TASK_EVENT_LOCK = threading.Lock()
_TASK_EVENT_QUEUE_SIZE = 128

def register_task_updates_listener():
    listener_queue = queue.Queue(maxsize=_TASK_EVENT_QUEUE_SIZE)
    with _TASK_EVENT_LOCK: _TASK_EVENT_SUBSCRIBERS.add(listener_queue)
    return listener_queue

def unregister_task_updates_listener(listener_queue):
    with _TASK_EVENT_LOCK: _TASK_EVENT_SUBSCRIBERS.discard(listener_queue)

def _emit_task_event(event):
    with _TASK_EVENT_LOCK: subscribers = list(_TASK_EVENT_SUBSCRIBERS)
    for listener in subscribers:
        try: listener.put_nowait(event)
        except queue.Full:
            try: listener.get_nowait()
            except queue.Empty: pass
            try: listener.put_nowait(event)
            except queue.Full: continue

def publish_task_event(event_type='refresh', data=None):
    event_payload = {'type': event_type, 'data': data or {}, 'timestamp': datetime.utcnow().isoformat()}
    _emit_task_event(event_payload)

def setup_task_logger(task_id):
    log_file = os.path.join(LOGS_DIR, f'task_{task_id}.log')
    logger = logging.getLogger(f'task_{task_id}')
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        file_handler = RotatingFileHandler(log_file, maxBytes=52428800, backupCount=20, encoding='utf-8')
        file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        file_handler.setLevel(logging.INFO)
        logger.addHandler(file_handler)
        logger.propagate = False
    return logger

def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=DB_CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute(f'PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_MS}')
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA synchronous = NORMAL')
    except Exception: pass
    cursor = conn.cursor()
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        youtube_url TEXT NOT NULL,
        upload_target TEXT DEFAULT 'acfun',
        status TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        completed_at TIMESTAMP,
        video_title_original TEXT,
        video_title_translated TEXT,
        description_original TEXT,
        description_translated TEXT,
        tags_generated TEXT,
        recommended_partition_id TEXT,
        selected_partition_id TEXT,
        recommended_partition_id_acfun TEXT,
        selected_partition_id_acfun TEXT,
        recommended_partition_id_bilibili TEXT,
        selected_partition_id_bilibili TEXT,
        cover_path_local TEXT,
        video_path_local TEXT,
        subtitle_path_original TEXT,
        subtitle_path_translated TEXT,
        subtitle_language_detected TEXT,
        subtitle_qc_failed INTEGER DEFAULT 0,
        subtitle_qc_reason TEXT,
        subtitle_qc_score REAL,
        subtitle_qc_checked_at TIMESTAMP,
        metadata_json_path_local TEXT,
        moderation_result TEXT,
        error_message TEXT,
        error_at TIMESTAMP,
        error_category TEXT,
        pipeline_checkpoint TEXT,
        upload_progress TEXT,
        progress_speed REAL,
        download_progress REAL,
        stream_progress TEXT,
        preempted INTEGER DEFAULT 0,
        queue_priority INTEGER DEFAULT 0,
        acfun_upload_response TEXT,
        bilibili_upload_response TEXT,
        douyin_upload_response TEXT,
        asr_warning_message TEXT,
        subtitle_warning_message TEXT,
        subtitle_quality_state TEXT
    )
    ''')
    conn.commit()
    # 去重查询按 youtube_url 模糊匹配，建个索引让 500+ 条任务时也不至于全表扫
    try:
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_tasks_youtube_url ON tasks(youtube_url)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)')
        conn.commit()
    except Exception as e:
        logger.debug(f"创建任务索引失败（忽略）: {e}")
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS schema_migrations (
        migration_key TEXT PRIMARY KEY,
        applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS app_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    ''')
    conn.commit()
    try:
        cursor.execute("PRAGMA table_info(tasks)")
        columns = [row[1] for row in cursor.fetchall()]
        
        if 'completed_at' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN completed_at TIMESTAMP")
            logger.info("数据库升级：添加completed_at字段")
            conn.commit()

        if 'upload_progress' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN upload_progress TEXT")
            conn.commit()
        if 'progress_speed' not in columns:
            # 实时速率（bytes/s）：仅下载/上传阶段写入，用于任务列表展示 ↓/↑ 速度
            cursor.execute("ALTER TABLE tasks ADD COLUMN progress_speed REAL")
            logger.info("数据库升级：添加progress_speed字段")
            conn.commit()
        if 'download_progress' not in columns:
            # 已下载比例（0~1）：重启后按「下载得最多的先继续」排序，避免每次重启都从头排队
            cursor.execute("ALTER TABLE tasks ADD COLUMN download_progress REAL")
            logger.info("数据库升级：添加download_progress字段（已下载比例，重启后按进度续跑）")
            conn.commit()
        if 'stream_progress' not in columns:
            # DASH 双流各自百分比（JSON: {"video": 0~100, "audio": 0~100}），界面分两行显示
            cursor.execute("ALTER TABLE tasks ADD COLUMN stream_progress TEXT")
            logger.info("数据库升级：添加stream_progress字段（视频流/音频流各自下载百分比）")
            conn.commit()
        if 'upload_started_at' not in columns:
            # 上传开始时间：任务列表上传中显示「已耗时/剩余时间」用
            cursor.execute("ALTER TABLE tasks ADD COLUMN upload_started_at TIMESTAMP")
            logger.info("数据库升级：添加upload_started_at字段（上传开始时间）")
            conn.commit()
        if 'douyin_upload_response' not in columns:
            # 抖音投稿响应（JSON：发布结果/发布时间等）
            cursor.execute("ALTER TABLE tasks ADD COLUMN douyin_upload_response TEXT")
            logger.info("数据库升级：添加douyin_upload_response字段（抖音投稿响应）")
            conn.commit()
        # 老库回填（每次启动都补一遍缺的）：下载阶段把百分比写在 upload_progress 文本里
        # （如「63.5%」），这里搬进数值列，避免后续进度文本被清空后算不出已下载多少。
        try:
            percent_re = re.compile(r'(\d+(?:\.\d+)?)\s*%')
            updated = 0
            backfill_rows = cursor.execute(
                "SELECT id, upload_progress FROM tasks WHERE download_progress IS NULL "
                "AND instr(upload_progress, '%') > 0 AND status IN (?, ?, ?)",
                (TASK_STATES['PENDING'], TASK_STATES['PAUSED'], TASK_STATES['DOWNLOADING']),
            ).fetchall()
            for backfill in backfill_rows:
                match = percent_re.search(str(backfill[1] or ''))
                if not match:
                    continue
                try:
                    ratio = max(0.0, min(1.0, float(match.group(1)) / 100.0))
                except ValueError:
                    continue
                cursor.execute('UPDATE tasks SET download_progress = ? WHERE id = ?', (ratio, backfill[0]))
                updated += 1
            if updated:
                conn.commit()
                logger.info(f"数据库升级：回填 {updated} 个任务的已下载比例")
        except Exception as backfill_error:
            logger.debug(f"回填已下载比例失败（忽略）: {backfill_error}")
        # 已完成的任务必然下载过视频（删了本地文件也算）：补成 100%，
        # 这样任务列表里每条任务都能显示已下载比例，不会因为文件被删看起来像没下过。
        try:
            cursor.execute(
                "UPDATE tasks SET download_progress = 1.0 WHERE download_progress IS NULL AND status = ?",
                (TASK_STATES['COMPLETED'],),
            )
            if cursor.rowcount:
                conn.commit()
                logger.info(f"数据库升级：{cursor.rowcount} 个已完成任务标记为已下载 100%")
        except Exception as completed_backfill_error:
            logger.debug(f"回填已完成任务下载比例失败（忽略）: {completed_backfill_error}")
        if 'preempted' not in columns:
            # 并发让位标记：并发上限下调时被中断的任务，恢复时要先跑完处理流程再上传
            cursor.execute("ALTER TABLE tasks ADD COLUMN preempted INTEGER DEFAULT 0")
            logger.info("数据库升级：添加preempted字段（并发超限让位，稍后继续）")
            conn.commit()
        if 'queue_priority' not in columns:
            # 队列优先级：让位的任务插队到「准备上传」队列最前面
            cursor.execute("ALTER TABLE tasks ADD COLUMN queue_priority INTEGER DEFAULT 0")
            logger.info("数据库升级：添加queue_priority字段（队列插队排序）")
            conn.commit()
        if 'subtitle_qc_failed' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN subtitle_qc_failed INTEGER DEFAULT 0")
            conn.commit()
        if 'subtitle_qc_reason' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN subtitle_qc_reason TEXT")
            conn.commit()
        if 'subtitle_qc_score' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN subtitle_qc_score REAL")
            conn.commit()
        if 'subtitle_qc_checked_at' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN subtitle_qc_checked_at TIMESTAMP")
            conn.commit()
        if 'pipeline_checkpoint' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN pipeline_checkpoint TEXT")
            conn.commit()
        if 'error_category' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN error_category TEXT")
            cursor.execute("""UPDATE tasks SET error_category = ? WHERE status = ? AND error_category IS NULL AND (error_message LIKE '自动翻译失败%' OR error_message LIKE '自动翻译未完成%')""", (METADATA_TRANSLATION_ERROR_CATEGORY, TASK_STATES['AWAITING_REVIEW']))
            conn.commit()
        if 'upload_target' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN upload_target TEXT DEFAULT 'acfun'")
            conn.commit()
        if 'bilibili_upload_response' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN bilibili_upload_response TEXT")
            conn.commit()
        if 'recommended_partition_id_acfun' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN recommended_partition_id_acfun TEXT")
            conn.commit()
        if 'selected_partition_id_acfun' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN selected_partition_id_acfun TEXT")
            conn.commit()
        if 'recommended_partition_id_bilibili' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN recommended_partition_id_bilibili TEXT")
            conn.commit()
        if 'selected_partition_id_bilibili' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN selected_partition_id_bilibili TEXT")
            conn.commit()
        if 'scheduled_upload_at' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN scheduled_upload_at TEXT")
            logger.info("数据库升级：添加scheduled_upload_at字段（定时上传）")
            conn.commit()
        if 'queue_position' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN queue_position INTEGER")
            logger.info("数据库升级：添加queue_position字段（上传队列位次排序）")
            conn.commit()
        if 'source_name' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN source_name TEXT")
            logger.info("数据库升级：添加source_name字段（来源合集名，用于自动加入B站合集）")
            conn.commit()
        if 'upload_id' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN upload_id TEXT")
            logger.info("数据库升级：添加upload_id字段（上传后的稿件ID：BV号/AC号，供搜索与展示）")
            conn.commit()
        # upload_id 回填：从历史投稿响应 JSON 里提取 BV 号 / AC 号
        cursor.execute("SELECT 1 FROM schema_migrations WHERE migration_key = ? LIMIT 1", ('tasks_upload_id_backfill_v1',))
        if cursor.fetchone() is None:
            try:
                import json as _json
                rows = cursor.execute(
                    "SELECT id, bilibili_upload_response, acfun_upload_response FROM tasks "
                    "WHERE upload_id IS NULL OR TRIM(upload_id) = ''"
                ).fetchall()
                updated = 0
                for tid, bili_resp, ac_resp in rows:
                    up_id = ''
                    try:
                        if bili_resp:
                            data = _json.loads(bili_resp)
                            if isinstance(data, dict):
                                up_id = str(data.get('bvid') or '').strip()
                    except Exception:
                        pass
                    if not up_id:
                        try:
                            if ac_resp:
                                data = _json.loads(ac_resp)
                                if isinstance(data, dict):
                                    up_id = str(data.get('ac_number') or '').strip()
                        except Exception:
                            pass
                    if up_id:
                        cursor.execute("UPDATE tasks SET upload_id = ? WHERE id = ?", (up_id, tid))
                        updated += 1
                cursor.execute(
                    "INSERT OR IGNORE INTO schema_migrations (migration_key) VALUES (?)",
                    ('tasks_upload_id_backfill_v1',)
                )
                conn.commit()
                logger.info(f"数据库升级：upload_id 历史数据回填完成，共 {updated} 条")
            except Exception as exc:
                logger.warning(f"upload_id 回填失败（跳过）: {exc}")
                conn.rollback()
        cursor.execute("PRAGMA table_info(tasks)")
        columns = [row[1] for row in cursor.fetchall()]
        cursor.execute("SELECT 1 FROM schema_migrations WHERE migration_key = ? LIMIT 1", ('tasks_partition_backfill_v1',))
        partition_backfill_done = cursor.fetchone() is not None
        if not partition_backfill_done:
            try:
                if 'selected_partition_id' in columns and 'selected_partition_id_acfun' in columns:
                    cursor.execute("""UPDATE tasks SET selected_partition_id_acfun = selected_partition_id WHERE (upload_target = 'acfun' OR upload_target IS NULL OR TRIM(upload_target) = '') AND (selected_partition_id_acfun IS NULL OR TRIM(selected_partition_id_acfun) = '') AND selected_partition_id IS NOT NULL AND TRIM(selected_partition_id) <> ''""")
                if 'recommended_partition_id' in columns and 'recommended_partition_id_acfun' in columns:
                    cursor.execute("""UPDATE tasks SET recommended_partition_id_acfun = recommended_partition_id WHERE (upload_target = 'acfun' OR upload_target IS NULL OR TRIM(upload_target) = '') AND (recommended_partition_id_acfun IS NULL OR TRIM(recommended_partition_id_acfun) = '') AND recommended_partition_id IS NOT NULL AND TRIM(recommended_partition_id) <> ''""")
                if 'selected_partition_id' in columns and 'selected_partition_id_bilibili' in columns:
                    cursor.execute("""UPDATE tasks SET selected_partition_id_bilibili = selected_partition_id WHERE upload_target = 'bilibili' AND (selected_partition_id_bilibili IS NULL OR TRIM(selected_partition_id_bilibili) = '') AND selected_partition_id IS NOT NULL AND TRIM(selected_partition_id) <> ''""")
                if 'selected_partition_id' in columns:
                    if 'selected_partition_id_acfun' in columns:
                        cursor.execute("""UPDATE tasks SET selected_partition_id_acfun = selected_partition_id WHERE upload_target = 'both' AND (selected_partition_id_acfun IS NULL OR TRIM(selected_partition_id_acfun) = '') AND selected_partition_id IS NOT NULL AND TRIM(selected_partition_id) <> ''""")
                    if 'selected_partition_id_bilibili' in columns:
                        cursor.execute("""UPDATE tasks SET selected_partition_id_bilibili = selected_partition_id WHERE upload_target = 'both' AND (selected_partition_id_bilibili IS NULL OR TRIM(selected_partition_id_bilibili) = '') AND selected_partition_id IS NOT NULL AND TRIM(selected_partition_id) <> ''""")
                if 'recommended_partition_id' in columns and 'recommended_partition_id_bilibili' in columns:
                    cursor.execute("""UPDATE tasks SET recommended_partition_id_bilibili = recommended_partition_id WHERE upload_target = 'bilibili' AND (recommended_partition_id_bilibili IS NULL OR TRIM(recommended_partition_id_bilibili) = '') AND recommended_partition_id IS NOT NULL AND TRIM(recommended_partition_id) <> ''""")
                if 'recommended_partition_id' in columns:
                    if 'recommended_partition_id_acfun' in columns:
                        cursor.execute("""UPDATE tasks SET recommended_partition_id_acfun = recommended_partition_id WHERE upload_target = 'both' AND (recommended_partition_id_acfun IS NULL OR TRIM(recommended_partition_id_acfun) = '') AND recommended_partition_id IS NOT NULL AND TRIM(recommended_partition_id) <> ''""")
                    if 'recommended_partition_id_bilibili' in columns:
                        cursor.execute("""UPDATE tasks SET recommended_partition_id_bilibili = recommended_partition_id WHERE upload_target = 'both' AND (recommended_partition_id_bilibili IS NULL OR TRIM(recommended_partition_id_bilibili) = '') AND recommended_partition_id IS NOT NULL AND TRIM(recommended_partition_id) <> ''""")
                cursor.execute("INSERT OR IGNORE INTO schema_migrations (migration_key) VALUES (?)", ('tasks_partition_backfill_v1',))
                conn.commit()
                logger.info("数据库升级：历史任务分区字段回填迁移完成")
            except Exception as e2:
                conn.rollback()
                logger.warning("数据库升级：历史任务分区字段回填迁移失败，将在下次启动重试: %s", e2)
        else:
            logger.info("数据库升级：历史任务分区字段回填迁移已执行，跳过")
        if 'asr_warning_message' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN asr_warning_message TEXT")
            conn.commit()
        cursor.execute("PRAGMA table_info(tasks)")
        columns = [row[1] for row in cursor.fetchall()]
        if 'subtitle_warning_message' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN subtitle_warning_message TEXT")
            conn.commit()
        cursor.execute("PRAGMA table_info(tasks)")
        columns = [row[1] for row in cursor.fetchall()]
        if 'subtitle_quality_state' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN subtitle_quality_state TEXT")
            conn.commit()
        cursor.execute("PRAGMA table_info(tasks)")
        columns = [row[1] for row in cursor.fetchall()]
        if 'error_at' not in columns:
            cursor.execute("ALTER TABLE tasks ADD COLUMN error_at TIMESTAMP")
            # 老数据没有独立的失败时间，用 updated_at 兜底回填，保证每条失败原因前都有时间可显示
            cursor.execute("""UPDATE tasks SET error_at = updated_at WHERE error_message IS NOT NULL AND TRIM(error_message) <> '' AND error_at IS NULL""")
            conn.commit()
            logger.info("数据库升级：添加error_at字段（失败原因时间）")
        cursor.execute("SELECT 1 FROM schema_migrations WHERE migration_key = ? LIMIT 1", ('asr_warning_message_migrate_v1',))
        if cursor.fetchone() is None:
            try:
                _asr_warning_tokens = ('vad_low_coverage', 'vad_no_speech', 'vad_failed', 'asr_no_timestamps', 'asr_failed', 'vad_no_usable_window')
                for _token in _asr_warning_tokens:
                    cursor.execute("""UPDATE tasks SET asr_warning_message = TRIM(error_message), error_message = NULL WHERE (asr_warning_message IS NULL OR TRIM(asr_warning_message) = '') AND TRIM(error_message) = ?""", (_token,))
                cursor.execute("INSERT OR IGNORE INTO schema_migrations (migration_key) VALUES (?)", ('asr_warning_message_migrate_v1',))
                conn.commit()
                logger.info("数据库升级：ASR警告字段数据迁移完成")
            except Exception as _em:
                conn.rollback()
                logger.warning("数据库升级：ASR警告字段数据迁移失败: %s", _em)
        cursor.execute("UPDATE tasks SET upload_target = 'acfun' WHERE upload_target IS NULL OR TRIM(upload_target) = ''")
        conn.commit()
    except Exception as e:
        logger.warning(f"数据库升级检查失败（可能已是最新版本）: {e}")
    conn.close()
    logger.info("数据库初始化完成")

def get_db_path():
    return DB_PATH

def get_db_connection():
    conn = sqlite3.connect(DB_PATH, timeout=DB_CONNECT_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f'PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_MS}')
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA synchronous = NORMAL')
    except Exception as e:
        logger.debug(f"设置SQLite连接参数失败，将使用默认参数: {e}")
    return conn

_YOUTUBE_VIDEO_ID_PATTERNS = (
    re.compile(r'youtube\.com/(?:watch\?(?:[^#]*?&)?v=|shorts/|embed/|live/|v/)([A-Za-z0-9_-]{11})', re.IGNORECASE),
    re.compile(r'youtu\.be/([A-Za-z0-9_-]{11})', re.IGNORECASE),
)


def extract_youtube_video_id(youtube_url):
    """从各种 YouTube 链接里取出 11 位视频 ID，取不到返回空串。

    支持 watch?v= / youtu.be/ / shorts/ / embed/ / live/，也接受直接粘贴的裸 ID。
    去重靠它：同一个视频换个链接形式（带 t=、list= 参数或短链）也算同一个任务。
    """
    text = str(youtube_url or '').strip()
    if not text:
        return ''
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', text):
        return text
    for pattern in _YOUTUBE_VIDEO_ID_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1)
    return ''


def normalize_task_url(youtube_url):
    """把链接统一成 https://www.youtube.com/watch?v=<id>，作为任务列表里的标准写法。"""
    video_id = extract_youtube_video_id(youtube_url)
    if video_id:
        return f'https://www.youtube.com/watch?v={video_id}'
    return str(youtube_url or '').strip().rstrip('/')


def find_duplicate_task(youtube_url, exclude_task_id=None):
    """在任务列表（本地 sqlite）里查找同一个视频的已有任务，找到返回任务 dict。

    已完成任务的记录会一直保留在库里，所以这里能拦住“同一个视频重复添加”。
    """
    video_id = extract_youtube_video_id(youtube_url)
    normalized = normalize_task_url(youtube_url)
    if not video_id and not normalized:
        return None
    conn = get_db_connection()
    try:
        if video_id:
            rows = conn.execute(
                'SELECT * FROM tasks WHERE youtube_url LIKE ?', (f'%{video_id}%',)
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT * FROM tasks WHERE TRIM(youtube_url) = ?', (normalized,)
            ).fetchall()
        for row in rows:
            task = dict(row)
            if exclude_task_id and task.get('id') == exclude_task_id:
                continue
            if video_id:
                if extract_youtube_video_id(task.get('youtube_url')) == video_id:
                    return task
            elif str(task.get('youtube_url') or '').strip().rstrip('/') == normalized:
                return task
        return None
    except Exception as e:
        logger.warning(f"检查任务是否已存在失败（本次按新任务处理）: {e}")
        return None
    finally:
        conn.close()


def add_task(youtube_url, upload_target=None, source_name=None):
    # 任务列表（sqlite）里已有同一个视频就不再添加，只补真正不存在的新任务
    duplicate = find_duplicate_task(youtube_url)
    if duplicate:
        logger.info(
            f"任务已存在，跳过添加: {youtube_url}（已有任务 {str(duplicate.get('id'))[:8]}，"
            f"状态 {duplicate.get('status')}）"
        )
        return None
    youtube_url = normalize_task_url(youtube_url)
    task_id = str(uuid.uuid4())
    normalized_target = normalize_upload_target(upload_target)
    conn = get_db_connection()
    try:
        if not upload_target:
            try:
                from modules.config_manager import load_config
                cfg = load_config()
                normalized_target = normalize_upload_target(cfg.get('UPLOAD_TARGET_DEFAULT', UPLOAD_TARGET_ACFUN))
            except Exception:
                normalized_target = UPLOAD_TARGET_ACFUN
        if source_name:
            conn.execute('INSERT INTO tasks (id, youtube_url, upload_target, status, source_name) VALUES (?, ?, ?, ?, ?)',
                         (task_id, youtube_url, normalized_target, TASK_STATES['PENDING'], str(source_name).strip() or None))
        else:
            conn.execute('INSERT INTO tasks (id, youtube_url, upload_target, status) VALUES (?, ?, ?, ?)', (task_id, youtube_url, normalized_target, TASK_STATES['PENDING']))
        conn.commit()
        logger.info(f"新任务添加成功, ID: {task_id}, URL: {youtube_url}, 平台: {normalized_target}")
        try:
            from modules.config_manager import load_config
            config = load_config()
            processor = get_global_task_processor(config)
            if processor:
                import threading, time
                def delayed_trigger():
                    time.sleep(0.5)
                    processor._check_and_start_next_pending_task()
                threading.Thread(target=delayed_trigger, daemon=True).start()
                logger.info(f"已触发检查pending任务: {task_id}")
        except Exception as e:
            logger.warning(f"触发任务检查失败，但任务已成功添加: {str(e)}")
    except Exception as e:
        logger.error(f"添加任务失败: {str(e)}")
        task_id = None
    finally:
        conn.close()
    if task_id:
        publish_task_event('task_added', {'task_id': task_id})
        emit_notification_event(NotificationEvent(event_type=EVENT_TASK_ADDED, payload={'task_id': task_id, 'youtube_url': youtube_url, 'upload_target': normalized_target}))
    return task_id

_SPEED_UNIT_FACTORS = {
    'b/s': 1.0,
    'kb/s': 1000.0,
    'kib/s': 1024.0,
    'mb/s': 1000.0 ** 2,
    'mib/s': 1024.0 ** 2,
    'gb/s': 1000.0 ** 3,
    'gib/s': 1024.0 ** 3,
}


def parse_speed_text(value):
    """把 yt-dlp 输出的速度文本（如 "1.23MiB/s"）转换成 bytes/s。

    解析不出来（"---"、"N/A"、空值等）时返回 None，调用方据此清空速度显示。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number > 0 else None
    text = str(value).strip().replace(' ', '')
    if not text or text.lower() in {'---', '--', '-', 'n/a', 'none', 'unknown', '0b/s'}:
        return None
    match = re.match(r'^([0-9]+(?:\.[0-9]+)?)([KMGTP]?i?B)/s$', text, re.IGNORECASE)
    if not match:
        return None
    factor = _SPEED_UNIT_FACTORS.get((match.group(2) or 'B').lower() + '/s')
    if not factor:
        return None
    speed = float(match.group(1)) * factor
    return speed if speed > 0 else None


def format_speed(value):
    """bytes/s -> 人类可读文本（"3.4 MB/s"）；无效值返回空串。"""
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return ''
    if not math.isfinite(speed) or speed <= 0:
        return ''
    for factor, unit in ((1024.0 ** 3, 'GB/s'), (1024.0 ** 2, 'MB/s'), (1024.0, 'KB/s')):
        if speed >= factor:
            return f'{speed / factor:.1f} {unit}'
    return f'{speed:.0f} B/s'


class SpeedEstimator:
    """按进度增量估算瞬时传输速度（bytes/s），带指数平滑，避免数字来回跳。

    下载阶段 yt-dlp 会直接给出速度，不需要它；上传阶段（B站/AcFun 分块）只有
    百分比或分块字节数，用它按「增量 / 耗时」算出速度。
    """

    def __init__(self, total_bytes=None, smooth=0.35, min_interval=0.5):
        self.total_bytes = float(total_bytes) if total_bytes else None
        self.smooth = smooth
        self.min_interval = min_interval
        self._last_time = None
        self._last_bytes = 0.0
        self._speed = None

    @property
    def speed(self):
        return self._speed

    def record_bytes(self, transferred_bytes, now=None):
        now = time.time() if now is None else now
        try:
            transferred = float(transferred_bytes)
        except (TypeError, ValueError):
            return self._speed
        if self._last_time is None:
            self._last_time = now
            self._last_bytes = transferred
            return None
        elapsed = now - self._last_time
        delta = transferred - self._last_bytes
        # 采样间隔太短会让速度抖动，直接沿用上一次的值
        if elapsed < self.min_interval:
            return self._speed
        if delta < 0:  # 进度回退（换阶段/换文件）时重新计数
            self._last_time = now
            self._last_bytes = transferred
            return self._speed
        self._last_time = now
        self._last_bytes = transferred
        instant = delta / elapsed
        if self._speed is None or self._speed <= 0:
            self._speed = instant
        else:
            self._speed = self._speed * (1 - self.smooth) + instant * self.smooth
        return self._speed

    def record_percent(self, percent, total_bytes=None, now=None):
        total = self.total_bytes if total_bytes is None else float(total_bytes or 0)
        if not total:
            return self._speed
        try:
            percent_value = float(percent)
        except (TypeError, ValueError):
            return self._speed
        return self.record_bytes(total * max(0.0, percent_value) / 100.0, now=now)


def update_task(task_id, silent=False, suppress_notification=False, **kwargs):
    if not kwargs:
        return False
    # 并发让位中的任务如果当场报「失败」，按有没有下完成品决定落点：
    # 有成品 → 准备上传插队；没成品 → 回等待处理队首重新排队，
    # 绝不能落到「准备上传」——没有视频的任务永远传不上去。
    if is_task_preempt_requested(task_id) and kwargs.get('status') == TASK_STATES['FAILED']:
        if preempt_landing_status(task_id) == TASK_STATES['READY_FOR_UPLOAD']:
            kwargs['status'] = TASK_STATES['READY_FOR_UPLOAD']
            kwargs['preempted'] = 1
            kwargs['queue_priority'] = 1
            kwargs.setdefault('upload_progress', QUEUE_PREEMPT_MARK)
        else:
            kwargs['status'] = TASK_STATES['PENDING']
            kwargs['preempted'] = 0
            kwargs['queue_priority'] = 1
            kwargs['upload_progress'] = None
        kwargs['error_message'] = None
        # 这一轮让位已经落地，标记必须清掉：否则后续真正失败还会被改成排队，永远退不出来
        clear_task_preempt(task_id)
    status_changed = 'status' in kwargs
    new_status = kwargs.get('status') if status_changed else None
    kwargs['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # 「失败原因」前面要显示日志生成时间：显式写入/清空错误信息时同步维护，
    # 只把状态切到 failed 而没带错误文本时，用本次更新时间兜底。
    if 'error_message' in kwargs:
        _err_text = kwargs.get('error_message')
        kwargs['error_at'] = kwargs['updated_at'] if (_err_text is not None and str(_err_text).strip()) else None
    elif new_status == TASK_STATES['FAILED']:
        kwargs['error_at'] = kwargs['updated_at']
    
    if kwargs.get('status') == TASK_STATES['COMPLETED']:
        kwargs['completed_at'] = kwargs['updated_at']

    # 进度更新默认不带速度：只有下载/上传阶段会显式传 progress_speed。
    # 只有状态明确切到「非传输阶段」时才清空，避免同一次上传里偶发的纯文本进度
    # 更新（如「正在启动上传…」）把刚算出来的速度抹掉，导致界面上时有时无。
    if 'upload_progress' in kwargs and 'progress_speed' not in kwargs:
        new_status = kwargs.get('status')
        if new_status is not None and new_status not in (TASK_STATES['DOWNLOADING'], TASK_STATES['UPLOADING']):
            kwargs['progress_speed'] = None

    ALLOWED_COLUMNS = {
        'youtube_url': 'youtube_url = ?',
        'upload_target': 'upload_target = ?',
        'status': 'status = ?',
        'created_at': 'created_at = ?',
        'updated_at': 'updated_at = ?',
        'completed_at': 'completed_at = ?',
        'video_title_original': 'video_title_original = ?',
        'video_title_translated': 'video_title_translated = ?',
        'description_original': 'description_original = ?',
        'description_translated': 'description_translated = ?',
        'tags_generated': 'tags_generated = ?',
        'recommended_partition_id': 'recommended_partition_id = ?',
        'selected_partition_id': 'selected_partition_id = ?',
        'recommended_partition_id_acfun': 'recommended_partition_id_acfun = ?',
        'selected_partition_id_acfun': 'selected_partition_id_acfun = ?',
        'recommended_partition_id_bilibili': 'recommended_partition_id_bilibili = ?',
        'selected_partition_id_bilibili': 'selected_partition_id_bilibili = ?',
        'cover_path_local': 'cover_path_local = ?',
        'video_path_local': 'video_path_local = ?',
        'subtitle_path_original': 'subtitle_path_original = ?',
        'subtitle_path_translated': 'subtitle_path_translated = ?',
        'subtitle_language_detected': 'subtitle_language_detected = ?',
        'subtitle_qc_failed': 'subtitle_qc_failed = ?',
        'subtitle_qc_reason': 'subtitle_qc_reason = ?',
        'subtitle_qc_score': 'subtitle_qc_score = ?',
        'subtitle_qc_checked_at': 'subtitle_qc_checked_at = ?',
        'metadata_json_path_local': 'metadata_json_path_local = ?',
        'moderation_result': 'moderation_result = ?',
        'error_message': 'error_message = ?',
        'error_at': 'error_at = ?',
        'error_category': 'error_category = ?',
        'pipeline_checkpoint': 'pipeline_checkpoint = ?',
        'upload_progress': 'upload_progress = ?',
        'upload_started_at': 'upload_started_at = ?',
        'preempted': 'preempted = ?',
        'queue_priority': 'queue_priority = ?',
        'queue_position': 'queue_position = ?',
        'progress_speed': 'progress_speed = ?',
        'download_progress': 'download_progress = ?',
        'stream_progress': 'stream_progress = ?',
        'scheduled_upload_at': 'scheduled_upload_at = ?',
        'acfun_upload_response': 'acfun_upload_response = ?',
        'bilibili_upload_response': 'bilibili_upload_response = ?',
        'douyin_upload_response': 'douyin_upload_response = ?',
        'asr_warning_message': 'asr_warning_message = ?',
        'subtitle_warning_message': 'subtitle_warning_message = ?',
        'subtitle_quality_state': 'subtitle_quality_state = ?',
        'source_name': 'source_name = ?',
        'upload_id': 'upload_id = ?',
    }
    filtered_items = [(k, v) for k, v in kwargs.items() if k in ALLOWED_COLUMNS]
    filtered_kwargs = dict(filtered_items)
    if not filtered_kwargs:
        return False
    set_clause = ', '.join(ALLOWED_COLUMNS[key] for key, _ in filtered_items)
    values = [value for _, value in filtered_items]
    values.append(task_id)
    conn = get_db_connection()
    try:
        for attempt in range(1, DB_WRITE_RETRY_TIMES + 1):
            try:
                existing_row = conn.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
                existing_task = dict(existing_row) if existing_row else None
                previous_status = existing_task.get('status') if existing_task else None
                # 首次进入上传阶段时记录上传开始时间（任务列表「已耗时/剩余时间」展示用）；
                # 已在上传中（如纯进度更新）不重置；离开上传阶段时清掉，避免残留误导下次统计
                if new_status == TASK_STATES['UPLOADING'] and previous_status != TASK_STATES['UPLOADING'] and 'upload_started_at' not in filtered_kwargs:
                    filtered_kwargs['upload_started_at'] = kwargs['updated_at']
                    set_clause += ', upload_started_at = ?'
                    values.insert(-1, kwargs['updated_at'])
                elif new_status is not None and new_status != TASK_STATES['UPLOADING'] and previous_status == TASK_STATES['UPLOADING'] and 'upload_started_at' not in filtered_kwargs:
                    filtered_kwargs['upload_started_at'] = None
                    set_clause += ', upload_started_at = ?'
                    values.insert(-1, None)
                conn.execute(f'UPDATE tasks SET {set_clause} WHERE id = ?', values)
                conn.commit()
                event_type = 'task_updated'
                event_payload = {'task_id': task_id, 'status': filtered_kwargs.get('status')}
                changed_fields = {key for key in filtered_kwargs.keys() if key != 'updated_at'}
                if changed_fields and changed_fields <= {'upload_progress', 'progress_speed', 'download_progress', 'stream_progress'}:
                    current_status = filtered_kwargs.get('status')
                    if current_status is None:
                        try:
                            row = conn.execute('SELECT status FROM tasks WHERE id = ?', (task_id,)).fetchone()
                            current_status = row['status'] if row else None
                        except Exception: current_status = None
                    event_type = 'task_progress'
                    event_payload = {
                        'task_id': task_id,
                        'status': current_status,
                        'upload_progress': filtered_kwargs.get('upload_progress'),
                        'progress_speed': filtered_kwargs.get('progress_speed'),
                        'download_progress': filtered_kwargs.get('download_progress'),
                        'stream_progress': filtered_kwargs.get('stream_progress'),
                        'updated_at': filtered_kwargs.get('updated_at'),
                    }
                publish_task_event(event_type, event_payload)
                if (not suppress_notification) and status_changed and previous_status != filtered_kwargs.get('status') and filtered_kwargs.get('status') in (TASK_STATES['COMPLETED'], TASK_STATES['FAILED']):
                    merged_task = dict(existing_task or {})
                    merged_task.update(filtered_kwargs)
                    merged_task['id'] = task_id
                    emit_notification_event(NotificationEvent(event_type=(EVENT_TASK_COMPLETED if filtered_kwargs.get('status') == TASK_STATES['COMPLETED'] else EVENT_TASK_FAILED), payload=_build_task_notification_payload(merged_task, overrides={'previous_status': previous_status})))
                if not silent:
                    logger.info(f"任务 {task_id} 更新成功: {filtered_kwargs}")
                return True
            except sqlite3.OperationalError as e:
                err_msg = str(e).lower()
                is_locked = ('database is locked' in err_msg or 'database is busy' in err_msg or 'locked' in err_msg or 'busy' in err_msg)
                if is_locked and attempt < DB_WRITE_RETRY_TIMES:
                    try: conn.rollback()
                    except Exception: pass
                    time.sleep(DB_WRITE_RETRY_SLEEP_SECONDS * attempt)
                    continue
                logger.error(f"更新任务 {task_id} 失败 (attempt={attempt}/{DB_WRITE_RETRY_TIMES}): {str(e)}")
                return False
            except Exception as e:
                logger.error(f"更新任务 {task_id} 失败: {str(e)}")
                return False
    finally:
        conn.close()

def _mark_failed_unless_interrupted(task_id, error_message, **kwargs):
    """失败落库守卫：任务正被用户「暂停/停止」或「并发让位」中断时，
    上传 SDK 抛出的网络类异常只是中断的伴生结果，不能覆盖成「失败」。

    否则会出现：用户点暂停 → 界面先显示「已暂停」→ SDK 超时后异常被当成
    普通失败落库 → 任务又变成「失败」。
    命中中断时跳过 FAILED 标记，交给统一收尾（finalize_cancelled_task 按标记落状态）。
    """
    if is_task_cancelled(task_id) or is_task_pause_requested(task_id) or is_task_preempt_requested(task_id):
        logger.info(f"任务 {task_id} 正被暂停/停止/让位中断，忽略失败标记: {error_message}")
        return
    update_task(task_id, status=TASK_STATES['FAILED'], error_message=error_message, **kwargs)


def finalize_cancelled_task(task_id, message="任务已取消", silent=False):
    """任务被中断后的统一收尾。

    用户点「暂停」时进程同样走取消流程，靠暂停标记区分最终状态：
    有暂停标记 → 已暂停（保留断点、可继续）；
    有并发让位标记 → 准备上传（插队到队列最前面，等有配额了先跑它）；
    否则 → 失败。
    """
    if is_task_preempt_requested(task_id):
        clear_task_preempt(task_id)
        landing = preempt_landing_status(task_id)
        if landing == TASK_STATES['READY_FOR_UPLOAD']:
            update_task(
                task_id,
                status=TASK_STATES['READY_FOR_UPLOAD'],
                error_message=None,
                upload_progress=QUEUE_PREEMPT_MARK,
                preempted=1,
                queue_priority=1,
                suppress_notification=True,
                silent=silent,
            )
            logger.info(f"任务 {task_id} 因并发上限下调让位，已转入上传队列最前面")
        else:
            # 还没下载完：不能进上传队列（没视频传不上去），回等待处理队首继续
            update_task(
                task_id,
                status=TASK_STATES['PENDING'],
                error_message=None,
                upload_progress=None,
                preempted=0,
                queue_priority=1,
                suppress_notification=True,
                silent=silent,
            )
            logger.info(f"任务 {task_id} 因并发上限下调让位，已回到等待处理队首（未下载完成）")
        return landing
    if is_task_pause_requested(task_id):
        clear_task_pause(task_id)
        # 上传阶段被暂停：保留最后的上传比例文本（如「63.4%」），首页/列表才能显示
        # 「上传 xx%（已中断）」；下载阶段被暂停照旧清空——那里的百分比是下载比例，语义不同。
        _keep_upload_progress = None
        try:
            _cur = get_task(task_id) or {}
            if float(_cur.get('download_progress') or 0) >= 1.0:
                _keep_upload_progress = _cur.get('upload_progress')
        except Exception:
            _keep_upload_progress = None
        update_task(
            task_id,
            status=TASK_STATES['PAUSED'],
            error_message=None,
            upload_progress=_keep_upload_progress,
            suppress_notification=True,
            silent=silent,
        )
        logger.info(f"任务 {task_id} 已暂停（等待用户继续）")
        return TASK_STATES['PAUSED']
    # 上传阶段被「停止」：同样保留上传比例，供界面展示中断前进度
    _keep_upload_progress_failed = None
    try:
        _cur = get_task(task_id) or {}
        if float(_cur.get('download_progress') or 0) >= 1.0:
            _keep_upload_progress_failed = _cur.get('upload_progress')
    except Exception:
        _keep_upload_progress_failed = None
    update_task(
        task_id,
        status=TASK_STATES['FAILED'],
        error_message=message,
        upload_progress=_keep_upload_progress_failed,
        silent=silent,
    )
    return TASK_STATES['FAILED']


# 可以「让位」的状态：处理流程正在跑，且中断后能从断点继续。
# 不含 uploading（上传走独立配额，中断代价大）与 ready_for_upload（本来就在队列里）。
PREEMPTABLE_STATES = [
    'fetching_info', 'info_fetched', TASK_STATES['TRANSLATING'], TASK_STATES['TAGGING'],
    TASK_STATES['PARTITIONING'], TASK_STATES['MODERATING'], TASK_STATES['DOWNLOADING'],
    TASK_STATES['DOWNLOADED'], TASK_STATES['ASR_TRANSCRIBING'],
    TASK_STATES['TRANSLATING_SUBTITLE'], TASK_STATES['ENCODING_VIDEO'],
]


def preempt_excess_running_tasks(limit, reason='并发上限下调', only_active=False):
    """把超出并发上限的正在处理的任务转入「准备上传」队列最前面。

    并发上限调小时不能只改数字：已经在跑的任务比新上限多，就得有人让出配额。
    这里保留最早创建（跑得最久、通常离完成最近）的任务继续处理，让后进来的
    先让位——它们已经写了断点，等有配额时从队列最前面接着跑。

    only_active=True 时只统计真正还有工作线程在跑的任务，用于「实际运行数超过
    上限」的自愈场景，避免把数据库里遗留的僵尸状态误判成正在运行。
    """
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        return []
    active_ids = _get_active_task_ids() if only_active else None
    scan_states = list(PREEMPTABLE_STATES)
    if only_active:
        # 刚被调度、已经占住配额但还没写「下载中」的任务同样要能识别出来
        scan_states.append(TASK_STATES['PENDING'])
    running = []
    seen = set()
    try:
        for state in scan_states:
            for task in get_tasks_by_status(state):
                tid = task.get('id')
                if not tid or tid in seen:
                    continue
                if only_active and tid not in active_ids:
                    continue
                # 已经让位过的任务不要再让一次，否则会一直原地打转
                if int(task.get('preempted') or 0) == 1:
                    continue
                seen.add(tid)
                running.append(task)
    except Exception as e:
        logger.warning(f"[并发让位] 统计正在处理的任务失败，本次不改动运行中的任务: {e}")
        return []
    if len(running) <= limit:
        return []
    running.sort(key=lambda t: (t.get('created_at') or '', t.get('id') or ''))
    excess = running[limit:]
    moved = []
    global _PREEMPT_LAST_TS
    for idx, task in enumerate(excess, start=1):
        tid = task.get('id')
        if not tid:
            continue
        try:
            landing = preempt_landing_status(tid, task)
            # 先打标记再取消：收尾时据此落「准备上传 / 等待处理」而不是「失败」
            request_task_preempt(tid)
            request_task_cancel(tid)
            terminated = False
            try:
                terminated = bool(terminate_active_process(tid))
            except Exception:
                pass
            if landing == TASK_STATES['READY_FOR_UPLOAD']:
                update_task(
                    tid,
                    status=landing,
                    error_message=None,
                    upload_progress=f"{QUEUE_PREEMPT_MARK}（第 {idx} 位）…",
                    preempted=1,
                    queue_priority=1,
                    queue_position=idx,
                    suppress_notification=True,
                )
            else:
                # 还没下载完：回等待处理队首，配额恢复后从断点继续，别塞进上传队列
                update_task(
                    tid,
                    status=landing,
                    error_message=None,
                    upload_progress=None,
                    preempted=0,
                    queue_priority=1,
                    queue_position=None,
                    suppress_notification=True,
                )
            moved.append(tid)
            logger.info(
                f"[并发让位] 任务 {tid[:8]}（原状态 {task.get('status')}）让出并发配额，"
                f"转入{('准备上传队列第 %d 位' % idx) if landing == TASK_STATES['READY_FOR_UPLOAD'] else '等待处理队首'}"
                f"，子进程终止={terminated}。原因：{reason}"
            )
        except Exception as e:
            clear_task_preempt(tid)
            logger.warning(f"[并发让位] 任务 {tid} 让位失败: {e}")
    if moved:
        _PREEMPT_LAST_TS = time.time()
        try:
            _refresh_queue_positions()
        except Exception:
            pass
    return moved


def count_active_processing_tasks():
    """当前真正有工作线程、且处于「可让位处理阶段」的任务数。"""
    active_ids = _get_active_task_ids()
    if not active_ids:
        return 0
    count = 0
    seen = set()
    try:
        for state in list(PREEMPTABLE_STATES) + [TASK_STATES['PENDING']]:
            for task in get_tasks_by_status(state):
                tid = task.get('id')
                if tid and tid in active_ids and tid not in seen:
                    seen.add(tid)
                    count += 1
    except Exception:
        pass
    return count


def count_pending_preempted_tasks():
    """当前还在队列里等配额的「并发让位」任务数（用于给设置页提示）。"""
    conn = get_db_connection()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = ? AND COALESCE(preempted, 0) = 1",
            (TASK_STATES['READY_FOR_UPLOAD'],)
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0
    finally:
        conn.close()


def repair_video_less_ready_tasks():
    """修掉「准备上传但没有本地视频」的历史垃圾任务。

    这类任务多半是并发让位时把还没下载完的任务直接标成了准备上传：它们没有成品
    视频，永远传不上去，却长期占着上传队列，导致真正下载好的任务排到几百位之后
    迟迟不传（表现为「只下载不上传、下载完就没了」）。

    - 有元数据翻译失败记录的 → 退回「等待人工审核」（本来就是它该去的地方）；
    - 其余 → 退回「等待处理」，重新排队从断点继续下载。
    """
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT id, COALESCE(error_category, ''), COALESCE(error_message, '') FROM tasks "
            "WHERE status = ? AND (video_path_local IS NULL OR TRIM(video_path_local) = '')",
            (TASK_STATES['READY_FOR_UPLOAD'],)
        ).fetchall()
        if not rows:
            return 0
        review_ids, pending_ids = [], []
        for row in rows:
            tid, category, message = row[0], row[1], row[2]
            # 翻译失败（含历史写法）本来就是待审核任务，退回审核；其余回等待处理继续下载
            is_translation_blocked = (
                category == METADATA_TRANSLATION_ERROR_CATEGORY
                or message.startswith('自动翻译失败')
                or message.startswith('自动翻译未完成')
            )
            (review_ids if is_translation_blocked else pending_ids).append(tid)

        def _move(ids, status):
            for tid in ids:
                conn.execute(
                    "UPDATE tasks SET status = ?, upload_progress = NULL, progress_speed = NULL, "
                    "preempted = 0, queue_priority = 0, queue_position = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (status, now_str, tid)
                )

        _move(review_ids, TASK_STATES['AWAITING_REVIEW'])
        _move(pending_ids, TASK_STATES['PENDING'])
        conn.commit()
        logger.warning(
            f"[数据修复] {len(rows)} 个「准备上传」任务没有本地视频："
            f"{len(review_ids)} 个退回等待人工审核，{len(pending_ids)} 个退回等待处理"
        )
        return len(rows)
    except Exception as e:
        logger.warning(f"[数据修复] 清理无视频的准备上传任务失败: {e}")
        return 0
    finally:
        conn.close()


def get_task(task_id):
    conn = get_db_connection()
    try:
        cursor = conn.execute('SELECT * FROM tasks WHERE id = ?', (task_id,))
        task = cursor.fetchone()
        return dict(task) if task else None
    except Exception as e:
        logger.error(f"获取任务 {task_id} 失败: {str(e)}")
        return None
    finally:
        conn.close()

def get_all_tasks():
    conn = get_db_connection()
    try:
        cursor = conn.execute('SELECT * FROM tasks ORDER BY created_at DESC')
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"获取所有任务失败: {str(e)}")
        return []
    finally:
        conn.close()

def get_tasks_paginated(page=1, per_page=20, status=None, search=None, created_after=None, created_before=None):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        conditions = []
        params = []
        if status:
            status_list = status.split(',')
            placeholders = ",".join(["?"] * len(status_list))
            conditions.append(f"status IN ({placeholders})")
            params.extend(status_list)
        if created_after:
            conditions.append("created_at >= ?")
            params.append(created_after)
        if created_before:
            conditions.append("created_at < ?")
            params.append(created_before)
        if search and search.strip():
            # 关键词搜索：标题/URL/任务ID/上传ID（BV号、AC号；不搜投稿响应原文）
            like = f"%{search.strip()}%"
            conditions.append(
                "(id LIKE ? OR youtube_url LIKE ? OR video_title_original LIKE ? "
                "OR video_title_translated LIKE ? OR upload_id LIKE ?)"
            )
            params.extend([like] * 5)
        where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        cursor.execute(f"SELECT COUNT(*) FROM tasks {where_clause}", params)
        total = cursor.fetchone()[0] or 0
        total_pages = math.ceil(total / per_page) if per_page > 0 else 0
        offset = (page - 1) * per_page
        # 分层排序：
        # 1~3. 上传中 / 正在启动上传 / 排队上传（功能性顺序，不能打乱上传队列）；
        # 4. 下载比例 > 0 且未完成的任务（从第 1 页起置顶，按比例从大到小，重启后续跑的先看到）；
        # 5. 等待处理/已暂停（比例都是 0，按手动继续 → 创建时间）；
        # 6. 其余进行中/待审核/失败等按更新时间倒序；
        # 7. 已完成永远排在整张表的最后（不参与前面的排序），内部按更新时间倒序。
        _ratio_expr = (
            "COALESCE(download_progress, CASE WHEN video_path_local IS NOT NULL "
            "AND TRIM(video_path_local) != '' THEN 1.0 ELSE 0 END)"
        )
        order_clause = f"""
            ORDER BY
                CASE
                    WHEN status = '{TASK_STATES['COMPLETED']}' THEN 7
                    WHEN status = '{TASK_STATES['UPLOADING']}' THEN 0
                    WHEN status = '{TASK_STATES['READY_FOR_UPLOAD']}' AND upload_progress LIKE '{QUEUE_STARTING_MARK}%' THEN 1
                    WHEN status = '{TASK_STATES['READY_FOR_UPLOAD']}' THEN 2
                    WHEN {_ratio_expr} > 0 THEN 3
                    WHEN status IN ('{TASK_STATES['PENDING']}', '{TASK_STATES['PAUSED']}') THEN 4
                    ELSE 5
                END ASC,
                CASE
                    WHEN status NOT IN ('{TASK_STATES['UPLOADING']}', '{TASK_STATES['READY_FOR_UPLOAD']}')
                        THEN {_ratio_expr}
                    ELSE 0
                END DESC,
                CASE
                    WHEN status IN ('{TASK_STATES['PENDING']}', '{TASK_STATES['PAUSED']}')
                        THEN COALESCE(queue_priority, 0)
                    ELSE 0
                END DESC,
                CASE
                    WHEN status IN ('{TASK_STATES['PENDING']}', '{TASK_STATES['PAUSED']}')
                        THEN COALESCE(created_at, '')
                    ELSE ''
                END ASC,
                CASE
                    WHEN status = '{TASK_STATES['READY_FOR_UPLOAD']}' AND upload_progress NOT LIKE '{QUEUE_STARTING_MARK}%'
                        THEN COALESCE(queue_position, 999999)
                    ELSE 0
                END ASC,
                updated_at DESC
        """
        cursor.execute(f"SELECT * FROM tasks {where_clause} {order_clause} LIMIT ? OFFSET ?", params + [per_page, offset])
        rows = cursor.fetchall()
        tasks = [dict(row) for row in rows]
        return {'tasks': tasks, 'total': total, 'page': page, 'per_page': per_page, 'total_pages': total_pages, 'has_prev': page > 1, 'has_next': page < total_pages, 'prev_page': page - 1, 'next_page': page + 1}
    except Exception as e:
        logger.error(f"获取分页任务列表失败: {e}")
        return {'tasks': [], 'total': 0, 'page': 1, 'per_page': per_page, 'total_pages': 0, 'has_prev': False, 'has_next': False, 'prev_page': 0, 'next_page': 2}
    finally:
        if conn: conn.close()

def get_task_ids_filtered(status=None, search=None, created_after=None, created_before=None):
    """按筛选条件（状态/关键词/创建时间）返回全部任务ID，用于跨页批量选择。"""
    conn = None
    try:
        conn = get_db_connection()
        conditions = []
        params = []
        if status:
            status_list = status.split(',')
            placeholders = ",".join(["?"] * len(status_list))
            conditions.append(f"status IN ({placeholders})")
            params.extend(status_list)
        if created_after:
            conditions.append("created_at >= ?")
            params.append(created_after)
        if created_before:
            conditions.append("created_at < ?")
            params.append(created_before)
        if search and search.strip():
            like = f"%{search.strip()}%"
            conditions.append(
                "(id LIKE ? OR youtube_url LIKE ? OR video_title_original LIKE ? "
                "OR video_title_translated LIKE ? OR upload_id LIKE ?)"
            )
            params.extend([like] * 5)
        where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        cursor = conn.execute(f"SELECT id FROM tasks {where_clause} ORDER BY updated_at DESC", params)
        return [row[0] for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"获取筛选任务ID失败: {e}")
        return []
    finally:
        if conn: conn.close()


def get_tasks_by_status(status):
    conn = get_db_connection()
    try:
        cursor = conn.execute('SELECT * FROM tasks WHERE status = ? ORDER BY created_at DESC', (status,))
        return [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"获取{status}状态任务失败: {str(e)}")
        return []
    finally:
        conn.close()

def _clear_task_local_paths(task_id):
    """文件删掉后把库里的本地路径清空，避免界面指向已不存在的文件。"""
    try:
        update_task(
            task_id,
            video_path_local=None,
            cover_path_local=None,
            subtitle_path_original=None,
            subtitle_path_translated=None,
            metadata_json_path_local=None,
            upload_progress=FILES_DELETED_MARK,
            download_progress=0.0,
            silent=True,
            suppress_notification=True,
        )
    except Exception as e:
        logger.debug(f"清理任务 {task_id} 的本地文件路径失败: {e}")


def delete_task(task_id, delete_files=True, delete_record=None):
    """删除任务。

    delete_record=None 时按状态自动决定：**已完成任务的数据库记录永远保留**，
    只把下载目录里的文件删掉——记录留着，后续添加同一个视频才能被判成「已存在」。
    其他状态（失败/未开始等）仍按原逻辑连记录一起删。
    """
    task = get_task(task_id)
    if not task: return False
    if delete_record is None:
        delete_record = task.get('status') != TASK_STATES['COMPLETED']
    request_task_cancel(task_id)
    if delete_files: delete_task_files(task_id)
    if not delete_record:
        _clear_task_local_paths(task_id)
        logger.info(f"任务 {task_id} 已删除文件，数据库记录保留（状态：{task.get('status')}）")
        publish_task_event('task_files_deleted', {'task_id': task_id})
        return True
    conn = get_db_connection()
    try:
        conn.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
        conn.commit()
        publish_task_event('task_deleted', {'task_id': task_id})
        return True
    except Exception as e:
        logger.error(f"删除任务 {task_id} 失败: {str(e)}")
        return False
    finally:
        conn.close()

def clear_all_tasks(delete_files=True, keep_completed=True):
    """清空任务。

    keep_completed=True（默认）时只删掉未完成任务，已完成任务的记录留在 sqlite 里，
    作为「任务列表」用于后续去重；文件仍然按 delete_files 正常删除。
    """
    tasks = get_all_tasks()
    for task in tasks: request_task_cancel(task['id'])
    if delete_files:
        for task in tasks: delete_task_files(task['id'])
    if delete_files and keep_completed:
        for task in tasks:
            if task.get('status') == TASK_STATES['COMPLETED']:
                _clear_task_local_paths(task['id'])
    conn = get_db_connection()
    try:
        if keep_completed:
            conn.execute('DELETE FROM tasks WHERE status <> ?', (TASK_STATES['COMPLETED'],))
        else:
            conn.execute('DELETE FROM tasks')
        conn.commit()
        publish_task_event('tasks_cleared', {})
        return True
    except Exception as e:
        logger.error(f"清空任务失败: {str(e)}")
        return False
    finally:
        conn.close()

def _get_task_download_dir_real(task_id):
    downloads_dir_real = os.path.realpath(DOWNLOADS_DIR)
    try:
        normalized_task_id = str(uuid.UUID(str(task_id or '').strip()))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("任务ID格式无效") from exc
    safe_task_dir = safe_join(downloads_dir_real, normalized_task_id)
    if not safe_task_dir: raise ValueError("任务目录非法")
    task_dir_real = os.path.realpath(safe_task_dir)
    if os.path.commonpath([task_dir_real, downloads_dir_real]) != downloads_dir_real:
        raise ValueError("任务目录非法")
    return task_dir_real

def _is_upload_stage_failure(task, config=None):
    if not task: return False
    upload_target = _get_task_upload_target(task)
    if not _get_pending_upload_platforms(task, upload_target): return False
    video_path = task.get('video_path_local')
    if not (isinstance(video_path, str) and video_path and os.path.exists(video_path)): return False
    if _task_has_upload_response(task, upload_target): return _has_partial_upload_success(task, upload_target)
    error_text = str(task.get('error_message') or '').lower()
    upload_markers = ('上传', 'upload', 'bilibili', 'acfun', '账号未登录', 'preupload')
    if any(marker in error_text for marker in upload_markers): return True
    completed = _get_completed_stages(task, config)
    return PIPELINE_STAGE_DOWNLOAD_VIDEO in completed and PIPELINE_STAGE_TRANSLATE_SUBTITLE in completed

def _start_background_upload_retry(task_id, config):
    def run_upload_retry():
        try: force_upload_task(task_id, config)
        except Exception as exc: logger.error(f"后台上传重试任务 {task_id} 出错: {exc}")
    threading.Thread(target=run_upload_retry, daemon=True).start()

def retry_failed_tasks(config=None):
    failed_tasks = get_tasks_by_status(TASK_STATES['FAILED'])
    total = len(failed_tasks)
    if total == 0: return {'total': 0, 'scheduled': 0, 'failed_ids': []}
    if config is None:
        try:
            from modules.config_manager import load_config
            config = load_config()
        except Exception as e:
            logger.warning(f"加载配置失败，将使用默认配置重试失败任务: {e}")
            config = {}
    scheduled = 0
    failed_ids = []
    for task in failed_tasks:
        task_id = task['id']
        original_error = task.get('error_message')
        upload_target = _get_task_upload_target(task)
        clear_task_cancel(task_id)
        if _task_has_upload_response(task, upload_target):
            update_task(task_id, silent=True, status=TASK_STATES['COMPLETED'], error_message=None, upload_progress=None)
            continue
        if _is_upload_stage_failure(task, config):
            update_task(task_id, silent=True, status=TASK_STATES['READY_FOR_UPLOAD'], error_message=None, upload_progress=None)
            _start_background_upload_retry(task_id, config)
            scheduled += 1
            continue
        next_status = TASK_STATES['FAILED'] if _has_partial_upload_success(task, upload_target) else TASK_STATES['PENDING']
        # 手动重试是用户的明确意图：顺手清掉限流退避标记，否则调度器会按冷却期继续挡着
        update_task(task_id, silent=True, status=next_status, error_message=None,
                    error_category=None, error_at=None, upload_progress=None)
        if start_task(task_id, config):
            scheduled += 1
        else:
            failed_ids.append(task_id)
            update_task(task_id, silent=True, status=TASK_STATES['FAILED'], error_message=original_error or '批量重试调度失败，请稍后重试。')
    return {'total': total, 'scheduled': scheduled, 'failed_ids': failed_ids}

# ==================== 每天首次上传前自动激活失败任务 ====================
_DAILY_FAILED_ACTIVATE_KEY = 'failed_tasks_activated_date'
_daily_activate_lock = threading.Lock()
# 进程内缓存：当天已检查过就不再查库（上传队列补位调用很频繁）
_daily_activate_checked_date = None


def get_app_meta(key, default=None):
    """读取 app_meta 键值（失败时返回默认值，不抛出）。"""
    try:
        conn = get_db_connection()
        try:
            row = conn.execute('SELECT value FROM app_meta WHERE key = ?', (key,)).fetchone()
        finally:
            conn.close()
        return row['value'] if row else default
    except Exception as e:
        logger.debug(f"读取 app_meta[{key}] 失败: {e}")
        return default


def set_app_meta(key, value):
    """写入 app_meta 键值。"""
    try:
        conn = get_db_connection()
        try:
            conn.execute(
                'INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)',
                (key, str(value)),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as e:
        logger.warning(f"写入 app_meta[{key}] 失败: {e}")
        return False


def activate_failed_tasks_for_today_once(config=None):
    """每天第一次上传开始前，自动激活失败任务（等同界面上的「重试失败任务」）。

    - 以 app_meta 记录日期，同一天只会执行一次（进程重启也不会重复触发）；
    - 当天没有失败任务时同样记账，避免反复查询；
    - 任何异常都吞掉，绝不影响正常上传流程。
    """
    global _daily_activate_checked_date
    today = datetime.now().strftime('%Y-%m-%d')
    if _daily_activate_checked_date == today:
        return None
    if get_app_meta(_DAILY_FAILED_ACTIVATE_KEY) == today:
        _daily_activate_checked_date = today
        return None
    if not _daily_activate_lock.acquire(blocking=False):
        return None
    try:
        # 拿到锁后二次确认，避免并发下重复激活
        if get_app_meta(_DAILY_FAILED_ACTIVATE_KEY) == today:
            _daily_activate_checked_date = today
            return None
        try:
            failed_count = len(get_tasks_by_status(TASK_STATES['FAILED']))
        except Exception as e:
            logger.warning(f"[每日激活] 统计失败任务失败（忽略）: {e}")
            return None
        if failed_count == 0:
            set_app_meta(_DAILY_FAILED_ACTIVATE_KEY, today)
            _daily_activate_checked_date = today
            logger.info(f"[每日激活] {today} 首次上传前无失败任务，无需激活")
            return {'total': 0, 'scheduled': 0}
        # 先记账再执行：即使激活过程异常，也不要在同一天反复重试，避免刷屏/反复拉库
        set_app_meta(_DAILY_FAILED_ACTIVATE_KEY, today)
        _daily_activate_checked_date = today
        result = retry_failed_tasks(config)
        logger.info(
            f"[每日激活] {today} 首次上传前自动激活失败任务："
            f"共 {result.get('total', 0)} 个，重新调度 {result.get('scheduled', 0)} 个"
        )
        if result.get('failed_ids'):
            logger.warning(f"[每日激活] 以下失败任务重新调度失败: {result['failed_ids']}")
        return result
    except Exception as e:
        logger.warning(f"[每日激活] 自动激活失败任务异常（忽略）: {e}")
        return None
    finally:
        _daily_activate_lock.release()


def is_metadata_translation_retryable(task):
    if not task or task.get('status') != TASK_STATES['AWAITING_REVIEW']: return False
    return task.get('error_category') == METADATA_TRANSLATION_ERROR_CATEGORY

def get_metadata_translation_retry_block_reason(task, config) -> str | None:
    config = config or {}
    can_translate_title = (_as_bool(config.get('TRANSLATE_TITLE', True)) and bool(_normalize_task_text(task.get('video_title_original'))))
    can_translate_description = (_as_bool(config.get('TRANSLATE_DESCRIPTION', True)) and bool(_normalize_task_text(task.get('description_original'))))
    if not can_translate_title and not can_translate_description: return '当前未启用可用的标题或简介自动翻译，无法重新翻译。'
    if not _normalize_task_text(config.get('OPENAI_API_KEY')): return '未配置 OpenAI API Key，无法重新翻译。'
    return None

def retry_metadata_translation_task(task_id, config=None):
    task = get_task(task_id)
    if not is_metadata_translation_retryable(task): return False
    if get_metadata_translation_retry_block_reason(task, config): return False
    if _is_task_active(task_id):
        logger.warning(f"任务 {task_id} 仍在运行，拒绝重新调度元数据翻译")
        return False
    clear_task_cancel(task_id)
    reset_stages = {PIPELINE_STAGE_TRANSLATE_CONTENT, PIPELINE_STAGE_GENERATE_TAGS, PIPELINE_STAGE_RECOMMEND_PARTITION, PIPELINE_STAGE_MODERATE_CONTENT}
    checkpoint = _parse_pipeline_checkpoint(task.get(PIPELINE_CHECKPOINT_FIELD))
    remaining_stages = [stage for stage in checkpoint.get('completed', []) if stage not in reset_stages]
    reset_checkpoint = json.dumps({'version': checkpoint.get('version', 1), 'completed': remaining_stages, 'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}, ensure_ascii=False)
    reset_values = {
        'status': TASK_STATES['PENDING'], 'video_title_translated': '', 'description_translated': '',
        'tags_generated': None, 'recommended_partition_id': None, 'recommended_partition_id_acfun': None,
        'recommended_partition_id_bilibili': None, 'selected_partition_id': None, 'selected_partition_id_acfun': None,
        'selected_partition_id_bilibili': None, 'moderation_result': None, 'error_message': None,
        'error_category': None, 'pipeline_checkpoint': reset_checkpoint, 'upload_progress': None
    }
    rollback_values = {key: task.get(key) for key in reset_values if key != 'status'}
    rollback_values['status'] = task.get('status')
    if not update_task(task_id, silent=True, **reset_values): return False
    try:
        if start_task(task_id, config): return True
    except Exception as exc:
        logger.error(f"重新调度元数据翻译任务 {task_id} 出错: {exc}")
    if not update_task(task_id, silent=True, **rollback_values):
        logger.warning(f"重新调度元数据翻译任务 {task_id} 失败，且状态回滚失败")
    return False

def delete_task_files(task_id):
    try:
        task_dir_real = _get_task_download_dir_real(task_id)
    except (ValueError, OSError) as e:
        logger.error(f"验证任务 {task_id} 路径失败: {str(e)}")
        return False
    if os.path.exists(task_dir_real):
        try:
            shutil.rmtree(task_dir_real)
            logger.info(f"任务 {task_id} 的下载目录已删除: {task_dir_real}")
        except Exception as e:
            logger.error(f"删除任务 {task_id} 的下载目录失败: {str(e)}")
            return False
    return True

upload_queue_lock = threading.Lock()
task_semaphore = None


class UploadSlotLimiter:
    """上传并发配额（以「上传任务」为单位，1 个任务占 1 个配额）。

    相比 threading.Semaphore 的改动：
    1. 上限可原地调整，不再重建对象。重建对象会让正在等待旧对象的线程
       永远等不到唤醒，同时旧的持锁线程与新对象的持锁线程叠加，
       出现「设置是 1、实际却在上传 2 个」的假象。
    2. 每次获取配额前（最多 5 秒一次）从 config.json 重读「上传并发数量」
       （UPLOAD_THREADS），改完设置无需重启即生效。
    3. 同一线程可重入（批量队列先占配额、内部上传再占一次不会死锁）。
    4. 记录当前占用数，日志里能直接看到 占用/上限。
    """

    RELOAD_INTERVAL = 5.0

    def __init__(self, limit=1):
        self._limit = max(1, int(limit or 1))
        self._active = 0
        self._owners = {}          # thread_id -> 重入计数
        self._force_released = set()  # 已被强制交还配额的线程（其后续 release 不再重复扣减）
        self._cond = threading.Condition()
        self._last_reload = 0.0

    @property
    def limit(self):
        return self._limit

    @property
    def active(self):
        return self._active

    def set_limit(self, limit):
        new_limit = max(1, int(limit or 1))
        with self._cond:
            changed = new_limit != self._limit
            self._limit = new_limit
            self._cond.notify_all()
        if changed:
            logger.info(f"上传并发上限已更新为 {self._limit}")

    def _reload_limit_from_config(self):
        now = time.time()
        if now - self._last_reload < self.RELOAD_INTERVAL:
            return
        self._last_reload = now
        try:
            from modules.config_manager import load_config
            latest = get_upload_concurrency(load_config())
            if latest != self._limit:
                logger.info(f"检测到「上传并发数量」调整为 {latest}，上传并发立即生效（原 {self._limit}）")
                self.set_limit(latest)
        except Exception as e:
            logger.debug(f"读取「上传并发数量」失败，沿用 {self._limit}: {e}")

    def acquire(self, label='上传任务', cancel_check=None, blocking=True):
        ident = threading.get_ident()
        self._reload_limit_from_config()
        with self._cond:
            if self._owners.get(ident):
                self._owners[ident] += 1
                return True
            if self._active >= self._limit:
                if not blocking:
                    return False
                logger.info(f"[上传并发] {label} 排队等待配额（当前 {self._active}/{self._limit}）")
                while self._active >= self._limit:
                    if cancel_check is not None:
                        try:
                            if cancel_check():
                                logger.info(f"[上传并发] {label} 在排队等待配额时被取消，退出队列")
                                raise TaskCancelledError("任务已取消")
                        except TaskCancelledError:
                            raise
                        except Exception:
                            pass
                    self._cond.wait(timeout=2.0)
                    self._reload_limit_from_config_unlocked()
            self._active += 1
            self._owners[ident] = 1
            logger.info(f"[上传并发] {label} 获得配额（{self._active}/{self._limit}）")
        return True

    def _reload_limit_from_config_unlocked(self):
        """等待期间也定期重读设置，避免用户调大上限后仍被卡住。"""
        now = time.time()
        if now - self._last_reload < self.RELOAD_INTERVAL:
            return
        self._last_reload = now
        try:
            from modules.config_manager import load_config
            latest = get_upload_concurrency(load_config())
            if latest != self._limit:
                self._limit = latest
                if latest > self._active:
                    self._cond.notify_all()
                logger.info(f"上传并发上限已更新为 {latest}（等待中重读设置）")
        except Exception:
            pass

    def release(self):
        ident = threading.get_ident()
        with self._cond:
            if ident in self._force_released:
                # 该线程的配额已被强制交还（停止任务时上传线程没能及时退出），
                # 这里只清标记，不能重复扣减，否则会把别的任务的配额错误释放。
                self._force_released.discard(ident)
                return
            depth = self._owners.get(ident, 0)
            if depth > 1:
                self._owners[ident] = depth - 1
                return
            self._owners.pop(ident, None)
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()
            logger.info(f"[上传并发] 释放配额（{self._active}/{self._limit}）")

    def is_owner(self, ident=None):
        ident = threading.get_ident() if ident is None else ident
        with self._cond:
            return bool(self._owners.get(ident))

    def force_release_owner(self, ident, reason=''):
        """强制把某个线程占用的配额交还（用于已停止但上传调用无法中断的任务）。"""
        with self._cond:
            if not self._owners.get(ident):
                return False
            self._owners.pop(ident, None)
            self._force_released.add(ident)
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()
            logger.warning(f"[上传并发] 强制交还配额（{self._active}/{self._limit}）：{reason}")
            return True

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


upload_slots = UploadSlotLimiter(1)
# 兼容旧引用（其它模块可能 import upload_semaphore）
upload_semaphore = upload_slots


def init_upload_semaphore(max_concurrent_uploads=1):
    """保留原函数名：现在的语义是「调整上限」，不再重建对象。"""
    logger.info(f"初始化上传并发配额，最大并发上传数: {max_concurrent_uploads}")
    upload_slots.set_limit(max_concurrent_uploads)


class _UploadSlot:
    """`with upload_slot('任务 xxxx'): ...` —— 占用 1 个上传配额（同线程可重入）。

    cancel_check: 可选回调，排队等待配额期间周期性调用；返回 True 抛出
    TaskCancelledError，避免停止任务后仍在队列里无限等待。
    """

    def __init__(self, label='上传任务', cancel_check=None):
        self.label = label
        self.cancel_check = cancel_check

    def __enter__(self):
        upload_slots.acquire(self.label, cancel_check=self.cancel_check)
        return self

    def __exit__(self, exc_type, exc, tb):
        upload_slots.release()
        return False


def upload_slot(label='上传任务', cancel_check=None):
    return _UploadSlot(label, cancel_check=cancel_check)


def get_upload_concurrency_status():
    """给页面/日志用：当前上传并发占用与上限。"""
    return {'active': upload_slots.active, 'limit': upload_slots.limit}


QUEUE_WAITING_MARK = '排队等待上传配额'
QUEUE_STARTING_MARK = '正在启动上传…'
QUEUE_RETIRED_MARK = '已退出上传队列'
# 并发让位：任务因并发上限下调被中断，排在队列最前面等配额
QUEUE_PREEMPT_MARK = '并发超限待继续'
# 只删了任务文件、数据库记录仍保留（已完成任务用于后续去重）
FILES_DELETED_MARK = '文件已删除（任务记录保留）'
# schedule_task 的返回值：并发已满，任务保留原状态排队等空位（不是错误）
TASK_WAITING_FOR_SLOT = 'waiting_for_slot'
# 点了「停止」后，给上传线程多少秒自行退出；超时则强制交还配额让队列继续
STOP_RELEASE_GRACE_SECONDS = 60
_QUEUE_PUMP_LOCK = threading.Lock()


_VIDEO_FILE_EXTS = frozenset({'.mp4', '.webm', '.mkv', '.mov', '.avi', '.flv', '.m4v'})
# 有下载数据任务的调度优先级：2=已下载完（有成品视频）> 1=有残留分片（续传快）> 0=无数据
def _download_data_priority(task_id):
    """检查任务下载目录：返回 2/1/0，用于「有下载数据优先」调度。"""
    if not task_id:
        return 0
    try:
        task_dir = os.path.join(DOWNLOADS_DIR, str(task_id))
        if not os.path.isdir(task_dir):
            return 0
        has_other = False
        for name in os.listdir(task_dir):
            if name.startswith('.') or name == 'metadata.json':
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in _VIDEO_FILE_EXTS:
                return 2
            if name in ('video.info.json', 'video.webp'):
                continue
            has_other = True  # .part 分片、fragment 残留等
        return 1 if has_other else 0
    except Exception:
        return 0


# 文本里的百分比：「63.5%」「 12 %」都能认出来
_PERCENT_IN_TEXT_RE = re.compile(r'(\d+(?:\.\d+)?)\s*%')
# 只有这些状态下，upload_progress 里的百分比才代表「下载进度」
# （上传阶段的百分比是上传进度，不能拿来当已下载比例）
_DOWNLOAD_RATIO_TEXT_STATES = (
    TASK_STATES['PENDING'], TASK_STATES['PAUSED'], TASK_STATES['DOWNLOADING'],
)


def _coerce_download_ratio(value):
    """把已下载比例归一化到 0~1；判断不出来返回 None。"""
    if value is None or value == '':
        return None
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return None
    if ratio != ratio:  # NaN
        return None
    if ratio > 1.0:  # 兼容按 0~100 存进来的值
        ratio = ratio / 100.0
    if ratio < 0:
        return None
    return min(1.0, ratio)


def _download_progress_ratio(task):
    """任务的「已下载比例」0~1，用于重启后按进度从高到低续跑。

    判断顺序：
    1. 有成品视频（video_path_local 有值）→ 1.0，最快能接上后续流程；
    2. download_progress 字段（下载时实时写库，暂停/重启都不丢）；
    3. 历史任务兜底：从 upload_progress 的「63.5%」文本里取（仅限下载前阶段）；
    4. 都没有 → 0.0，说明这个任务还没下载过。
    """
    if not isinstance(task, dict):
        return 0.0
    if str(task.get('video_path_local') or '').strip():
        return 1.0
    ratio = _coerce_download_ratio(task.get('download_progress'))
    text_ratio = None
    if str(task.get('status') or '') in _DOWNLOAD_RATIO_TEXT_STATES:
        match = _PERCENT_IN_TEXT_RE.search(str(task.get('upload_progress') or ''))
        if match:
            try:
                text_ratio = max(0.0, min(1.0, float(match.group(1)) / 100.0))
            except ValueError:
                text_ratio = None
    if ratio is None:
        return text_ratio if text_ratio is not None else 0.0
    # 下载中的任务文本比字段更新（旧版本代码只写文本），取大的那个更接近真实进度
    if text_ratio is not None and text_ratio > ratio:
        return text_ratio
    return ratio


# 上传前必须跑完的流水线阶段：只下载完、但翻译/标签/分区还没做的任务
# 不能直接丢进上传队列，否则会传上去一个信息不全的稿件。
UPLOAD_PREREQUISITE_STAGES = (
    PIPELINE_STAGE_FETCH_INFO,
    PIPELINE_STAGE_TRANSLATE_CONTENT,
    PIPELINE_STAGE_GENERATE_TAGS,
    PIPELINE_STAGE_RECOMMEND_PARTITION,
    PIPELINE_STAGE_DOWNLOAD_VIDEO,
)


def task_can_enter_upload_queue(task, config=None):
    """任务是否「只差上传」：下载完成、上传前流水线跑完、且还没传过。

    这类任务不该再占用下载并发配额排队——否则界面会一直显示「等待处理」，
    下载比例明明 100% 却永远等不到上传。
    """
    if not isinstance(task, dict):
        try:
            task = dict(task)
        except (TypeError, ValueError):
            return False
    status = str(task.get('status') or '')
    # PAUSED 也要认：上传阶段被用户手动暂停的任务，点「开始/继续」时还是 paused
    # 状态——若不认，会被当成普通任务去抢下载并发配额（下载已完成根本不需要），
    # 下载并发满时看起来就是「点了开始没反应」。
    if status not in (TASK_STATES['PENDING'], TASK_STATES['READY_FOR_UPLOAD'], TASK_STATES['UPLOADING'], TASK_STATES['PAUSED']):
        return False
    video_path = task.get('video_path_local')
    if not (isinstance(video_path, str) and video_path.strip()):
        return False
    if not os.path.exists(video_path):
        return False
    if _download_progress_ratio(task) < 0.999:
        return False
    # 任一平台已经有投稿响应 → 已经传过，交给人工/失败重试处理，不自动再传一遍
    if task.get('acfun_upload_response') or task.get('bilibili_upload_response'):
        return False
    # 重启时正在上传的任务：直接回上传队列，不再要求重跑流水线校验
    if status == TASK_STATES['UPLOADING']:
        return True
    if config is None:
        try:
            from modules.config_manager import load_config
            config = load_config()
        except Exception:
            config = {}
    try:
        completed = _get_completed_stages(task, config)
    except Exception:
        completed = set()
    required = list(UPLOAD_PREREQUISITE_STAGES)
    if config.get('CONTENT_MODERATION_ENABLED', False):
        required.append(PIPELINE_STAGE_MODERATE_CONTENT)
    if config.get('SUBTITLE_TRANSLATION_ENABLED', False) and not _is_subtitle_stage_rejected(task, config):
        required.append(PIPELINE_STAGE_TRANSLATE_SUBTITLE)
    return all(stage in completed for stage in required)


def task_download_ratio(task):
    """列表展示用的「已下载比例」0~1，所有状态都给得出值。

    排序用的 _download_progress_ratio 只关心「还没跑完的任务下了多少」；
    展示时已完成的任务必然下载过（哪怕本地文件后来被删），按 100% 算；
    取不到任何信息（比如从没开始下载）→ 0.0。
    """
    if task is None:
        return 0.0
    if not isinstance(task, dict):
        try:
            task = dict(task)
        except (TypeError, ValueError):
            return 0.0
    try:
        ratio = _download_progress_ratio(task)
    except Exception:
        ratio = 0.0
    if ratio <= 0 and str(task.get('status') or '') == TASK_STATES['COMPLETED']:
        return 1.0
    return ratio


def _download_tier_for_task(task):
    """有比例就不扫盘；没有比例时才看目录里有没有残留，避免几百个任务反复 listdir。"""
    if _download_progress_ratio(task) > 0:
        return 0
    return _download_data_priority(task.get('id'))


def pending_task_sort_key(task):
    """等待处理队列排序：已下载比例从大到小（全队列统一） → 手动/插队优先 → 有无下载数据 → 创建时间。

    比例是第一排序键：95% 的任务必须比 20% 的任务先续传——下载得最多的先跑完、
    最快腾出并发槽，也符合「继续的任务按暂停前进度进行」的直觉。
    优先级（手动「继续」=1、调度器插队标记=2）只作为同比例时的次级键：
    0% 的手动继续任务能插到其他 0% 任务之前，但压不过任何有进度的任务。
    """
    priority = task.get('_sort_priority')
    if priority is None:
        priority = int(task.get('queue_priority') or 0)
    return (
        -_download_progress_ratio(task),
        -int(priority),
        -_download_tier_for_task(task),
        task.get('created_at') or '',
    )


def _list_queued_upload_tasks(limit=200):
    """数据库里仍在「上传队列」中的任务：状态=准备上传（除「已退出队列」外）。

    排队状态必须落库，不能只存在内存线程里：进程重启或线程异常退出后，
    内存里的等待队列会全部消失，任务就永远停在「准备上传」不再继续。
    不强制要求进度带排队标记：线程异常死亡的任务可能残留 None / 0.0% 等进度，
    只要没有活跃线程在跑（由补位器过滤），就应该被接上继续传。
    """
    conn = get_db_connection()
    try:
        # 并发让位的任务（preempted=1）处理流程还没跑完，不能走「只上传」的补位路径，
        # 它们由调度器恢复流程，所以这里排除掉。
        rows = conn.execute(
            "SELECT id, created_at, COALESCE(queue_priority, 0) AS queue_priority, queue_position "
            "FROM tasks WHERE status = ? AND COALESCE(preempted, 0) = 0 "
            "AND video_path_local IS NOT NULL AND TRIM(video_path_local) != '' "
            "AND (upload_progress IS NULL OR upload_progress = '' OR upload_progress NOT LIKE ?) LIMIT ?",
            (TASK_STATES['READY_FOR_UPLOAD'], QUEUE_RETIRED_MARK + '%', int(limit) * 2)
        ).fetchall()
        # 真实启动顺序必须与界面显示的「第 N 位」(queue_position) 完全一致，做到所见即所得。
        # 之前这里只按「下载数据优先级 + 创建时间」排序，而 _refresh_queue_positions 计算界面位次
        # 时还额外认 queue_priority（用户点开始/恢复排队的插队标记），两套排序键不一致 →
        # 用户看到界面重排后的位次，实际上传却仍按老顺序，表现为「暂停恢复后没按新排序」。
        # 兜底（无位次的任务）沿用 queue_priority → 下载数据 → 创建时间，与界面位次排序键一致。
        ordered = sorted(rows, key=lambda r: (
            0 if r['queue_position'] is not None else 1,
            int(r['queue_position']) if r['queue_position'] is not None else 999999,
            -int(r['queue_priority'] or 0),
            -_download_data_priority(r['id']),
            r['created_at'] or ''
        ))
        return [row['id'] for row in ordered[:int(limit)]]
    except Exception as e:
        logger.debug(f"读取上传队列失败（忽略）: {e}")
        return []
    finally:
        conn.close()


_QUEUE_POSITION_REFRESH_LOCK = threading.Lock()


def _refresh_queue_positions():
    """给所有排队中的任务刷新「第 N 位」，让界面能看出队列在动。

    跳过「正在启动上传…」的任务——那是有线程正在认领执行的，不能被改回排队。
    加互斥锁：本函数会被扫描器/补位器/上传收尾/点击开始等多个线程并发调用，
    「清空 → 读队列 → 逐行写 1..N」一旦交错执行（两边读到的任务集合或顺序
    稍有差异），就会出现两个「第 1 位」。拿不到锁直接跳过本轮，等下一轮扫描。
    """
    if not _QUEUE_POSITION_REFRESH_LOCK.acquire(blocking=False):
        return
    conn = get_db_connection()
    try:
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        # 先清掉本状态下的旧位次，避免任务退出队列后残留
        conn.execute("UPDATE tasks SET queue_position = NULL WHERE status = ?", (TASK_STATES['READY_FOR_UPLOAD'],))
        rows = conn.execute(
            "SELECT id, created_at, COALESCE(preempted, 0) AS preempted, COALESCE(queue_priority, 0) AS queue_priority "
            "FROM tasks WHERE status = ? "
            "AND video_path_local IS NOT NULL AND TRIM(video_path_local) != '' "
            "AND (upload_progress IS NULL OR upload_progress = '' OR (upload_progress NOT LIKE ? AND upload_progress != ?))",
            (TASK_STATES['READY_FOR_UPLOAD'], QUEUE_RETIRED_MARK + '%', QUEUE_STARTING_MARK)
        ).fetchall()
        # 位次与实际取任务顺序一致：并发让位的插到最前 → 有下载数据优先 → 其余按创建时间
        ordered = sorted(
            rows,
            key=lambda r: (-int(r['queue_priority'] or 0), -_download_data_priority(r['id']), r['created_at'] or '')
        )
        for idx, row in enumerate(ordered, 1):
            label = QUEUE_PREEMPT_MARK if int(row['preempted'] or 0) else QUEUE_WAITING_MARK
            conn.execute(
                "UPDATE tasks SET upload_progress = ?, queue_position = ?, updated_at = ? WHERE id = ?",
                (f"{label}（第 {idx} 位）…", idx, now_str, row['id'])
            )
        conn.commit()
    except Exception as e:
        logger.debug(f"刷新队列位置失败（忽略）: {e}")
    finally:
        conn.close()
        _QUEUE_POSITION_REFRESH_LOCK.release()


# 「正在启动上传…」认领标记的最长合法停留时间：正常运行时认领到状态流转成
# uploading 只有几秒；进程在认领后、流转前崩溃/被杀会留下永远无法被重新
# 认领的孤儿标记（_claim_queued_task 只命中「排队等待上传配额…」前缀）。
CLAIM_STALE_SECONDS = int(os.environ.get('UPLOAD_CLAIM_STALE_SECONDS', '600'))


def _reclaim_stale_claimed_tasks():
    """回收卡在「正在启动上传…」且长期无进展的孤儿认领任务。

    判定条件（三者同时满足才算孤儿）：
    1. status 仍是 ready_for_upload（正常上传会很快流转成 uploading）；
    2. upload_progress 仍是认领标记「正在启动上传…」；
    3. updated_at 超过阈值无任何更新，且当前进程内存里没有该任务的活动线程。
    满足后把标记重置回「排队等待上传配额」，由同一轮 pump 重新原子认领。
    """
    try:
        cutoff = (datetime.now() - timedelta(seconds=CLAIM_STALE_SECONDS)).strftime('%Y-%m-%d %H:%M:%S')
        active_ids = _get_active_task_ids()
        conn = get_db_connection()
        try:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status = ? AND upload_progress LIKE ? AND updated_at < ?",
                (TASK_STATES['READY_FOR_UPLOAD'], QUEUE_STARTING_MARK + '%', cutoff)
            ).fetchall()
            stale = [r['id'] for r in rows if r['id'] not in active_ids]
            if not stale:
                return 0
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            for tid in stale:
                conn.execute(
                    "UPDATE tasks SET upload_progress = ?, updated_at = ? WHERE id = ? AND status = ? AND upload_progress LIKE ?",
                    (QUEUE_WAITING_MARK, now_str, tid, TASK_STATES['READY_FOR_UPLOAD'], QUEUE_STARTING_MARK + '%')
                )
            conn.commit()
            logger.warning(
                f"[上传队列] 回收 {len(stale)} 个卡在「正在启动上传…」的孤儿任务"
                f"（超 {CLAIM_STALE_SECONDS}s 无进展）: {[t[:8] for t in stale]}"
            )
            return len(stale)
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"回收孤儿认领任务失败（忽略）: {e}")
        return 0


def pump_upload_queue(reason='触发'):
    """把上传队列里「没有线程在跑」的任务补起来（有空闲配额时才补）。

    调用时机：上传结束释放配额后、任务线程收尾后、每 30 秒扫描、进程启动后。
    这样第一个任务完成或终止后，后面的任务会自动接着传，不需要再点一次。
    """
    _reclaim_stale_claimed_tasks()
    if not _QUEUE_PUMP_LOCK.acquire(blocking=False):
        return 0
    try:
        # 取队列前先按当前 queue_priority 重算位次：暂停期间用户可能点过某些任务的
        # 「开始 / 恢复排队」（写入 queue_priority），恢复上传时必须先反映到 queue_position，
        # 否则 _list_queued_upload_tasks 会拿到暂停前的旧位次，按老顺序启动。
        # 这样「暂停 → 重新排序 → 开始」时，实际启动顺序 = 界面看到的新位次。
        try:
            _refresh_queue_positions()
        except Exception:
            pass

        # 「暂停上传」全局开关：不再启动新的上传；在跑的上传自然结束。
        # 下载调度不受影响。恢复后下一轮扫描会自动补位。
        # 「单独启动」的任务（绕过名单内）不受此限制，仍然会被补位启动。
        queued = _list_queued_upload_tasks()
        if is_upload_paused():
            bypass_queued = [tid for tid in queued if task_pause_bypass_active(tid)]
            if not bypass_queued:
                try:
                    _refresh_queue_positions()
                except Exception:
                    pass
                logger.debug(f"[上传队列] {reason}：上传已暂停，{len(queued)} 个任务继续排队，不启动新上传")
                return 0
            logger.info(f"[上传队列] {reason}：上传已暂停，但 {len(bypass_queued)} 个任务被单独启动，仅放行它们")
            queued = bypass_queued
        if not queued:
            return 0
        active_ids = _get_active_task_ids()
        idle = [tid for tid in queued if tid not in active_ids]
        if not idle:
            return 0
        # 无论是否补位都刷新排队位次：队列满员时也要让界面看到「第 N 位」
        try:
            _refresh_queue_positions()
        except Exception:
            pass
        slots_free = upload_slots.limit - upload_slots.active
        if slots_free <= 0:
            logger.debug(f"[上传队列] {reason}：{len(idle)} 个任务排队中，配额已满（{upload_slots.active}/{upload_slots.limit}），等前一个结束后自动继续")
            return 0
        # 每天第一次上传前：自动激活失败任务（当天只做一次，失败不影响上传）
        try:
            activated = activate_failed_tasks_for_today_once()
            if activated and activated.get('scheduled'):
                # 激活可能把任务改成 ready_for_upload，重新取一次队列
                queued = _list_queued_upload_tasks()
                if is_upload_paused():
                    # 上传暂停期间只放行「单独启动」的任务，别让激活把整个队列放进来
                    queued = [tid for tid in queued if task_pause_bypass_active(tid)]
                active_ids = _get_active_task_ids()
                idle = [tid for tid in queued if tid not in active_ids]
                if not idle:
                    return 0
        except Exception as e:
            logger.debug(f"[每日激活] 触发异常（忽略）: {e}")
        started = 0
        for tid in idle[:slots_free]:
            if is_task_cancelled(tid):
                continue
            if not _claim_queued_task(tid):
                # 已被别的实例/线程认领（数据库原子更新，只有一个能抢到）
                continue
            if not _mark_task_active(tid):
                continue
            threading.Thread(target=_run_queued_upload_job, args=(tid,), name=f"upload_queue_{tid[:8]}", daemon=True).start()
            started += 1
            logger.info(f"[上传队列] {reason}：启动排队任务 {tid[:8]}，共补位 {started} 个（空闲配额 {slots_free}）")
        if started:
            try:
                _refresh_queue_positions()
            except Exception:
                pass
        return started
    except Exception as e:
        logger.warning(f"[上传队列] 补位失败（忽略）: {e}")
        return 0
    finally:
        _QUEUE_PUMP_LOCK.release()


def promote_downloaded_pending_tasks(config=None):
    """把「只差上传」的等待处理任务转入上传队列。

    下载已经 100%、上传前流水线也跑完的任务如果继续当普通 pending 排队，
    会白等下载并发配额（= 下载并发数量），界面上就是「下载 100% 却
    一直显示等待处理、永远不开始上传」。上传队列有自己独立的并发配额
    （= 上传并发数量），直接把这类任务交过去即可。
    """
    if config is None:
        try:
            from modules.config_manager import load_config
            config = load_config()
        except Exception:
            config = {}
    promoted = 0
    try:
        candidates = get_tasks_by_status(TASK_STATES['PENDING'])
    except Exception as e:
        logger.debug(f"[上传队列] 读取待处理任务失败（忽略）: {e}")
        return 0
    for task in candidates:
        tid = task.get('id')
        if not tid or is_task_cancelled(tid):
            continue
        try:
            if not task_can_enter_upload_queue(task, config):
                continue
        except Exception:
            continue
        update_task(
            tid,
            status=TASK_STATES['READY_FOR_UPLOAD'],
            upload_progress=QUEUE_WAITING_MARK,
            error_message=None,
            preempted=0,
            queue_priority=1,
            queue_position=None,
            suppress_notification=True,
            silent=True,
        )
        promoted += 1
        logger.info(f"[上传队列] 任务 {tid[:8]} 已下载完成，自动转入上传队列（不再占用下载并发配额）")
    if promoted:
        pump_upload_queue(reason='已下载任务自动转上传')
    return promoted


def requeue_upload_tasks_without_video(limit=50):
    """「准备上传」但没有本地成品视频的任务退回等待处理，让流水线把视频补下来。

    上传队列只收「有 video_path_local 文件」的任务；审核/编辑把没有视频的任务置成
    「准备上传」后，它会永远停在那里，既不上传也不下载（界面上就是一直不动）。
    """
    if is_download_paused():
        return 0
    conn = None
    requeued = 0
    try:
        conn = get_db_connection()
        rows = conn.execute(
            "SELECT id FROM tasks WHERE status = ? AND COALESCE(preempted, 0) = 0 "
            "AND (video_path_local IS NULL OR TRIM(video_path_local) = '') "
            "AND (upload_progress IS NULL OR upload_progress = '') LIMIT ?",
            (TASK_STATES['READY_FOR_UPLOAD'], int(limit)),
        ).fetchall()
        for row in rows:
            tid = row['id']
            if _is_task_active(tid) or is_task_cancelled(tid):
                continue
            update_task(
                tid,
                status=TASK_STATES['PENDING'],
                queue_priority=1,
                upload_progress=None,
                error_message=None,
                silent=True,
            )
            requeued += 1
            logger.info(f"[上传队列] 任务 {tid[:8]} 处于准备上传但没有本地视频，已退回等待处理重新下载")
        return requeued
    except Exception as e:
        logger.debug(f"[上传队列] 回收无视频的准备上传任务失败（忽略）: {e}")
        return requeued
    finally:
        if conn:
            conn.close()


def poll_scheduled_uploads():
    """把到点的「定时上传」任务转入上传队列。

    由后台 30 秒扫描（_check_and_start_next_pending_task）周期调用：
    找出 scheduled_upload 状态且计划时间已到的任务，置为 ready_for_upload
    并触发上传队列补位，到点即传，无需人工干预。
    """
    try:
        conn = get_db_connection()
        try:
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status = ? AND scheduled_upload_at IS NOT NULL AND scheduled_upload_at != '' AND scheduled_upload_at <= ?",
                (TASK_STATES['SCHEDULED_UPLOAD'], now_str)
            ).fetchall()
        finally:
            conn.close()
        due_ids = [row['id'] for row in rows]
        if not due_ids:
            return 0
        for tid in due_ids:
            update_task(tid, silent=True,
                        status=TASK_STATES['READY_FOR_UPLOAD'],
                        upload_progress=QUEUE_WAITING_MARK)
        logger.info(f"[定时上传] {len(due_ids)} 个任务到达计划时间，已转入上传队列: {[t[:8] for t in due_ids]}")
        pump_upload_queue(reason='定时上传到点')
        return len(due_ids)
    except Exception as e:
        logger.warning(f"[定时上传] 到点扫描失败（忽略）: {e}")
        return 0


def _claim_queued_task(task_id):
    """数据库原子认领排队任务：把排队标记改成「正在启动上传…」。

    多条线程/多个进程同时补位时，只有一条 UPDATE 能命中排队标记，
    其余影响行数为 0，从根上避免同一个任务被并发上传两次。
    """
    conn = get_db_connection()
    try:
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        cur = conn.execute(
            "UPDATE tasks SET upload_progress = ?, updated_at = ? WHERE id = ? AND status = ? AND upload_progress LIKE ?",
            (QUEUE_STARTING_MARK, now_str, task_id, TASK_STATES['READY_FOR_UPLOAD'], QUEUE_WAITING_MARK + '%')
        )
        conn.commit()
        return cur.rowcount == 1
    except Exception as e:
        logger.debug(f"认领排队任务失败: {e}")
        return False
    finally:
        conn.close()


def _watch_stopped_upload(task_id, owner_ident):
    """点「停止」后，B站/AcFun 的上传调用无法中途打断（SDK 内部阻塞）。

    如果一直等它自己超时，配额会被一个已经被停止的任务白占好几分钟，
    后面的排队任务全部都动不了。这里在宽限期后强制交还配额，让队列继续。
    """
    cancel_since = None
    while True:
        time.sleep(1.0)
        try:
            if not upload_slots.is_owner(owner_ident):
                return
            if is_task_cancelled(task_id):
                if cancel_since is None:
                    cancel_since = time.time()
                elif time.time() - cancel_since >= STOP_RELEASE_GRACE_SECONDS:
                    if upload_slots.force_release_owner(owner_ident, f"任务 {str(task_id)[:8]} 已停止 {int(STOP_RELEASE_GRACE_SECONDS)} 秒但上传调用未退出"):
                        try:
                            pump_upload_queue('停止任务强制交还配额')
                        except Exception:
                            pass
                    return
            else:
                cancel_since = None
        except Exception:
            return


def pause_task_upload_queue(task_id):
    """把排队中的任务暂停出上传队列（打「已退出上传队列」标记，补位器跳过）。

    只对还在排队（「排队等待上传配额…」/ 空标记）的任务生效；
    已被认领或上传中的任务不处理，返回失败原因。
    """
    task = get_task(task_id)
    if not task or task.get('status') != TASK_STATES['READY_FOR_UPLOAD']:
        return False, '任务不在准备上传状态'
    progress = str(task.get('upload_progress') or '')
    if progress.startswith(QUEUE_RETIRED_MARK):
        return False, '任务已经是暂停排队状态'
    if progress.startswith(QUEUE_STARTING_MARK):
        return False, '任务正在启动上传，请稍后再试'
    update_task(task_id, upload_progress=QUEUE_RETIRED_MARK, silent=True)
    try:
        _refresh_queue_positions()
    except Exception:
        pass
    return True, '已暂停排队：该任务暂不参与上传队列，可随时恢复'


def resume_task_upload_queue(task_id):
    """把「已退出上传队列」（暂停排队）的任务重新放回队列并触发补位。

    用户主动点「恢复排队」= 显式放行该任务，语义等同「点开始单独启动」：
    即使全局上传处于暂停状态，也要把它加入绕过名单，否则 pump_upload_queue
    会被全局暂停开关拦住，其他上传任务结束后它也不会自动开始。
    """
    task = get_task(task_id)
    if not task or task.get('status') != TASK_STATES['READY_FOR_UPLOAD']:
        return False, '任务不在准备上传状态'
    progress = str(task.get('upload_progress') or '')
    if not progress.startswith(QUEUE_RETIRED_MARK):
        return False, '任务不在暂停排队状态，无需恢复'
    update_task(task_id, upload_progress=QUEUE_WAITING_MARK, silent=True)
    # 关键：显式恢复排队的任务绕过全局暂停（与「点开始单独启动」一致），
    # 否则全局暂停时它永远排不上，其他任务结束后也不会自动补位。
    try:
        if is_upload_paused():
            request_pause_bypass(task_id)
    except Exception as e:
        logger.debug(f"恢复排队时设置绕过标记失败（忽略）: {e}")
    try:
        pump_upload_queue('手动恢复排队')
    except Exception:
        pass
    return True, '已恢复排队，任务重新进入上传队列（全局上传暂停时也会单独放行该任务）'


def _run_queued_upload_job(task_id):
    """队列补位线程：只跑上传链，不重跑整条处理流程。"""
    task_logger = setup_task_logger(task_id)
    try:
        task_logger.info("上传队列：已轮到本任务，开始上传")
        processor = get_global_task_processor()
        processor._upload_to_target(task_id, task_logger, allow_missing_translations=True)
    except TaskCancelledError:
        task_logger.info("上传队列：任务已取消，退出队列")
        finalize_cancelled_task(task_id, "任务已取消")
    except Exception as e:
        if is_task_cancelled(task_id) or is_task_pause_requested(task_id) or is_task_preempt_requested(task_id):
            # 暂停/停止/让位引发的中断（如上传被取消后的网络错误）不算失败，
            # 统一走取消收尾：按标记落「已暂停」或让位状态，并清理对应标记
            task_logger.info(f"上传队列：任务被用户暂停/停止/让位中断（{e}），按中断收尾")
            finalize_cancelled_task(task_id, "任务已暂停")
        else:
            task_logger.error(f"上传队列执行失败: {e}")
            update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"上传失败: {e}")
    finally:
        _mark_task_inactive(task_id)
        # 任务已结束：清除「绕过全局暂停」标记（恢复排队/点开始时加的），
        # 否则它会在后续重新入队时永久绕过全局暂停开关。
        try:
            clear_pause_bypass(task_id)
        except Exception:
            pass
        try:
            latest = get_task(task_id)
            progress = str(latest.get('upload_progress') or '') if latest else ''
            # 本次没真正开始上传（前置条件不满足 / 被中断）：打上「已退出队列」标记，
            # 补位器会跳过它，避免每隔 30 秒无限重试同一个任务。
            if latest and latest.get('status') == TASK_STATES['READY_FOR_UPLOAD'] and (progress.startswith(QUEUE_WAITING_MARK) or progress == QUEUE_STARTING_MARK):
                update_task(task_id, upload_progress=QUEUE_RETIRED_MARK, silent=True)
                task_logger.info("上传队列：本次未能开始上传，已退出队列（避免反复重试）")
        except Exception:
            pass
        try:
            pump_upload_queue('队列任务结束')
        except Exception:
            pass


class TaskSlotLimiter:
    """任务并发配额（1 个正在处理的任务占 1 个配额）。

    相比 threading.Semaphore 的改动：上限可原地调整，不再重建对象。
    重建对象会让正在等待旧对象的线程永远等不到唤醒，所以旧实现只能在「没有任务
    在跑」时才敢改上限——这就是「并发改完必须重启才生效」的根因。

    释放不绑定线程：配额在调度线程里占用、在工作线程里释放，按线程记账会漏。
    """

    def __init__(self, limit=2):
        self._limit = max(1, int(limit or 1))
        self._active = 0
        self._cond = threading.Condition()
        # 「被强制交还」的配额令牌：任务暂停/停止后线程迟迟不退出时，
        # 由看门狗提前把配额还给队列；线程真正退出时不能再扣减一次。
        self._force_released = set()

    @property
    def limit(self):
        return self._limit

    @property
    def active(self):
        return self._active

    def set_limit(self, limit):
        new_limit = max(1, int(limit or 1))
        with self._cond:
            if new_limit == self._limit:
                return False
            self._limit = new_limit
            self._cond.notify_all()
        return True

    def acquire(self, blocking=True, timeout=None, cancel_check=None):
        deadline = None if timeout is None else time.time() + float(timeout)
        with self._cond:
            while self._active >= self._limit:
                if not blocking:
                    return False
                wait_for = 2.0
                if deadline is not None:
                    remain = deadline - time.time()
                    if remain <= 0:
                        return False
                    wait_for = min(wait_for, remain)
                if cancel_check is not None:
                    try:
                        if cancel_check():
                            raise TaskCancelledError("任务已取消")
                    except TaskCancelledError:
                        raise
                    except Exception:
                        pass
                self._cond.wait(timeout=wait_for)
            self._active += 1
            return True

    def release(self):
        with self._cond:
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()

    def acquire_token(self, blocking=True, timeout=None, cancel_check=None):
        """获取配额并返回配额令牌；拿不到返回 None。"""
        if self.acquire(blocking=blocking, timeout=timeout, cancel_check=cancel_check):
            return object()
        return None

    def release_token(self, token):
        """按令牌归还配额（幂等）。已被强制交还的令牌只清标记，不再扣减。"""
        if token is None:
            return False
        with self._cond:
            if token in self._force_released:
                self._force_released.discard(token)
                return False
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()
            return True

    def force_release_token(self, token, reason=''):
        """强制交还某个令牌占用的配额，让排队的后续任务立刻能启动。"""
        if token is None:
            return False
        with self._cond:
            if token in self._force_released:
                return False
            self._force_released.add(token)
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()
            logger.warning(f"[任务并发] 强制交还配额（{self._active}/{self._limit}）：{reason}")
            return True

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def init_task_semaphore(max_concurrent_tasks=3):
    """保留原函数名：现在的语义是「调整上限」，对象只在第一次创建。"""
    global task_semaphore
    limit = max(1, int(max_concurrent_tasks or 1))
    with _TASK_SCHEDULING_LOCK:
        if not isinstance(task_semaphore, TaskSlotLimiter):
            task_semaphore = TaskSlotLimiter(limit)
            logger.info(f"初始化任务并发配额，最大并发任务数: {limit}")
        else:
            changed = task_semaphore.set_limit(limit)
            if changed:
                logger.info(
                    f"任务并发上限已更新为 {limit}（当前占用 {task_semaphore.active}），立即生效"
                )
    return task_semaphore


# ===== 任务并发配额登记：暂停/停止后强制交还，避免队列停等当前任务 =====
# 每个任务最多占 1 个下载并发配额；这里记录 task_id -> (limiter, token)，
# 便于「暂停/停止」后在线程迟迟不退出时提前把配额还给队列。
_TASK_SLOT_LOCK = threading.Lock()
_TASK_SLOT_OWNERS = {}
_TASK_SLOT_WATCHING = set()

# 暂停/停止后等待线程自行退出的宽限期；超过仍占着配额就强制交还
TASK_SLOT_FORCE_RELEASE_GRACE_SECONDS = 8


def _register_task_slot(task_id, limiter, token):
    if not task_id or token is None or limiter is None:
        return
    with _TASK_SLOT_LOCK:
        _TASK_SLOT_OWNERS[task_id] = (limiter, token)


def release_task_slot(task_id):
    """任务正常收尾：归还登记的配额（幂等，已被强制交还时不会重复扣减）。"""
    if not task_id:
        return False
    with _TASK_SLOT_LOCK:
        entry = _TASK_SLOT_OWNERS.pop(task_id, None)
    if not entry:
        return False
    limiter, token = entry
    try:
        return limiter.release_token(token)
    except Exception:
        return False


def force_release_task_slot(task_id, reason=''):
    """强制归还某任务的并发配额，并把它从活动任务集合里摘掉，让后续任务立刻可以启动。"""
    if not task_id:
        return False
    with _TASK_SLOT_LOCK:
        entry = _TASK_SLOT_OWNERS.pop(task_id, None)
    if not entry:
        return False
    limiter, token = entry
    released = False
    try:
        released = limiter.force_release_token(token, reason or f"任务 {str(task_id)[:8]} 强制交还配额")
    except Exception:
        released = False
    if released:
        try:
            _mark_task_inactive(task_id)
        except Exception:
            pass
    return released


def _is_task_slot_held(task_id):
    with _TASK_SLOT_LOCK:
        return task_id in _TASK_SLOT_OWNERS


def _watch_task_slot_after_cancel(task_id, grace_seconds=None):
    """暂停/停止任务的看门狗：宽限期后线程仍占着配额就强制交还。

    典型场景：暂停一个正在下载/翻译/上传的任务，子进程或 SDK 调用卡住不返回，
    并发配额被这个已经停掉的任务白占着，后面的任务全部排队不动。
    """
    grace = TASK_SLOT_FORCE_RELEASE_GRACE_SECONDS if grace_seconds is None else float(grace_seconds)
    try:
        deadline = time.time() + grace
        while time.time() < deadline:
            if not _is_task_slot_held(task_id):
                return
            time.sleep(0.5)
        if not _is_task_slot_held(task_id):
            return
        if force_release_task_slot(
            task_id,
            f"任务 {str(task_id)[:8]} 已暂停/停止 {int(grace)} 秒但线程未退出",
        ):
            # 配额一还，立刻把后面的任务接上（下载队列 + 上传队列各推一次）
            try:
                processor = _global_task_processor
                if processor is not None:
                    processor._check_and_start_next_pending_task()
            except Exception as e:
                logger.debug(f"[任务并发] 强制交还后启动后续任务失败（忽略）: {e}")
            try:
                pump_upload_queue('暂停/停止任务强制交还配额')
            except Exception:
                pass
    finally:
        with _TASK_SLOT_LOCK:
            _TASK_SLOT_WATCHING.discard(task_id)


def start_task_slot_watchdog(task_id, grace_seconds=None):
    """暂停/停止任务后启动看门狗（同一任务只挂一个），让队列不必等它恢复。"""
    if not task_id:
        return False
    with _TASK_SLOT_LOCK:
        if task_id in _TASK_SLOT_WATCHING:
            return False
        _TASK_SLOT_WATCHING.add(task_id)
    threading.Thread(
        target=_watch_task_slot_after_cancel,
        args=(task_id, grace_seconds),
        name=f"slot_watch_{str(task_id)[:8]}",
        daemon=True,
    ).start()
    return True


def reset_stuck_tasks(skip_active=False, cancel_active=False):
    conn = get_db_connection()
    try:
        cursor = conn.execute('''SELECT id, status, updated_at FROM tasks WHERE status IN ({}) AND datetime(updated_at) < datetime('now', '-30 minutes')'''.format(','.join(['?'] * len(PROCESSING_STATES))), PROCESSING_STATES)
        stuck_tasks = cursor.fetchall()
        if stuck_tasks:
            logger.warning(f"发现 {len(stuck_tasks)} 个可能卡住的任务，正在重置...")
            reset_count = 0
            for task in stuck_tasks:
                task_id = task[0]
                old_status = task[1]
                if skip_active and _is_task_active(task_id):
                    if cancel_active: request_task_cancel(task_id)
                    logger.warning(f"任务 {task_id[:8]}... 仍处于活动线程中，已跳过自动重置")
                    continue
                conn.execute('''UPDATE tasks SET status = ?, error_message = ?, updated_at = ?, subtitle_qc_failed = 0, subtitle_qc_reason = NULL, subtitle_qc_score = NULL, subtitle_qc_checked_at = NULL, subtitle_quality_state = NULL, asr_warning_message = NULL, subtitle_warning_message = NULL WHERE id = ?''', (TASK_STATES['FAILED'], f"任务超时重置 (原状态: {old_status})", datetime.now().strftime('%Y-%m-%d %H:%M:%S'), task_id))
                reset_count += 1
                logger.info(f"重置任务 {task_id[:8]}... 从 {old_status} 到 failed")
            conn.commit()
            return reset_count
        else:
            logger.info("没有发现卡住的任务")
            return 0
    except Exception as e:
        logger.error(f"重置卡住任务时出错: {str(e)}")
        return 0
    finally:
        conn.close()

def validate_cookies(cookies_path, service_name="Unknown"):
    if not cookies_path or not os.path.exists(cookies_path):
        logger.warning(f"{service_name} Cookies文件不存在: {cookies_path}")
        return False, f"Cookies文件不存在: {cookies_path}"
    try:
        with open(cookies_path, 'r', encoding='utf-8') as f: content = f.read().strip()
        if not content:
            logger.warning(f"{service_name} Cookies文件为空")
            return False, "Cookies文件为空"
        if content.startswith('# Netscape HTTP Cookie File') or '\t' in content:
            lines = [line for line in content.split('\n') if line.strip() and (not line.startswith('#') or line.startswith('#HttpOnly_'))]
            if not lines: return False, "Netscape格式cookies文件没有有效的cookie条目"
            logger.debug(f"{service_name} Netscape格式cookies, {len(lines)} 个条目")
        elif content.startswith('[') or content.startswith('{'):
            import json
            cookies_data = json.loads(content)
            if not cookies_data: return False, "JSON格式cookies文件为空数组"
            logger.debug(f"{service_name} JSON格式cookies, {len(cookies_data)} 个条目")
        else:
            if service_name == "YouTube":
                try:
                    from modules.tools.convert_cookies import convert_to_netscape_lines
                    if convert_to_netscape_lines(content) is not None:
                        logger.debug(f"{service_name} 文本表格格式cookies可自动转换为Netscape")
                        return True, "Cookies文件格式正确"
                except Exception: pass
            logger.warning(f"{service_name} Cookies文件格式不明")
            return False, "Cookies文件格式不明"
        return True, "Cookies文件格式正确"
    except Exception:
        logger.exception("验证%s Cookies文件时出错", service_name)
        return False, "验证cookies文件出错，请查看服务日志。"

class TaskProcessor:
    def __init__(self, config=None):
        self.config = dict(config or {})
        self._current_max_concurrent_tasks = get_download_concurrency(self.config)
        self._current_max_concurrent_uploads = get_upload_concurrency(self.config)
        self._runtime_limit_refresh_pending = False
        self._last_deferred_limit_signature = None
        init_upload_semaphore(self._current_max_concurrent_uploads)
        init_task_semaphore(self._current_max_concurrent_tasks)
        self.scheduler = BackgroundScheduler(executors={'default': APSchedulerThreadPoolExecutor(max_workers=max(2, self._current_max_concurrent_tasks))}, job_defaults={'coalesce': False, 'max_instances': 1})
        self.scheduler.start()
        logger.info(f"任务处理器初始化完成 - 最大并发任务: {self._current_max_concurrent_tasks}, 最大并发上传: {self._current_max_concurrent_uploads}")
        global _RESUME_RECOVERY_DONE
        if not _RESUME_RECOVERY_DONE:
            try: recover_interrupted_tasks_to_pending()
            finally: _RESUME_RECOVERY_DONE = True
        # 启动时修一次：没有视频却停在「准备上传」的任务会把上传队列堵死
        try: repair_video_less_ready_tasks()
        except Exception as _e: logger.debug(f"启动数据修复失败（忽略）: {_e}")
        # 自愈：新服务进程起来 = 重启已完成。若重启脚本在排空/停止阶段被中断
        # （窗口被关、进程被杀），「重启临时暂停」标记会残留，导致调度被强制
        # 暂停最长 2 小时（is_download/is_upload_paused 视标记为暂停，
        # 覆盖 config 里的恢复状态）。此处清除，让调度立即回到用户设置。
        try:
            _marker = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'temp', 'restart_pausing.json')
            if os.path.exists(_marker):
                os.remove(_marker)
                logger.info("检测到残留的重启临时暂停标记，已清除（上次重启脚本未正常收尾），调度恢复按用户设置运行")
        except OSError as _e:
            logger.warning(f"清除重启临时暂停标记失败: {_e}")
        # 已下载完成、只差上传的 pending 任务：启动后立刻转上传队列，不等首轮扫描
        try: promote_downloaded_pending_tasks(self.config)
        except Exception as _e: logger.debug(f"启动转上传失败（忽略）: {_e}")
        try: pump_upload_queue('重启恢复')
        except Exception as _e: logger.debug(f"重启后上传补位失败（忽略）: {_e}")
        self._register_periodic_jobs()

    def _register_periodic_jobs(self):
        try:
            scan_interval = _as_int(self.config.get('PENDING_SCAN_INTERVAL_SECONDS', 30), 30, minimum=5)
            self.scheduler.add_job(self._check_and_start_next_pending_task, 'interval', seconds=scan_interval, id='pending_scanner', replace_existing=True)
            logger.info(f"已启动定时扫描pending任务：每 {scan_interval} 秒")
        except Exception as e: logger.warning(f"注册定时扫描pending任务失败（不影响主流程）：{e}")
        try:
            stuck_check_interval = _as_int(self.config.get('STUCK_TASK_CHECK_INTERVAL_SECONDS', 300), 300, minimum=30)
            self.scheduler.add_job(self._recover_stuck_tasks, 'interval', seconds=stuck_check_interval, id='stuck_task_recovery', replace_existing=True)
            logger.info(f"已启动卡住任务扫描：每 {stuck_check_interval} 秒")
        except Exception as e: logger.warning(f"注册卡住任务扫描失败（不影响主流程）：{e}")

    def _refresh_runtime_limits(self, force=False):
        """把「下载并发数量 / 上传并发数量」同步到运行中的配额对象。

        并发上限不再来自「运维与安全 → 资源控制」，而是跟随并发数量设置：
        下载并发数量 = 同时下载任务数，上传并发数量 = 同时上传任务数。

        以前只在「没有任何任务在跑」时才敢改上限（改上限要重建信号量，重建会让
        正在等待的线程永远等不到），所以用户改完必须重启服务。现在配额对象支持
        原地改上限，这里直接同步，立即生效：
        - 调大：马上放行排队中的任务，不用等下一轮 30 秒扫描；
        - 调小：马上收紧，超出的正在处理的任务转入「准备上传」队列最前面。
        """
        desired_tasks = get_download_concurrency(self.config)
        desired_uploads = get_upload_concurrency(self.config)
        if (desired_tasks == self._current_max_concurrent_tasks
                and desired_uploads == self._current_max_concurrent_uploads
                and not self._runtime_limit_refresh_pending):
            return True
        previous_tasks = self._current_max_concurrent_tasks
        with _TASK_SCHEDULING_LOCK:
            init_task_semaphore(desired_tasks)
            init_upload_semaphore(desired_uploads)
            self._current_max_concurrent_tasks = desired_tasks
            self._current_max_concurrent_uploads = desired_uploads
            self._runtime_limit_refresh_pending = False
            self._last_deferred_limit_signature = None
        logger.info(
            f"并发配置已生效（无需重启服务） - 同时下载任务(下载并发数量): {desired_tasks}, "
            f"同时上传任务(上传并发数量): {desired_uploads}"
        )
        if desired_tasks < previous_tasks:
            try:
                moved = preempt_excess_running_tasks(
                    desired_tasks, reason='最大并发任务数下调', only_active=True
                )
                logger.info(f"并发上限下调：{len(moved)} 个超出上限的任务已转入准备上传队列最前面")
            except Exception as e:
                logger.warning(f"并发上限下调后让位处理失败（忽略）: {e}")
        elif desired_tasks > previous_tasks:
            # 调大后立刻补位，不用等下一轮定时扫描
            self._trigger_quick_scan('并发上限上调')
        return True

    def refresh_config(self, config=None):
        self.config = dict(config or {})
        self._register_periodic_jobs()
        self._refresh_runtime_limits(force=False)

    def _trigger_quick_scan(self, reason='配置变更'):
        """异步触发一次调度扫描，让「刚放开的配额」立刻被用上。"""
        def _run():
            try:
                self._check_and_start_next_pending_task()
            except Exception as e:
                logger.debug(f"{reason}后立即补位失败（定时扫描会兜底）: {e}")
        try:
            threading.Thread(target=_run, name='quick_reschedule', daemon=True).start()
        except Exception:
            pass

    def _resume_preempted_tasks(self, free_slots):
        """把「并发让位」的任务按队列位次恢复，优先于 pending 任务。"""
        if free_slots <= 0:
            return 0
        # 刚让位完给线程一点收尾时间：立刻恢复会叠加出「上限 1 却在跑好几个」的假象
        if time.time() - _PREEMPT_LAST_TS < 10:
            return 0
        try:
            conn = get_db_connection()
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status = ? AND COALESCE(preempted, 0) = 1 "
                "ORDER BY COALESCE(queue_position, 999999) ASC, created_at ASC",
                (TASK_STATES['READY_FOR_UPLOAD'],)
            ).fetchall()
            conn.close()
        except Exception as e:
            logger.debug(f"读取并发让位任务失败（忽略）: {e}")
            return 0
        active_ids = _get_active_task_ids()
        candidates = [row['id'] for row in rows if row['id'] not in active_ids]
        if not candidates:
            return 0
        slots = task_semaphore
        resumed = 0
        for tid in candidates:
            if resumed >= free_slots:
                break
            if slots is not None and slots.active >= slots.limit:
                break
            job_id = self.schedule_task(tid)
            if job_id == f"thread_{tid}":
                resumed += 1
                logger.info(f"[并发让位] 任务 {tid[:8]} 已恢复继续处理（队列最前面优先）")
        return resumed

    def _recover_stuck_tasks(self):
        try:
            reset_count = reset_stuck_tasks(skip_active=True, cancel_active=True)
            if reset_count > 0:
                logger.warning(f"自动恢复了 {reset_count} 个卡住任务，准备继续调度 pending 队列")
                self._check_and_start_next_pending_task()
        except Exception as e: logger.warning(f"自动恢复卡住任务失败（忽略）：{e}")

    def shutdown(self):
        try:
            if self.scheduler: self.scheduler.shutdown(wait=False)
        except SchedulerNotRunningError: pass
        except Exception as e: logger.warning(f"关闭任务处理器时发生异常: {e}")
        finally: logger.info("任务处理器已关闭")

    def schedule_task(self, task_id):
        try:
            with _TASK_SCHEDULING_LOCK:
                self._refresh_runtime_limits(force=False)
                if _is_task_active(task_id):
                    logger.warning(f"任务 {task_id} 已有活动线程，跳过重复调度")
                    return f"thread_{task_id}"
                task = get_task(task_id)
                if not task:
                    logger.error(f"任务 {task_id} 不存在")
                    return None
                if task['status'] not in [TASK_STATES['PENDING'], TASK_STATES['FAILED'], TASK_STATES['PAUSED'], TASK_STATES['READY_FOR_UPLOAD']]:
                    logger.warning(f"任务 {task_id} 状态为 {task['status']}，不能调度")
                    return None
                # 「准备上传」只有并发让位的任务（preempted=1）能被调度回来继续处理流程，
                # 其余准备上传的任务属于上传队列，由补位器负责，不能在这里抢跑。
                is_preempted_resume = (
                    task['status'] == TASK_STATES['READY_FOR_UPLOAD']
                    and int(task.get('preempted') or 0) == 1
                )
                if task['status'] == TASK_STATES['READY_FOR_UPLOAD'] and not is_preempted_resume:
                    logger.debug(f"任务 {task_id} 处于准备上传状态，交由上传队列补位处理")
                    return None
                if is_preempted_resume:
                    # 让位时的取消标记可能还留在内存里（线程没来得及收尾），
                    # 恢复前必须清掉，否则一启动就被判定为「已取消」。
                    clear_task_cancel(task_id)
                    clear_task_pause(task_id)
                    clear_task_preempt(task_id)
                global task_semaphore
                if task_semaphore is None: init_task_semaphore(self._current_max_concurrent_tasks)
                assert task_semaphore is not None, "task_semaphore 应该已经初始化"
                local_task_semaphore = task_semaphore
                slot_token = local_task_semaphore.acquire_token(blocking=False)
                slot_acquired = slot_token is not None
                if not slot_acquired:
                    # 不再为每个任务注册 2 秒重试：任务多时会在后台形成「每 2 秒
                    # 把所有任务重试一遍」的日志/数据库风暴。这里只返回「等待配额」，
                    # 由周期性调度扫描（有空位时）按队首顺序启动。
                    logger.debug(
                        f"任务 {task_id} 当前达到并发上限"
                        f"（{local_task_semaphore.active}/{local_task_semaphore.limit}），等待空位"
                    )
                    return TASK_WAITING_FOR_SLOT
                import threading
                release_slot_on_failure = True
                task_marked_active = False
                slot_registered = False
                def run_task_wrapper():
                    try:
                        logger.info(f"任务 {task_id} 开始在线程中执行")
                        self.process_task(task_id, slot_already_acquired=True, acquired_task_semaphore=local_task_semaphore, acquired_slot_token=slot_token)
                    except Exception as e:
                        logger.error(f"任务 {task_id} 执行出错: {str(e)}")
                        import traceback
                        logger.error(traceback.format_exc())
                        update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"执行出错: {str(e)}")
                    finally:
                        _mark_task_inactive(task_id)
                        clear_pause_bypass(task_id)
                try:
                    if not _mark_task_active(task_id):
                        logger.warning(f"任务 {task_id} 在线程启动前检测到重复调度，已跳过")
                        return f"thread_{task_id}"
                    task_marked_active = True
                    # 登记配额归属：暂停/停止后线程卡住时，看门狗可强制交还，避免队列停等
                    _register_task_slot(task_id, local_task_semaphore, slot_token)
                    slot_registered = True
                    if is_preempted_resume:
                        # 已经拿到配额、马上要继续跑了：清掉让位标记，处理完再回上传队列正常排队
                        update_task(task_id, preempted=0, queue_priority=0, queue_position=None, upload_progress=None, silent=True)
                        logger.info(f"任务 {task_id} 从并发让位队列恢复，继续执行未完成的处理流程")
                    else:
                        # 用户手动「开始/继续」时打的插队标记，拿到配额后立即清除，
                        # 避免影响该任务下一轮排队。
                        update_task(task_id, queue_priority=0, queue_position=None, upload_progress=None, silent=True)
                    thread = threading.Thread(target=run_task_wrapper, name=f"task_{task_id}", daemon=True)
                    thread.start()
                    release_slot_on_failure = False
                except Exception: raise
                finally:
                    if release_slot_on_failure:
                        if task_marked_active: _mark_task_inactive(task_id)
                        if slot_registered:
                            with _TASK_SLOT_LOCK:
                                _TASK_SLOT_OWNERS.pop(task_id, None)
                            local_task_semaphore.release_token(slot_token)
                        else:
                            local_task_semaphore.release()
                logger.info(f"任务 {task_id} 已在后台线程启动")
                return f"thread_{task_id}"
        except Exception as e:
            logger.error(f"调度任务 {task_id} 失败: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
            update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"调度失败: {str(e)}")
            return None

    def process_task(self, task_id, slot_already_acquired=False, acquired_task_semaphore=None, acquired_slot_token=None):
        task_logger = setup_task_logger(task_id)
        task_logger.info(f"开始处理任务 {task_id}")
        slot_acquired = bool(slot_already_acquired)
        slot_token = acquired_slot_token
        active_task_semaphore = acquired_task_semaphore
        if slot_already_acquired and active_task_semaphore is None:
            task_logger.warning("slot_already_acquired=True 但未提供信号量实例，改为重新获取并发配额")
            slot_acquired = False
        if active_task_semaphore is None:
            global task_semaphore
            with _TASK_SCHEDULING_LOCK:
                active_task_semaphore = task_semaphore
                if active_task_semaphore is None:
                    task_logger.warning("task_semaphore 为 None，正在重新初始化...")
                    init_task_semaphore(self._current_max_concurrent_tasks)
                    active_task_semaphore = task_semaphore
            if active_task_semaphore is None:
                task_logger.error("task_semaphore 初始化失败，无法继续执行任务")
                return
        try:
            task = get_task(task_id)
            if not task: return
            if not slot_acquired:
                task_logger.info("等待获取任务并发配额...")
                try:
                    while True:
                        if is_task_cancelled(task_id): raise TaskCancelledError("任务已取消")
                        token = active_task_semaphore.acquire_token(timeout=0.5)
                        if token is not None:
                            slot_acquired = True
                            slot_token = token
                            _register_task_slot(task_id, active_task_semaphore, token)
                            break
                    task_logger.info("获得任务并发配额，开始执行任务")
                except TaskCancelledError:
                    task_logger.info("任务在等待并发配额时已取消")
                    finalize_cancelled_task(task_id, "任务已取消")
                    return
                except Exception as _e:
                    task_logger.error(f"获取任务并发配额失败: {_e}")
                    return
            else:
                task_logger.info("任务已在调度阶段获得任务并发配额")
            _raise_if_cancelled(task_id, task_logger)

            def _release_download_slot_for_upload_phase():
                """进入上传阶段前归还下载并发配额。

                上传有独立的 UploadSlotLimiter 配额；AUTO 模式下任务线程从下载
                一路跑到上传，若不提前归还，上传排队/上传期间会一直占着下载并发，
                导致「下载并发设 5、实际只有 2-3 个下载」。
                归还后调度扫描会立刻补位新的下载任务；上传继续走独立配额。
                """
                nonlocal slot_acquired, slot_token
                if not slot_acquired:
                    return
                # 看门狗的配额归属登记一并清除，避免它事后强制交还造成重复扣减
                with _TASK_SLOT_LOCK:
                    _TASK_SLOT_OWNERS.pop(task_id, None)
                if slot_token is not None:
                    try: active_task_semaphore.release_token(slot_token)
                    except Exception: pass
                else:
                    try: active_task_semaphore.release()
                    except Exception: pass
                slot_acquired = False
                slot_token = None
                task_logger.info("进入上传阶段：已归还下载并发配额（上传走独立的上传配额），下载配额立即可供新任务使用")
                # 立刻触发一次调度补位：不等 30 秒周期扫描，新的下载任务马上接上
                try:
                    import threading as _th, time as _time
                    def _delayed_reschedule():
                        _time.sleep(1)
                        try:
                            self._check_and_start_next_pending_task()
                        except Exception:
                            pass
                    _th.Thread(target=_delayed_reschedule, name=f"resched_{str(task_id)[:8]}", daemon=True).start()
                except Exception:
                    pass

            completed_stages = _get_completed_stages(task, getattr(self, 'config', None))
            try: _persist_pipeline_checkpoint(task_id, completed_stages)
            except Exception: pass
            task = get_task(task_id) or task
            if task is None: return
            upload_target = _get_task_upload_target(task)
            pending_platforms = _get_pending_upload_platforms(task, upload_target)
            if task.get('status') == TASK_STATES['FAILED'] and not pending_platforms and _task_has_upload_response(task, upload_target):
                task_logger.info("检测到目标平台已全部上传成功，跳过重复流程并标记完成")
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_UPLOAD_TO_ACFUN)
                update_task(task_id, status=TASK_STATES['COMPLETED'], error_message=None, upload_progress=None)
                return
            if task.get('status') == TASK_STATES['FAILED'] and _has_partial_upload_success(task, upload_target):
                done_platforms = [p for p in _get_upload_platforms_for_target(upload_target) if _task_has_platform_upload_response(task, p)]
                task_logger.info(f"检测到部分平台已上传成功，进入失败点续传模式。已完成平台: {done_platforms}，待重试平台: {pending_platforms}")
                _release_download_slot_for_upload_phase()
                self._upload_to_target(task_id, task_logger)
                task = get_task(task_id)
                if task and _task_has_upload_response(task, upload_target):
                    completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_UPLOAD_TO_ACFUN)
                    if task.get('status') != TASK_STATES['COMPLETED']:
                        update_task(task_id, status=TASK_STATES['COMPLETED'], error_message=None, upload_progress=None)
                return
            task_logger.info(f"开始处理任务，当前task对象: {task}")
            if task is None: return
            if PIPELINE_STAGE_FETCH_INFO in completed_stages:
                task_logger.info("跳过采集视频信息（checkpoint已完成）")
            else:
                self._fetch_video_info(task_id, task['youtube_url'], task_logger)
                _raise_if_cancelled(task_id, task_logger)
                task = get_task(task_id)
                if task is None or task['status'] == TASK_STATES['FAILED']: return
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_FETCH_INFO)
            if self.config.get('TRANSLATE_TITLE', True) or self.config.get('TRANSLATE_DESCRIPTION', True):
                if PIPELINE_STAGE_TRANSLATE_CONTENT in completed_stages:
                    task_logger.info("跳过标题/描述翻译（checkpoint已完成）")
                else:
                    ok = self._translate_content(task_id, task_logger)
                    task = get_task(task_id)
                    if ok: completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_TRANSLATE_CONTENT)
                    elif task is not None and task['status'] == TASK_STATES['AWAITING_REVIEW']: return
                    elif task is not None and task['status'] == TASK_STATES['FAILED']: return
                _raise_if_cancelled(task_id, task_logger)
            if self.config.get('GENERATE_TAGS', True) or is_preset_tags_effective(self.config):
                if PIPELINE_STAGE_GENERATE_TAGS in completed_stages:
                    task_logger.info("跳过标签生成（checkpoint已完成）")
                else:
                    ok = self._generate_tags(task_id, task_logger)
                    if ok: completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_GENERATE_TAGS)
                _raise_if_cancelled(task_id, task_logger)
            if self.config.get('RECOMMEND_PARTITION', False):
                if PIPELINE_STAGE_RECOMMEND_PARTITION in completed_stages:
                    task_logger.info("跳过分区推荐（checkpoint已完成）")
                else:
                    ok = self._recommend_partition(task_id, task_logger)
                    if ok: completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_RECOMMEND_PARTITION)
                task = get_task(task_id)
                _raise_if_cancelled(task_id, task_logger)
            if self.config.get('CONTENT_MODERATION_ENABLED', False):
                if PIPELINE_STAGE_MODERATE_CONTENT in completed_stages:
                    task_logger.info("跳过内容审核（checkpoint已完成）")
                else:
                    self._moderate_content(task_id, task_logger)
                    task = get_task(task_id)
                    if task is not None and task['status'] == TASK_STATES['AWAITING_REVIEW']:
                        completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_MODERATE_CONTENT)
                        return
                    completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_MODERATE_CONTENT)
                _raise_if_cancelled(task_id, task_logger)
            task = get_task(task_id)
            if task is None: return
            if PIPELINE_STAGE_DOWNLOAD_VIDEO in completed_stages:
                task_logger.info("跳过下载视频文件（checkpoint已完成）")
            else:
                self._download_video_file(task_id, task['youtube_url'], task_logger)
                _raise_if_cancelled(task_id, task_logger)
                task = get_task(task_id)
                if task is not None and task['status'] == TASK_STATES['FAILED']: return
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_DOWNLOAD_VIDEO)
            subtitle_translation_enabled = _as_bool(self.config.get('SUBTITLE_TRANSLATION_ENABLED', False))
            subtitle_embed_enabled = _as_bool(self.config.get('SUBTITLE_EMBED_IN_VIDEO', True))
            if subtitle_translation_enabled or subtitle_embed_enabled:
                if PIPELINE_STAGE_TRANSLATE_SUBTITLE in completed_stages:
                    task_logger.info("跳过字幕处理（checkpoint已完成）")
                else:
                    ok = self._translate_subtitle(task_id, task_logger)
                    task = get_task(task_id)
                    if ok: completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_TRANSLATE_SUBTITLE)
                _raise_if_cancelled(task_id, task_logger)
            if self.config.get('AUTO_MODE_ENABLED', False):
                task = get_task(task_id)
                upload_target = _get_task_upload_target(task)
                if task and _task_has_upload_response(task, upload_target):
                    task_logger.info("检测到已有上传响应，跳过上传（避免重复上传）")
                    completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_UPLOAD_TO_ACFUN)
                elif PIPELINE_STAGE_UPLOAD_TO_ACFUN in completed_stages:
                    task_logger.info("跳过上传（checkpoint已完成）")
                else:
                    # 上传不占下载并发：先归还下载配额再进上传链，上传走独立配额
                    _release_download_slot_for_upload_phase()
                    self._upload_to_target(task_id, task_logger)
                    _raise_if_cancelled(task_id, task_logger)
                    task = get_task(task_id)
                    upload_target = _get_task_upload_target(task)
                    if task and task.get('status') == TASK_STATES['AWAITING_REVIEW']: return
                    if task and (_task_has_upload_response(task, upload_target) or task.get('status') == TASK_STATES['COMPLETED']):
                        completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_UPLOAD_TO_ACFUN)
            task = get_task(task_id)
            if task is not None:
                upload_target = _get_task_upload_target(task)
                if task['status'] == TASK_STATES['AWAITING_REVIEW']:
                    task_logger.info("任务当前处于人工审核状态，保留待审核状态")
                elif task['status'] != TASK_STATES['COMPLETED'] and task['status'] != TASK_STATES['FAILED']:
                    if not self.config.get('AUTO_MODE_ENABLED', False) or not _task_has_upload_response(task, upload_target):
                        if not task_has_downloaded_video(task):
                            # 没有成品视频却标成准备上传 → 永远传不上去，还会堵住上传队列
                            update_task(
                                task_id,
                                status=TASK_STATES['FAILED'],
                                error_message='处理流程结束但没有生成本地视频文件，无法上传',
                                upload_progress=None,
                                suppress_notification=True,
                            )
                            task_logger.error("处理流程结束但没有生成本地视频文件，已标记失败（不再进入上传队列）")
                            return
                        update_task(task_id, status=TASK_STATES['READY_FOR_UPLOAD'])
                        task_logger.info("任务处理完成，标记为准备上传")
                    else:
                        update_task(task_id, status=TASK_STATES['COMPLETED'])
                        task_logger.info("任务处理并上传完成")
            else:
                update_task(task_id, status=TASK_STATES['READY_FOR_UPLOAD'])
        except TaskDeferredError as defer_exc:
            # 下载被暂停 / YouTube 限流：任务退回等待队列，已完成的阶段存在 checkpoint 里。
            # 限流场景要保留退避说明（error_category=rate_limited + error_at），
            # 调度器据此判断冷却是否到期，所以不能像暂停那样一把清空。
            task_logger.info("任务已推迟，退回等待队列")
            try:
                if getattr(defer_exc, 'keep_error_message', False):
                    update_task(task_id, status=TASK_STATES['PENDING'])
                else:
                    update_task(task_id, status=TASK_STATES['PENDING'], error_message=None)
            except Exception as _defer_err:
                task_logger.warning(f"推迟任务时写库失败: {_defer_err}")
        except TaskCancelledError:
            task_logger.info("任务已取消，停止后续处理")
            finalize_cancelled_task(task_id, "任务已取消")
        except Exception as e:
            task_logger.error(f"任务处理过程中发生错误: {str(e)}")
            import traceback
            task_logger.error(traceback.format_exc())
            update_task(task_id, status=TASK_STATES['FAILED'], error_message=str(e))
        finally:
            clear_task_cancel(task_id, clear_flag=True)
            # 兜底清掉可能残留的暂停标记，避免影响该任务下一次「停止」
            clear_task_pause(task_id)
            # 单独启动的绕过标记随任务线程结束一并清除
            clear_pause_bypass(task_id)
            # 让位标记的落库结果已在 finalize_cancelled_task / update_task 里处理，这里只清内存标记
            clear_task_preempt(task_id)
            if slot_acquired:
                if slot_token is not None:
                    # 按令牌归还：被看门狗强制交还过时只清标记，不会重复扣减
                    with _TASK_SLOT_LOCK:
                        _TASK_SLOT_OWNERS.pop(task_id, None)
                    try: active_task_semaphore.release_token(slot_token)
                    except Exception: pass
                else:
                    try: active_task_semaphore.release()
                    except Exception: pass
            try: gc.collect()
            except Exception: pass
            import threading, time
            def delayed_check():
                time.sleep(1)
                self._check_and_start_next_pending_task()
            threading.Thread(target=delayed_check, daemon=True).start()

    def _log_pending_order(self, candidates):
        """等待处理队列的顺序只在变化时打一次日志，便于确认重启后按进度排了序。"""
        global _LAST_PENDING_ORDER_SIG
        try:
            head = candidates[:8]
            signature = tuple(
                (t.get('id'), round(_download_progress_ratio(t), 4)) for t in head
            ) + (len(candidates),)
            if signature == _LAST_PENDING_ORDER_SIG:
                return
            _LAST_PENDING_ORDER_SIG = signature
            preview = ' → '.join(
                f"{str(t.get('id'))[:8]}({_download_progress_ratio(t) * 100:.1f}%)" for t in head
            )
            logger.info(f"等待处理队列顺序（按已下载比例从高到低）: {preview}（共 {len(candidates)} 个）")
        except Exception as e:
            logger.debug(f"输出等待队列顺序失败（忽略）: {e}")

    def _check_and_start_next_pending_task(self):
        # 「准备上传但没有本地视频」的任务永远传不上去，先退回等待处理重新下载
        try:
            requeue_upload_tasks_without_video()
        except Exception as e:
            logger.debug(f"[上传队列] 回收无视频准备上传任务失败（忽略）: {e}")
        # 已下载完成、只差上传的任务先转上传队列：上传并发独立于下载并发，
        # 不能因为下载配额满了就把「下载 100%」的任务一直卡在等待处理。
        try:
            promote_downloaded_pending_tasks(self.config)
        except Exception as e:
            logger.debug(f"[上传队列] 已下载任务转上传失败（忽略）: {e}")
        # 上传队列补位：进程启动恢复后、以及每 30 秒扫描时，把排队的上传任务接上
        try:
            pump_upload_queue('定时扫描')
        except Exception:
            pass
        # 定时上传：把到达计划时间的任务转入上传队列
        try:
            poll_scheduled_uploads()
        except Exception:
            pass
        try:
            from modules.config_manager import load_config
            latest_config = load_config()
            # 并发跟随「下载并发数量」，改完设置无需重启即可生效
            self.max_concurrent_tasks = get_download_concurrency(latest_config)
        except Exception as e:
            logger.debug(f"读取最新配置失败，沿用当前配置: {e}")
        
        self._refresh_runtime_limits(force=False)

        # 「暂停下载」只拦下载：上传队列在上面已经补过位了，这里直接收手，
        # 不启动任何新任务；已经在跑的下载不会被中断，会自然跑完。
        if is_download_paused():
            logger.debug("下载已暂停：跳过本轮待处理任务启动（上传队列不受影响）")
            return

        # 下载背压：准备上传积压达上限时自动暂停新下载（迟滞恢复，上传队列不受影响）
        try:
            backpressure_blocked, _ready_count = _download_backpressure_should_block()
            if backpressure_blocked:
                return
        except Exception as e:
            logger.debug(f"[下载背压] 判断失败（忽略，按未阻断处理）: {e}")

        max_concurrent = get_download_concurrency(self.config)
        if _should_reduce_concurrency():
            max_concurrent = max(1, max_concurrent // 2)
            logger.info(f"检测到高内存使用，降低并发数至 {max_concurrent}")

        # 这里不再做「实际运行数超过上限就自动让位」的自愈：
        # 刚让位的线程可能还没真正退出，扫描会把它们再次判定为「在跑」，
        # 于是每 5 秒让位一次、再恢复一次，任务永远在下载和排队之间来回跳，
        # 既下载不完也传不上去。并发收紧只在设置真正下调时处理一次。

        active_task_ids = _get_active_task_ids()
        pending_tasks = [
            task for task in get_tasks_by_status(TASK_STATES['PENDING'])
            if task.get('id') not in active_task_ids and not is_task_cancelled(task.get('id'))
        ]
        # 用户手动点了「继续」的暂停任务也进入本次候选：带 queue_priority 标记，
        # 排在普通 pending 之前；拿到配额后 schedule_task 会清掉标记。
        paused_resume_tasks = [
            task for task in get_tasks_by_status(TASK_STATES['PAUSED'])
            if int(task.get('queue_priority') or 0) >= 1
            and task.get('id') not in active_task_ids
            and not is_task_cancelled(task.get('id'))
        ]
        # 暂停时已经下载了一部分（download_progress > 0 且没有成品视频）的任务：
        # 恢复下载后自动参与调度并优先续传（yt-dlp 断点续传），无需手动点「继续」；
        # 排序键按已下载比例从大到小，它们天然排在从未下载过的 pending 任务前面。
        paused_partial_tasks = [
            task for task in get_tasks_by_status(TASK_STATES['PAUSED'])
            if float(task.get('download_progress') or 0) > 0
            and not str(task.get('video_path_local') or '').strip()
            and task.get('id') not in active_task_ids
            and not is_task_cancelled(task.get('id'))
        ]
        # 两个暂停来源可能重叠（手动继续 + 有下载进度），按 id 去重合并；
        # 有下载进度的打上 _sort_priority=2，排在手动继续(1)和普通 pending 之前
        _paused_candidates = {t['id']: t for t in paused_resume_tasks}
        for _t in paused_partial_tasks:
            _t['_sort_priority'] = 2
            _paused_candidates.setdefault(_t['id'], _t)
        candidates = list(_paused_candidates.values()) + pending_tasks
        if candidates:
            # 被 YouTube 限流的任务在冷却期内不参与调度：否则扫描会每 30 秒把它们
            # 重新拉起来继续撞风控，退避就形同虚设。
            ready_candidates = []
            cooling = 0
            for _task in candidates:
                if rate_limit_retry_ready(_task):
                    ready_candidates.append(_task)
                else:
                    cooling += 1
            if cooling:
                logger.info(f"{cooling} 个任务处于 YouTube 限流冷却期，本轮跳过（到期后自动重试）")
            candidates = ready_candidates
        if not candidates:
            if active_task_ids:
                logger.info(f"当前没有可启动的任务（{len(active_task_ids)} 个任务线程处于活动状态）")
            else:
                logger.info("没有pending任务需要启动")
            return

        if task_semaphore is None:
            init_task_semaphore(max_concurrent)
        slots_active = task_semaphore.active if task_semaphore else 0
        free_slots = max(0, max_concurrent - slots_active)
        # 并发让位的任务插在最前面：有空配额先把它们接着跑完，再考虑 pending。
        # 注意顺序——必须在「没有待处理任务就返回」之前，否则只有让位任务、
        # 没有待处理任务时会永远恢复不了。
        if free_slots > 0:
            resumed = self._resume_preempted_tasks(free_slots)
            if resumed > 0:
                logger.info(f"本轮已恢复 {resumed} 个并发让位任务继续处理")
                slots_active = task_semaphore.active if task_semaphore else slots_active
                free_slots = max(0, max_concurrent - slots_active)
        if free_slots <= 0:
            logger.info(
                f"当前并发配额已满（{slots_active}/{max_concurrent}），"
                f"{len(candidates)} 个任务排队等待空位"
            )
            return

        # 手动继续（queue_priority=1）优先 → 已下载比例高的优先（重启后能续传）
        # → 有下载数据优先 → 创建时间
        candidates.sort(key=pending_task_sort_key)
        self._log_pending_order(candidates)
        started = 0
        for next_task in candidates:
            if started >= free_slots:
                break
            if task_semaphore is not None and task_semaphore.active >= max_concurrent:
                break
            tid = next_task['id']
            _shown_prio = next_task.get('_sort_priority')
            if _shown_prio is None:
                _shown_prio = int(next_task.get('queue_priority') or 0)
            logger.info(
                f"准备启动任务: {tid[:8]}... "
                f"(状态={next_task.get('status')}, 优先级={int(_shown_prio)}, "
                f"已下载={_download_progress_ratio(next_task) * 100:.1f}%)"
            )
            job_id = self.schedule_task(tid)
            if job_id == f"thread_{tid}":
                started += 1
                logger.info(f"任务已启动: {tid[:8]}...")
            elif job_id == TASK_WAITING_FOR_SLOT:
                break
            else:
                logger.warning(f"启动任务失败: {tid[:8]}...")

    def _fetch_video_info(self, task_id, youtube_url, task_logger):
        from modules.youtube_handler import download_video_data
        task_logger.info(f"采集视频信息: {youtube_url}")
        update_task(task_id, status='fetching_info')
        _raise_if_cancelled(task_id, task_logger)
        cookies_path = resolve_youtube_cookies_path(self.config, task_logger)
        if cookies_path:
            is_valid, error_msg = validate_cookies(cookies_path, "YouTube")
            if not is_valid:
                task_logger.error(f"YouTube Cookies验证失败: {error_msg}")
                cookies_path = None
        try:
            cancel_event = get_task_cancel_event(task_id)
            success, result = download_video_data(youtube_url, task_id, cookies_path, skip_download=True, cancel_event=cancel_event)
        except Exception as e:
            if is_task_cancelled(task_id): raise TaskCancelledError("任务已取消")
            task_logger.error(f"采集视频信息时发生异常: {str(e)}")
            update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"采集信息异常: {str(e)}")
            return
        if success:
            task_logger.info("视频信息采集成功")
            metadata_path = result.get('metadata_path')
            video_title = ""
            video_description = ""
            if metadata_path and os.path.exists(metadata_path):
                try:
                    with open(metadata_path, 'r', encoding='utf-8') as f:
                        metadata = json.load(f)
                        video_title = metadata.get('title', '')
                        video_description = metadata.get('description', '')
                except Exception as e: task_logger.error(f"读取视频元数据失败: {str(e)}")
            update_task(task_id, status='info_fetched', video_title_original=video_title, description_original=video_description, cover_path_local=result.get('cover_path', ''), metadata_json_path_local=metadata_path)
        else:
            task_logger.error(f"视频信息采集失败: {result}")
            update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"采集信息失败: {result}")

    def _clean_partial_downloads(self, task_id, task_logger=None):
        """清理任务目录里残留的半成品下载文件（*.part / *.ytdl / *.temp）。

        中断过的下载会留下碎片和 .ytdl 状态文件，续传时若碎片已被破坏（例如多个进程同时
        写同一个任务目录），yt-dlp 会报 "Unable to download video: [Errno 2] No such file
        或 directory: ...part-FragNNN"。这种情况下重新下载前必须先清掉这些残留。
        只删碎片，保留 video.mp4 / video.webp / metadata.json 等成品文件。
        """
        removed = 0
        task_dir = os.path.join(DOWNLOADS_DIR, task_id)
        if not os.path.isdir(task_dir):
            return 0
        suffixes = ('.part', '.ytdl', '.temp')
        try:
            with os.scandir(task_dir) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file():
                            continue
                        name = entry.name.lower()
                        if any(s in name for s in suffixes):
                            os.remove(entry.path)
                            removed += 1
                    except OSError:
                        continue
        except OSError:
            return removed
        if removed and task_logger:
            task_logger.info(f"已清理 {removed} 个未完成的下载碎片文件，准备重新下载")
        return removed

    def _download_video_file(self, task_id, youtube_url, task_logger):
        """下载视频本体。返回 True 表示视频已就绪；False 表示失败（状态与原因已写入任务）。"""
        from modules.youtube_handler import download_video_data
        if is_download_paused() and not task_pause_bypass_active(task_id):
            # 暂停下载期间绝不新开下载：任务原样退回等待队列（进度/checkpoint 都保留），
            # 恢复下载后会从断点接着跑，既不算失败也不丢已完成的阶段。
            # 「单独启动」的任务（绕过名单内）不受此限制。
            task_logger.info("下载已暂停：本任务推迟下载，退回等待队列")
            raise TaskDeferredError("下载已暂停")
        task_logger.info(f"审核通过，开始下载视频文件: {youtube_url}")
        # 进入下载阶段即清掉历史错误信息：否则上一轮失败、这一轮成功的任务
        # 会一直把旧错误挂在界面上，看起来像还在报错。
        update_task(task_id, status=TASK_STATES['DOWNLOADING'], error_message=None)
        _raise_if_cancelled(task_id, task_logger)
        # 注册到下载限速控制器：让总带宽按「当前实际在下载的任务数」动态分配，
        # 任务结束后注销；实现「并发设 4 但只有 1 个在下载时吃满带宽、多个同时下载时自动均分」。
        get_download_rate_controller().register(task_id)
        cookies_path = resolve_youtube_cookies_path(self.config, task_logger)
        if cookies_path:
            is_valid, error_msg = validate_cookies(cookies_path, "YouTube")
            if not is_valid:
                task_logger.error(f"YouTube Cookies验证失败: {error_msg}")
                cookies_path = None
        def progress_callback(progress_info):
            percent = progress_info.get('percent', 0)
            progress_msg = f"{percent:.1f}%"
            task_logger.debug(f"下载进度: {progress_msg}")
            # yt-dlp 会直接给出速度文本（如 "1.23MiB/s"），转成 bytes/s 存库供列表展示
            speed_bps = parse_speed_text(progress_info.get('speed'))
            # 已下载比例落库：重启后据此把下载得最多的任务排到前面续跑
            try:
                ratio = max(0.0, min(1.0, float(percent) / 100.0))
            except (TypeError, ValueError):
                ratio = None
            # DASH 视频流/音频流各自百分比：界面分两行显示
            stream_progress = None
            try:
                sp = progress_info.get('stream_percents')
                if isinstance(sp, dict) and (sp.get('video') is not None or sp.get('audio') is not None):
                    stream_progress = json.dumps({
                        'video': round(float(sp['video']), 1) if sp.get('video') is not None else None,
                        'audio': round(float(sp['audio']), 1) if sp.get('audio') is not None else None,
                    }, ensure_ascii=False)
            except (TypeError, ValueError):
                pass
            update_task(
                task_id,
                upload_progress=progress_msg,
                progress_speed=speed_bps,
                download_progress=ratio,
                stream_progress=stream_progress,
                silent=True,
            )

        last_error = ''
        try:
            for attempt in (1, 2):
                try:
                    cancel_event = get_task_cancel_event(task_id)
                    success, result = download_video_data(youtube_url, task_id, cookies_path, only_video=True, progress_callback=progress_callback, cancel_event=cancel_event)
                except Exception as e:
                    if is_task_cancelled(task_id): raise TaskCancelledError("任务已取消")
                    task_logger.error(f"下载视频文件时发生异常: {str(e)}")
                    success, result = False, str(e)
                if is_task_cancelled(task_id): raise TaskCancelledError("任务已取消")
                if success:
                    task_logger.info("视频文件下载成功")
                    # 真的下成功了就把限流标记清掉，别让残留标记影响下一次调度判断
                    clear_rate_limit_backoff(task_id, task_logger)
                    task = get_task(task_id)
                    update_data = {'status': TASK_STATES['DOWNLOADED'], 'video_path_local': result.get('video_path', ''), 'upload_progress': None, 'download_progress': 1.0, 'error_message': None}
                    if task is not None:
                        if result.get('metadata_path') and not task.get('metadata_json_path_local'): update_data['metadata_json_path_local'] = result.get('metadata_path')
                        if result.get('cover_path') and not task.get('cover_path_local'): update_data['cover_path_local'] = result.get('cover_path')
                    update_task(task_id, **update_data)
                    return True
                last_error = str(result)
                task_logger.error(f"视频文件下载失败（第 {attempt} 次）: {last_error}")
                if attempt == 1:
                    if is_download_paused() and not task_pause_bypass_active(task_id):
                        # 第一次失败恰好赶上用户按了暂停：不再重试，退回队列等恢复
                        task_logger.info("下载已暂停：不再重试下载，任务退回等待队列")
                        raise TaskDeferredError("下载已暂停")
                    # 续传失败多半是碎片损坏，清掉碎片再整段重下一次
                    if self._clean_partial_downloads(task_id, task_logger) > 0:
                        update_task(task_id, status=TASK_STATES['DOWNLOADING'], upload_progress='0.0%', download_progress=0.0, error_message=None)
                        continue
                break
            # YouTube 限流不是「内容真的没了」：退回等待队列冷却一段时间，等风控窗口
            # 过去后由调度扫描自动重试。只有连续命中超过上限才按真失败处理。
            if is_rate_limited_error(last_error):
                if mark_rate_limit_backoff(task_id, last_error, task_logger):
                    raise TaskDeferredError("YouTube 限流，已推迟重试", keep_error_message=True)
                task_logger.error(
                    f"YouTube 限流已连续命中 {RATE_LIMIT_MAX_ATTEMPTS} 次，判定失败（请检查网络出口 IP 或配置代理）"
                )
            update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"下载视频失败: {last_error}")
            return False
        finally:
            get_download_rate_controller().unregister(task_id)

    def _recover_cover_path(self, task_id, cover_path, task_logger):
        downloads_dir_real = os.path.realpath(DOWNLOADS_DIR)
        def _is_within_downloads(path):
            path_real = os.path.realpath(path)
            try: return os.path.commonpath([downloads_dir_real, path_real]) == downloads_dir_real, path_real
            except ValueError: return False, path_real
        if cover_path:
            cover_ok, cover_real = _is_within_downloads(cover_path)
            if cover_ok and os.path.isfile(cover_real): return cover_real
        task_dir_ok, task_dir = _is_within_downloads(os.path.join(DOWNLOADS_DIR, task_id))
        if not task_dir_ok: task_dir = ''
        if task_dir and os.path.isdir(task_dir):
            cover_candidates = ['cover.jpg', 'cover.png', 'cover.webp', 'thumbnail.jpg', 'thumbnail.png', 'thumbnail.webp']
            for name in cover_candidates:
                candidate_ok, candidate = _is_within_downloads(os.path.join(task_dir, name))
                if candidate_ok and os.path.isfile(candidate):
                    update_task(task_id, cover_path_local=candidate, silent=True)
                    return candidate
            try:
                with os.scandir(task_dir) as entries:
                    for entry in entries:
                        entry_ok, entry_path = _is_within_downloads(entry.path)
                        if entry_ok and entry.is_file() and entry.name.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')) and os.path.isfile(entry_path):
                            update_task(task_id, cover_path_local=entry_path, silent=True)
                            return entry_path
            except OSError: pass
        return ''

    def _ensure_upload_cover(self, task_id, task, task_logger):
        """上传前确保封面可用：本地恢复失败时，自动从源视频重新抓取封面。"""
        cover_path = task.get('cover_path_local', '') if task else ''
        cover_path = self._recover_cover_path(task_id, cover_path, task_logger)
        if cover_path:
            return cover_path
        youtube_url = task.get('youtube_url', '') if task else ''
        if not youtube_url:
            return ''
        task_logger.info(f"本地封面缺失，尝试重新抓取封面: {youtube_url}")
        try:
            from modules.youtube_handler import download_video_data
            cookies_path = resolve_youtube_cookies_path(self.config, task_logger)
            if cookies_path:
                is_valid, _ = validate_cookies(cookies_path, "YouTube")
                if not is_valid:
                    cookies_path = None
            # 注意：必须同时传 only_video=True，否则 download_video_data 会清空任务目录、连已下载的视频一起删除
            success, result = download_video_data(youtube_url, task_id, cookies_path, skip_download=True, only_video=True, cancel_event=get_task_cancel_event(task_id))
            if is_task_cancelled(task_id): raise TaskCancelledError("任务已取消")
            if success and isinstance(result, dict) and result.get('cover_path') and os.path.isfile(result.get('cover_path')):
                cover_path = result.get('cover_path')
                # 安全校验：确认视频文件没有被误删
                video_local = task.get('video_path_local', '') if task else ''
                if video_local and not os.path.exists(video_local):
                    task_logger.error(f"封面重抓后视频文件丢失: {video_local}")
                    return ''
                update_task(task_id, cover_path_local=cover_path, silent=True)
                task_logger.info(f"封面重新抓取成功: {cover_path}")
                return cover_path
            task_logger.warning(f"封面重新抓取失败: {result}")
        except TaskCancelledError:
            raise
        except Exception as e:
            task_logger.warning(f"封面重新抓取异常: {str(e)}")
        return ''

    def _translate_content(self, task_id, task_logger):
        from modules.ai_enhancer import translate_video_metadata
        task = get_task(task_id)
        if not task: return
        update_task(task_id, status=TASK_STATES['TRANSLATING'])
        upload_target = _get_task_upload_target(task)
        effective_limits = _get_effective_metadata_limits(upload_target)
        openai_config = {'OPENAI_API_KEY': self.config.get('OPENAI_API_KEY', ''), 'OPENAI_BASE_URL': self.config.get('OPENAI_BASE_URL', ''), 'OPENAI_MODEL_NAME': self.config.get('OPENAI_MODEL_NAME', 'gpt-3.5-turbo'), 'OPENAI_THINKING_ENABLED': self.config.get('OPENAI_THINKING_ENABLED', False), 'OPENAI_ENABLED': self.config.get('OPENAI_ENABLED', True), 'FALLBACK_OPENAI_API_KEY': self.config.get('FALLBACK_OPENAI_API_KEY', ''), 'FALLBACK_OPENAI_BASE_URL': self.config.get('FALLBACK_OPENAI_BASE_URL', ''), 'FALLBACK_OPENAI_MODEL_NAME': self.config.get('FALLBACK_OPENAI_MODEL_NAME', ''), 'FIXED_PARTITION_ID': self.config.get('FIXED_PARTITION_ID', '')}
        openai_config = _backfill_openai_config(openai_config)
        for prompt_key in ('METADATA_TRANSLATE_MODE', 'METADATA_TRANSLATE_TEXT', 'METADATA_DESC_RETRY_MODE', 'METADATA_DESC_RETRY_TEXT'):
            if prompt_key in self.config: openai_config[prompt_key] = self.config[prompt_key]
        translate_title = bool(self.config.get('TRANSLATE_TITLE', True) and task.get('video_title_original'))
        translate_description = bool(self.config.get('TRANSLATE_DESCRIPTION', True) and task.get('description_original'))
        if not translate_title and not translate_description: return True
        translated = translate_video_metadata(task.get('video_title_original', ''), task.get('description_original', ''), target_language="zh-CN", openai_config=openai_config, task_id=task_id, translate_title=translate_title, translate_description=translate_description, title_limit=effective_limits['title_limit'], description_limit=effective_limits['description_limit'])
        updates = {}
        requested_fields = set(translated.get('requested_fields') or [])
        if translate_title and 'title' in requested_fields: updates['video_title_translated'] = translated.get('title', '')
        if translate_description and 'description' in requested_fields: updates['description_translated'] = translated.get('description', '')
        if translated.get('success'):
            if updates:
                updates['error_message'] = None
                updates['error_category'] = None
                update_task(task_id, **updates)
            return True
        review_message = translated.get('error_message') or _build_missing_translation_review_message(requested_fields)
        updates.update({'status': TASK_STATES['AWAITING_REVIEW'], 'error_message': review_message, 'error_category': METADATA_TRANSLATION_ERROR_CATEGORY})
        update_task(task_id, **updates)
        return False

    def _ensure_required_translations_ready(self, task_id, task, task_logger, allow_missing_translations=False):
        missing_fields = _get_missing_required_translation_fields(task, self.config)
        if not missing_fields: return True
        missing_message = _build_missing_translation_review_message(missing_fields)
        if allow_missing_translations: return True
        update_task(task_id, status=TASK_STATES['AWAITING_REVIEW'], error_message=missing_message, error_category=METADATA_TRANSLATION_ERROR_CATEGORY, upload_progress=None)
        return False

    def _translate_subtitle(self, task_id, task_logger, embed_in_video_override=None):
        task = get_task(task_id)
        if not task: return False
        translation_enabled = _as_bool(self.config.get('SUBTITLE_TRANSLATION_ENABLED', False))
        config_embed_enabled = _as_bool(self.config.get('SUBTITLE_EMBED_IN_VIDEO', True))
        should_embed_subtitle = bool(embed_in_video_override) if embed_in_video_override is not None else config_embed_enabled
        embed_quality_state = str(task.get('subtitle_quality_state') or '').strip().lower() or 'ok'
        qc_failed = task.get('subtitle_qc_failed') == 1
        qc_reason = task.get('subtitle_qc_reason')
        qc_cleared = False
        escape_hatch_active = False
        block_reason = None
        def _embed_guard(subtitle_file, *, asr_artifact=True):
            nonlocal block_reason
            state = embed_quality_state if asr_artifact else 'ok'
            allowed = _subtitle_embed_allowed(self.config, state, qc_failed, qc_cleared=qc_cleared, qc_reason=qc_reason, task_logger=task_logger)
            if not allowed and block_reason is None:
                reasons = _subtitle_block_reasons(self.config, state, qc_failed, qc_cleared=qc_cleared, qc_reason=qc_reason)
                if reasons: block_reason = reasons[0]
            return allowed
        def _ensure_asr_qc(subtitle_file):
            nonlocal qc_cleared, qc_failed, block_reason
            if qc_cleared: return True
            allowed, cleared, reason = self._ensure_asr_subtitle_qc(task_id, subtitle_file, task_logger, embed_quality_state)
            if cleared:
                qc_cleared = True
                qc_failed = False
            if not allowed and block_reason is None: block_reason = reason or 'subtitle_qc_rejected'
            return allowed
        def _quarantine_if_asr_artifact(subtitle_file):
            if _is_asr_subtitle_artifact(task_id, subtitle_file): self._quarantine_rejected_subtitle(subtitle_file, task_logger)
        def _block_warning(fallback='asr_failed_block_embed'):
            return _block_reason_to_warning(block_reason) if block_reason else fallback
        update_task(task_id, status=TASK_STATES['TRANSLATING_SUBTITLE'])
        try:
            task_dir = os.path.join(DOWNLOADS_DIR, task_id)
            subtitle_files = []
            try:
                for name in os.listdir(task_dir):
                    if not isinstance(name, str): continue
                    lower = name.lower()
                    if lower.endswith('.srt'): subtitle_files.append(os.path.join(task_dir, name))
                    elif lower.endswith('.vtt'):
                        vtt_path = os.path.join(task_dir, name)
                        srt_path = self._convert_vtt_to_srt(vtt_path, task_logger)
                        if srt_path and os.path.exists(srt_path): subtitle_files.append(srt_path)
                        else: subtitle_files.append(vtt_path)
            except Exception: pass
            if not subtitle_files:
                if _is_asr_enabled(self.config):
                    out_path = None
                    try:
                        from modules.speech_recognition import create_speech_recognizer_from_config
                        recognizer = create_speech_recognizer_from_config(self.config, task_id)
                    except Exception as e:
                        task_logger.error(f"创建语音识别器失败: {e}")
                        recognizer = None
                    if recognizer and task is not None:
                        video_path = task.get('video_path_local')
                        if video_path and os.path.exists(video_path):
                            prev_status = TASK_STATES['TRANSLATING_SUBTITLE']
                            try:
                                _t = get_task(task_id)
                                prev_status = _t['status'] if _t else prev_status
                                update_task(task_id, status=TASK_STATES['ASR_TRANSCRIBING'])
                                asr_subtitle_path = os.path.join(task_dir, f"asr_{task_id}.srt")
                                out_path = None
                                update_task(task_id, asr_warning_message=None, subtitle_qc_failed=0, subtitle_qc_reason=None, subtitle_qc_score=None, subtitle_qc_checked_at=None, subtitle_warning_message=None, subtitle_quality_state=None)
                                qc_failed = False
                                qc_cleared = False
                                embed_quality_state = 'ok'
                                out_path = recognizer.transcribe_video_to_subtitles(video_path, asr_subtitle_path)
                                update_task(task_id, status=prev_status)
                            except Exception as e:
                                task_logger.error(f"语音识别过程中发生错误: {e}")
                                update_task(task_id, status=prev_status if 'prev_status' in locals() else TASK_STATES['TRANSLATING_SUBTITLE'])
                                out_path = None
                        if out_path and os.path.exists(out_path):
                            subtitle_files = [out_path]
                            asr_generated = True
                            embed_quality_state = str(getattr(recognizer, 'last_quality_state', '') or 'ok').strip().lower() or 'ok'
                            update_task(task_id, asr_warning_message=(getattr(recognizer, 'last_warning_message', '') or None), subtitle_quality_state=embed_quality_state)
                        else:
                            update_task(task_id, asr_warning_message=(getattr(recognizer, 'last_warning_message', '') or None), subtitle_quality_state=(str(getattr(recognizer, 'last_quality_state', '') or 'failed').strip().lower() or 'failed'))
                            if getattr(recognizer, 'last_error_message', ''):
                                _t = get_task(task_id)
                                prev_error = _t.get('error_message') if _t else None
                                merged_error = f"{prev_error}\n{recognizer.last_error_message}" if prev_error else recognizer.last_error_message
                                update_task(task_id, error_message=merged_error)
                            self._mark_subtitle_issue(task_id, 'asr_no_subtitle')
                            return True
                    else: return True
                else: return True
            asr_generated = len(subtitle_files) == 1 and _is_asr_subtitle_artifact(task_id, subtitle_files[0])
            if asr_generated:
                asr_subtitle_path = subtitle_files[0]
                if embed_quality_state == 'failed':
                    block_embed = _as_bool(self.config.get('ASR_FAILURE_BLOCKS_EMBED', True))
                    if block_embed:
                        self._quarantine_rejected_subtitle(asr_subtitle_path, task_logger)
                        update_task(task_id, subtitle_warning_message='asr_failed_block_embed', upload_progress=None)
                        return True
                    escape_hatch_active = True
                if asr_subtitle_path and os.path.exists(asr_subtitle_path):
                    strict_qc = embed_quality_state == 'degraded'
                    qc_result = self._run_subtitle_qc(task_id, asr_subtitle_path, task_logger, strict=strict_qc)
                    if qc_result is SUBTITLE_QC_DISABLED:
                        qc_cleared = True
                        qc_failed = False
                    else:
                        if not _qc_result_allows_embed(qc_result, self.config):
                            reason_text = 'qc_unavailable' if qc_result is None else 'subtitle_qc_rejected'
                            self._quarantine_rejected_subtitle(asr_subtitle_path, task_logger)
                            update_task(task_id, subtitle_warning_message=reason_text, upload_progress=None)
                            return True
                        qc_cleared = True
                        qc_failed = False
            detected_list = []
            for f in subtitle_files:
                lang = self._detect_subtitle_language(f)
                detected_list.append((f, lang))
            zh_candidates = [f for f, lang in detected_list if str(lang).lower().startswith('zh')]
            en_candidates = [f for f, lang in detected_list if str(lang).lower().startswith('en')]
            if zh_candidates:
                subtitle_file = zh_candidates[0]
                subtitle_lang = 'zh'
                if should_embed_subtitle and _embed_guard(subtitle_file, asr_artifact=asr_generated) and _ensure_asr_qc(subtitle_file):
                    embedded_video_path = self._embed_subtitle_in_video(task_id, task['video_path_local'], subtitle_file, task_logger)
                    if embedded_video_path:
                        update_task(task_id, video_path_local=embedded_video_path, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, subtitle_warning_message=None)
                        return True
                    else:
                        update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, subtitle_warning_message='subtitle_embed_failed')
                        return False
                elif should_embed_subtitle:
                    _quarantine_if_asr_artifact(subtitle_file)
                    update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, subtitle_warning_message=_block_warning())
                    return True
                else:
                    update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang)
                    return True
            if not translation_enabled:
                subtitle_file = zh_candidates[0] if zh_candidates else (en_candidates[0] if en_candidates else subtitle_files[0])
                subtitle_lang = self._detect_subtitle_language(subtitle_file)
                if should_embed_subtitle and _embed_guard(subtitle_file, asr_artifact=asr_generated) and _ensure_asr_qc(subtitle_file):
                    embedded_video_path = self._embed_subtitle_in_video(task_id, task['video_path_local'], subtitle_file, task_logger)
                    if embedded_video_path:
                        update_task(task_id, video_path_local=embedded_video_path, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, subtitle_warning_message=None)
                        return True
                    update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, subtitle_warning_message='subtitle_embed_failed')
                    return False
                elif should_embed_subtitle:
                    _quarantine_if_asr_artifact(subtitle_file)
                    update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, subtitle_warning_message=_block_warning())
                    return True
                update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang)
                return True
            subtitle_file = en_candidates[0] if en_candidates else subtitle_files[0]
            subtitle_lang = self._detect_subtitle_language(subtitle_file)
            from modules.subtitle_translator import create_translator_from_config
            translator = create_translator_from_config(self.config, task_id)
            if not translator:
                update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, upload_progress=None, silent=True)
                return False
            translated_subtitle_path = os.path.join(task_dir, f"translated_{task_id}.srt")
            def progress_callback(progress, current, total):
                if is_task_cancelled(task_id): raise TaskCancelledError("任务已取消")
                update_task(task_id, upload_progress=f"{progress:.1f}%", silent=True)
            cancel_event = get_task_cancel_event(task_id)
            success = translator.translate_file(subtitle_file, translated_subtitle_path, progress_callback=progress_callback, cancel_event=cancel_event)
            if success:
                update_task(task_id, upload_progress=None, silent=True)
                if should_embed_subtitle and _embed_guard(translated_subtitle_path, asr_artifact=asr_generated) and _ensure_asr_qc(subtitle_file):
                    embedded_video_path = self._embed_subtitle_in_video(task_id, task['video_path_local'], translated_subtitle_path, task_logger)
                    if embedded_video_path:
                        update_task(task_id, video_path_local=embedded_video_path, subtitle_path_original=subtitle_file, subtitle_path_translated=translated_subtitle_path, subtitle_language_detected=subtitle_lang, subtitle_warning_message=None)
                    else:
                        update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=translated_subtitle_path, subtitle_language_detected=subtitle_lang, subtitle_warning_message='subtitle_embed_failed')
                elif should_embed_subtitle:
                    _quarantine_if_asr_artifact(subtitle_file)
                    update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=translated_subtitle_path, subtitle_language_detected=subtitle_lang, subtitle_warning_message=_block_warning())
                else:
                    update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=translated_subtitle_path, subtitle_language_detected=subtitle_lang)
                return True
            else:
                update_task(task_id, subtitle_path_original=subtitle_file, subtitle_path_translated=None, subtitle_language_detected=subtitle_lang, upload_progress=None, silent=True)
                return False
        except TaskCancelledError:
            update_task(task_id, upload_progress=None, silent=True)
            raise
        except Exception as e:
            task_logger.error(f"字幕翻译过程中发生错误: {str(e)}")
            update_task(task_id, subtitle_path_translated=None, upload_progress=None, silent=True)
            return False

    def _ensure_asr_subtitle_qc(self, task_id, subtitle_file, task_logger, quality_state, *, force_asr=None):
        is_asr_artifact = _is_asr_subtitle_artifact(task_id, subtitle_file)
        if force_asr is not None: is_asr_artifact = bool(force_asr)
        if not is_asr_artifact: return True, False, ''
        qc_result = self._run_subtitle_qc(task_id, subtitle_file, task_logger, strict=(str(quality_state or '').strip().lower() == 'degraded'))
        if qc_result is True: return True, True, ''
        if qc_result is SUBTITLE_QC_DISABLED: return True, False, ''
        if _qc_result_allows_embed(qc_result, self.config): return True, False, ''
        reason_text = 'qc_unavailable' if qc_result is None else 'subtitle_qc_rejected'
        self._quarantine_rejected_subtitle(subtitle_file, task_logger, force=bool(force_asr))
        update_task(task_id, subtitle_warning_message=reason_text, upload_progress=None)
        return False, False, reason_text

    def _quarantine_rejected_subtitle(self, subtitle_path, task_logger=None, *, force=False) -> str:
        if not force and not _is_asr_subtitle_artifact('', subtitle_path): return ''
        try:
            source = str(subtitle_path or '').strip()
            if not source or not os.path.exists(source): return ''
            target = f"{os.path.splitext(source)[0]}.rejected.txt"
            index = 1
            while os.path.exists(target):
                target = f"{os.path.splitext(source)[0]}.rejected.{index}.txt"
                index += 1
            os.replace(source, target)
            return target
        except Exception: return ''

    def _mark_subtitle_qc_unavailable(self, task_id, task_logger=None, detail='', blocks=None):
        if blocks is None: blocks = _as_bool(self.config.get('ASR_FAILURE_BLOCKS_EMBED', True))
        try:
            fields = {'subtitle_qc_reason': 'qc_unavailable', 'subtitle_qc_checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'upload_progress': None}
            if blocks: fields['subtitle_qc_failed'] = 1
            else:
                current = get_task(task_id) or {}
                prior_failed = current.get('subtitle_qc_failed') == 1
                fields['subtitle_qc_failed'] = 1 if prior_failed else 0
                if prior_failed: fields.pop('subtitle_qc_reason', None)
            update_task(task_id, **fields)
            return True
        except Exception: return False

    def _persist_qc_unavailable(self, task_id, task_logger=None, detail=''):
        persisted = self._mark_subtitle_qc_unavailable(task_id, task_logger, detail=detail)
        return persisted

    def _run_subtitle_qc(self, task_id: str, srt_path: str, task_logger, strict: bool = False):
        enabled_raw = self.config.get('SUBTITLE_QC_ENABLED', True)
        if not _as_bool(enabled_raw): return SUBTITLE_QC_DISABLED
        if not srt_path or not os.path.exists(srt_path):
            self._persist_qc_unavailable(task_id, task_logger, detail='missing_file')
            return None
        try:
            from modules.subtitle_qc import run_subtitle_qc
            result = run_subtitle_qc(srt_path, self.config, total_duration_s=self._resolve_qc_total_duration(task_id, task_logger), strict=bool(strict))
            update_task(task_id, subtitle_qc_failed=0 if result.passed else 1, subtitle_qc_reason=result.reason, subtitle_qc_score=float(result.score), subtitle_qc_checked_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
            return True if result.passed else False
        except Exception as e:
            self._persist_qc_unavailable(task_id, task_logger, detail=f'exception: {e}')
            return None

    def _resolve_qc_total_duration(self, task_id: str, task_logger=None):
        try:
            task = get_task(task_id)
            video_path = str(task.get('video_path_local') or '') if task else ''
            if not video_path or not os.path.exists(video_path): return None
            duration = self._get_video_duration(video_path, task_logger or logger)
            duration_value = float(duration or 0.0)
            return duration_value if duration_value > 0 else None
        except Exception: return None

    def _mark_subtitle_issue(self, task_id: str, reason: str, score=None):
        update_task(task_id, subtitle_qc_failed=1, subtitle_qc_reason=reason, subtitle_qc_score=score, subtitle_qc_checked_at=datetime.now().strftime('%Y-%m-%d %H:%M:%S'))

    def _detect_subtitle_language(self, subtitle_path):
        try:
            filename = os.path.basename(subtitle_path)
            name_without_ext = os.path.splitext(filename)[0]
            parts = name_without_ext.split('.')
            if len(parts) >= 2:
                lang_code = parts[-1].lower()
                if '-' in lang_code: lang_code = lang_code.split('-')[0]
                return lang_code
            return "auto"
        except Exception: return "auto"

    _KNOWN_HW_ENCODER_ERROR_PATTERNS = (
        'Unknown encoder "libx265"', "Unknown encoder 'libx265'", 'Unknown encoder "h264_nvenc"', 'Unknown encoder "hevc_nvenc"',
        "Unknown encoder 'h264_nvenc'", "Unknown encoder 'hevc_nvenc'", 'No NVENC capable devices found', 'Device not present',
        'No such filter: "subtitles"', "No such filter: 'subtitles'", 'Cannot load libnvidia-encode', 'Failed to query maximum',
        'Cannot find a CUDA capable', 'CUDA_ERROR_', 'nvcuda.dll', 'libnvcuvid', 'nvenc_load_functions', 'Could not initialize',
        'OpenEncodeSession failed', 'out of memory', 'InitializeEncoder failed', 'GPU is not in the list', 'Unknown encoder "h264_qsv"',
        'Unknown encoder "hevc_qsv"', "Unknown encoder 'h264_qsv'", "Unknown encoder 'hevc_qsv'", 'MFXInit', 'Error initializing an internal MFX session',
        'Error creating a MFX session', 'Error initializing the MFX video session', 'Unable to find', 'No device', 'Device creation failed',
        'iHD_drv_video.so', 'i965_drv_video.so', 'Unknown encoder "h264_amf"', 'Unknown encoder "hevc_amf"', "Unknown encoder 'h264_amf'",
        "Unknown encoder 'hevc_amf'", 'AMF initialization failed', 'AMFContext', 'AMF failed', 'amfrt64.dll', 'Unknown encoder "h264_vaapi"',
        'Unknown encoder "hevc_vaapi"', "Unknown encoder 'h264_vaapi'", "Unknown encoder 'hevc_vaapi'", 'Error creating a VAAPI device',
        'Failed to create VAAPI device', 'Failed to initialise VAAPI connection', 'No VA display found for device', 'vaInitialize',
        'vaDeriveImage', '/dev/dri/renderD128', 'libva', 'hwupload', 'A hardware device reference is required to upload frames to.',
        'Failed to configure output pad on Parsed_hwupload', 'Driver does not support the required nvenc API version',
        'The minimum required Nvidia driver for nvenc is', 'libamfrt64.so', "failed to load library 'libX11.so.6'",
        'cannot open shared object file', 'Assertion in generated code', 'Unrecognized option', 'Option not found', 'Error setting option',
        'Error applying encoder options', 'Error parsing options', 'Invalid option',
    )
    _HW_OPTION_ERROR_PATTERNS = ('Unrecognized option', 'Option not found', 'Error setting option', 'Error applying encoder options', 'Error parsing options', 'Invalid option')
    _HW_PROBE_DEFAULT_SIZE = '640x480'
    _HW_PROBE_RETRY_SIZE = '1280x720'
    _HW_PROBE_DURATION = '0.1'
    _HW_PROBE_DIMENSION_ERROR_PATTERNS = ('frame dimension less than the minimum supported value', 'invalid param (8)')
    _ASS_PLAY_RES_X = 1920
    _ASS_PLAY_RES_Y = 1080
    _FORCE_STYLE_APPEARANCE_KEYS = ('PrimaryColour', 'OutlineColour', 'BackColour', 'BorderStyle', 'Bold')
    _ASS_STYLE_BASE = {
        'FontSize': 56.0, 'Outline': 2.0, 'Shadow': 1.0, 'MarginV': 40.0, 'MarginL': 96.0, 'MarginR': 96.0, 'Alignment': 2,
        'BorderStyle': 1, 'Bold': 1, 'PrimaryColour': '&H00FFFFFF', 'SecondaryColour': '&H00FFFFFF', 'OutlineColour': '&HB2000000', 'BackColour': '&H00000000',
    }
    _ASS_LANDSCAPE_FONT_SIZE_ANCHORS = ((720.0, 48.0), (1080.0, 54.0), (1440.0, 68.0), (2160.0, 102.0))
    _ASS_PORTRAIT_FONT_SIZE_ANCHORS = ((720.0, 44.0), (1280.0, 54.0), (1920.0, 68.0), (2560.0, 76.0))
    _ASS_LANDSCAPE_MARGIN_V_ANCHORS = ((720.0, 56.0), (1080.0, 62.0), (1440.0, 82.0), (2160.0, 124.0))
    _ASS_PORTRAIT_MARGIN_V_ANCHORS = ((720.0, 120.0), (1280.0, 156.0), (1920.0, 220.0), (2560.0, 292.0))
    _ASS_LANDSCAPE_SIDE_MARGIN_RATIO = 0.025
    _ASS_LANDSCAPE_SIDE_MARGIN_MIN = 32.0
    _ASS_LANDSCAPE_SIDE_MARGIN_MAX = 80.0
    _ASS_PORTRAIT_SIDE_MARGIN_RATIO = 0.095
    _ASS_PORTRAIT_SIDE_MARGIN_MIN = 82.0
    _ASS_PORTRAIT_SIDE_MARGIN_MAX = 156.0
    _ASS_LANDSCAPE_LAYOUT_DENSITY = 0.93
    _ASS_LANDSCAPE_SINGLE_LINE_DENSITY = 1.04
    _ASS_LANDSCAPE_SINGLE_LINE_LIMIT_MIN = 28.0
    _ASS_LANDSCAPE_SINGLE_LINE_LIMIT_MAX = 38.0
    _ASS_PORTRAIT_LAYOUT_DENSITY = 0.92
    _ASS_SAFE_WIDTH_RATIO = 0.98
    _ASS_OVERRIDE_FONT_SIZE_RATIO_MIN = 0.60
    _ASS_SINGLE_LINE_FONT_SCALE_MIN = 0.60
    _ASS_OVERRIDE_FONT_SIZE_MIN = 32.0
    _ASS_HARD_WRAP_MIN_LINE_LENGTH = 8
    _ASS_PORTRAIT_RESCUE_LINE_LENGTH_MAX = 16.0
    _ASS_OUTLINE_RATIO = 0.075
    _ASS_OUTLINE_MIN = 2.2
    _ASS_OUTLINE_MAX = 5.5
    _ASS_SHADOW_RATIO = 0.025
    _ASS_SHADOW_MIN = 1.0
    _ASS_SHADOW_MAX = 2.2
    _ASS_OVERRIDE_OUTLINE_RATIO = 0.045
    _ASS_OVERRIDE_OUTLINE_MIN = 1.5
    _ASS_OVERRIDE_OUTLINE_MAX = 3.0
    _STREAMING_SRT_TEMPLATE_HEIGHTS = (720, 1080, 1440, 2160)
    _STREAMING_SRT_STYLE_TEMPLATES = {
        720: {'FontSize': 18.0, 'Outline': 0.4, 'Shadow': 0.6, 'MarginL': 42, 'MarginR': 42, 'MarginV': 16},
        1080: {'FontSize': 18.0, 'Outline': 0.4, 'Shadow': 0.6, 'MarginL': 42, 'MarginR': 42, 'MarginV': 16},
        1440: {'FontSize': 18.0, 'Outline': 0.4, 'Shadow': 0.6, 'MarginL': 42, 'MarginR': 42, 'MarginV': 16},
        2160: {'FontSize': 18.0, 'Outline': 0.4, 'Shadow': 0.6, 'MarginL': 42, 'MarginR': 42, 'MarginV': 16},
    }
    _STREAMING_SRT_PORTRAIT_FONT_SIZE_ANCHORS = ((1280.0, 12.5), (1920.0, 12.5), (2560.0, 13.5))
    _STREAMING_SRT_PORTRAIT_MARGIN_V_ANCHORS = ((1280.0, 18.0), (1920.0, 28.0), (2560.0, 40.0))
    _STREAMING_SRT_PORTRAIT_SIDE_MARGIN_RATIO = 0.08
    _STREAMING_SRT_LANDSCAPE_LAYOUT_DENSITY = 0.72
    _STREAMING_SRT_PORTRAIT_LAYOUT_DENSITY = 0.96
    _BUNDLED_FONT_EXTENSIONS = ('.otf', '.ttf', '.ttc', '.otc')

    @staticmethod
    def _short_error_text(error_output, limit=240):
        text = str(error_output or '').replace('\n', ' ').strip()
        return text[:limit] if text else ''

    @staticmethod
    def _summarize_cmd(cmd, limit=300):
        summary = ' '.join(str(x) for x in (cmd or []))
        return summary[:limit] if len(summary) > limit else summary

    @classmethod
    def _is_probe_dimension_error(cls, error_output):
        if not error_output: return False
        text = str(error_output).lower()
        return any(pattern in text for pattern in cls._HW_PROBE_DIMENSION_ERROR_PATTERNS)

    @classmethod
    def _should_keep_nvidia_preference_on_probe_failure(cls, nvenc_listed, nvidia_device_visible, detect_error):
        return bool(nvenc_listed and nvidia_device_visible and cls._is_probe_dimension_error(detect_error))

    @classmethod
    def _build_hw_probe_cmd(cls, ffmpeg_bin, encoder_name, probe_size=None):
        size = probe_size or cls._HW_PROBE_DEFAULT_SIZE
        color_src = f"color=c=black:s={size}:d={cls._HW_PROBE_DURATION}"
        encoder_name_lower = str(encoder_name or '').lower().strip()
        test_cmd = [ffmpeg_bin, '-hide_banner', '-loglevel', 'error']
        if encoder_name_lower == 'h264_vaapi':
            test_cmd.extend(['-vaapi_device', '/dev/dri/renderD128', '-f', 'lavfi', '-i', color_src, '-vf', 'format=nv12,hwupload', '-frames:v', '1', '-c:v', 'h264_vaapi', '-qp', '23'])
        elif encoder_name_lower == 'hevc_vaapi':
            test_cmd.extend(['-vaapi_device', '/dev/dri/renderD128', '-f', 'lavfi', '-i', color_src, '-vf', 'format=nv12,hwupload', '-frames:v', '1', '-c:v', 'hevc_vaapi', '-qp', '23', '-profile:v', 'main'])
        elif encoder_name_lower == 'h264_qsv':
            test_cmd.extend(['-f', 'lavfi', '-i', color_src, '-frames:v', '1', '-c:v', 'h264_qsv', '-global_quality', '23', '-look_ahead', '0', '-pix_fmt', 'nv12'])
        elif encoder_name_lower == 'hevc_qsv':
            test_cmd.extend(['-f', 'lavfi', '-i', color_src, '-frames:v', '1', '-c:v', 'hevc_qsv', '-global_quality', '23', '-look_ahead', '0', '-profile:v', 'main', '-pix_fmt', 'nv12'])
        elif encoder_name_lower == 'h264_amf':
            test_cmd.extend(['-f', 'lavfi', '-i', color_src, '-frames:v', '1', '-c:v', encoder_name, '-usage', 'transcoding', '-quality', 'balanced', '-rc', 'cqp', '-qp_i', '23', '-qp_p', '23', '-qp_b', '23'])
        elif encoder_name_lower == 'hevc_amf':
            test_cmd.extend(['-f', 'lavfi', '-i', color_src, '-frames:v', '1', '-c:v', encoder_name, '-usage', 'transcoding', '-quality', 'balanced', '-rc', 'qvbr', '-qvbr_quality_level', '24', '-profile:v', 'main'])
        elif encoder_name_lower == 'hevc_nvenc':
            test_cmd.extend(['-f', 'lavfi', '-i', color_src, '-frames:v', '1', '-c:v', encoder_name, '-preset', 'p4', '-rc:v', 'vbr', '-cq:v', '23', '-profile:v', 'main'])
        elif 'nvenc' in encoder_name_lower:
            test_cmd.extend(['-f', 'lavfi', '-i', color_src, '-frames:v', '1', '-c:v', encoder_name, '-preset', 'p4', '-rc:v', 'vbr', '-cq:v', '23'])
        else:
            test_cmd.extend(['-f', 'lavfi', '-i', color_src, '-frames:v', '1', '-c:v', encoder_name])
        test_cmd.extend(['-f', 'null', '-'])
        return test_cmd

    @classmethod
    def _probe_hw_encoder_availability(cls, ffmpeg_bin, encoder_name):
        attempts = [cls._HW_PROBE_DEFAULT_SIZE]
        last_meta = None
        last_error = ''
        for idx, probe_size in enumerate(attempts):
            probe_retry = idx > 0
            test_cmd = cls._build_hw_probe_cmd(ffmpeg_bin=ffmpeg_bin, encoder_name=encoder_name, probe_size=probe_size)
            test_result = subprocess.run(test_cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)
            err_msg = (test_result.stderr or test_result.stdout or '').strip()
            if not err_msg and test_result.returncode != 0: err_msg = '未知错误'
            last_error = err_msg
            last_meta = {'probe_size': probe_size, 'probe_retry': probe_retry, 'probe_returncode': test_result.returncode, 'probe_error_short': cls._short_error_text(err_msg), 'probe_cmd_summary': cls._summarize_cmd(test_cmd)}
            if test_result.returncode == 0: return True, '', last_meta
            if idx == 0 and cls._is_probe_dimension_error(err_msg): attempts.append(cls._HW_PROBE_RETRY_SIZE)
        if not last_meta:
            last_meta = {'probe_size': cls._HW_PROBE_DEFAULT_SIZE, 'probe_retry': False, 'probe_returncode': -1, 'probe_error_short': '未知错误', 'probe_cmd_summary': ''}
        return False, last_error or '未知错误', last_meta

    def _parse_custom_video_params(self, task_logger):
        if not _as_bool(self.config.get('VIDEO_CUSTOM_PARAMS_ENABLED', False)): return None
        custom_params = str(self.config.get('VIDEO_CUSTOM_PARAMS', '')).strip()
        if not custom_params: return None
        try: return shlex.split(custom_params) or None
        except ValueError as e:
            task_logger.warning(f"自定义视频参数解析失败，回退默认编码参数: {e}")
            return None

    @staticmethod
    def _coerce_int(value):
        try: return int(value) if value is not None and value != '' else None
        except (TypeError, ValueError): return None

    @classmethod
    def _select_audio_target_bitrate(cls, input_bit_rate):
        bit_rate = cls._coerce_int(input_bit_rate)
        if bit_rate is None or bit_rate <= 0: return '128k'
        if bit_rate >= 192000: return '192k'
        if bit_rate >= 160000: return '160k'
        if bit_rate >= 128000: return '128k'
        if bit_rate >= 96000: return '96k'
        return '64k'

    @classmethod
    def _build_audio_transcode_params(cls, audio_info):
        return build_audio_params(audio_info)

    @staticmethod
    def _estimate_embed_timeout(video_duration, cpu_codec=None):
        if video_duration:
            rate = 3 if video_duration < 1800 else 2
            estimated_time = video_duration * rate
        else: estimated_time = 3600
        if normalize_cpu_codec(cpu_codec) == 'x265':
            estimated_time *= EMBED_TIMEOUT_X265_FACTOR
            ceiling = EMBED_TIMEOUT_MAX_SECONDS_X265
        else: ceiling = EMBED_TIMEOUT_MAX_SECONDS
        return int(max(EMBED_TIMEOUT_MIN_SECONDS, min(estimated_time, ceiling)))

    @staticmethod
    def _build_embed_ffmpeg_cmd(ffmpeg_bin, input_video, vf_filter, vparams, aparams, output_video, color_params=None):
        return [ffmpeg_bin, '-y', '-i', input_video, '-vf', vf_filter, *vparams, *(color_params or []), *aparams, '-movflags', '+faststart', '-progress', 'pipe:1', output_video]

    @classmethod
    def _is_known_hw_encoder_error(cls, error_output):
        if not error_output: return False
        error_lower = error_output.lower()
        return any(err.lower() in error_lower for err in cls._KNOWN_HW_ENCODER_ERROR_PATTERNS)

    @classmethod
    def _is_hw_option_error(cls, error_output):
        if not error_output: return False
        error_lower = error_output.lower()
        return any(err.lower() in error_lower for err in cls._HW_OPTION_ERROR_PATTERNS)

    @staticmethod
    def _resolve_embed_retry_stages(actual_encoder, hw_quality_boost, hw_error_detected, hw_option_error=None, cpu_codec=None):
        encoder = str(actual_encoder or '').strip().lower()
        codec = normalize_cpu_codec(cpu_codec)
        if encoder not in ('nvidia', 'intel', 'amd'):
            if encoder == 'cpu' and codec == 'x265': return ['cpu_x264']
            return []
        stages = []
        if hw_quality_boost:
            if hw_option_error is None: worth_disabling_boost = not bool(hw_error_detected)
            else: worth_disabling_boost = bool(hw_option_error) or not bool(hw_error_detected)
            if worth_disabling_boost: stages.append('hw_no_boost')
        stages.append('cpu')
        if codec == 'x265': stages.append('cpu_x264')
        return stages

    @classmethod
    def _embed_stage_budget(cls, video_duration, cpu_codec, stage, first_stage_budget):
        if stage == 'cpu': codec = cpu_codec
        elif stage == 'cpu_x264': codec = 'x264'
        else: return max(300.0, float(first_stage_budget))
        return max(300.0, float(cls._estimate_embed_timeout(video_duration, codec)))

    @staticmethod
    def _drop_same_encoder_stage_after_timeout(retry_stages):
        try: return [str(stage) for stage in (retry_stages or []) if str(stage) != 'hw_no_boost']
        except Exception: return []

    @staticmethod
    def _describe_hw_failure(actual_encoder, *, timed_out=False, hw_option_error=False, hw_error_detected=False, boost_enabled=True, returncode=None):
        if timed_out: return 'timeout'
        if hw_option_error: return 'option_error' if boost_enabled else 'option_error_no_boost'
        if hw_error_detected: return 'device_error'
        return 'unknown'

    @staticmethod
    def _finalize_embedded_video_output(temp_output_path, final_output_path):
        try: os.replace(temp_output_path, final_output_path)
        except OSError:
            shutil.copy2(temp_output_path, final_output_path)
            try: os.remove(temp_output_path)
            except Exception: pass

    def _convert_vtt_to_srt(self, vtt_path, task_logger):
        try:
            base_path, _ = os.path.splitext(vtt_path)
            srt_path = f"{base_path}.srt"
            with open(vtt_path, 'r', encoding='utf-8') as vtt_file: vtt_content = vtt_file.read()
            srt_content = _convert_vtt_text_to_srt_text(vtt_content)
            if not srt_content: return None
            with open(srt_path, 'w', encoding='utf-8') as srt_file: srt_file.write(srt_content)
            return srt_path
        except Exception: return None

    @staticmethod
    def _clamp(value, minimum, maximum): return max(minimum, min(maximum, value))

    @staticmethod
    def _interpolate_anchor_value(position, anchors):
        normalized_anchors = []
        for anchor_position, anchor_value in anchors or ():
            try: normalized_anchors.append((float(anchor_position), float(anchor_value)))
            except Exception: continue
        if not normalized_anchors: return 0.0
        normalized_anchors.sort(key=lambda item: item[0])
        if position <= normalized_anchors[0][0]: return normalized_anchors[0][1]
        for idx in range(1, len(normalized_anchors)):
            left_position, left_value = normalized_anchors[idx - 1]
            right_position, right_value = normalized_anchors[idx]
            if position <= right_position:
                if right_position <= left_position: return right_value
                ratio = (position - left_position) / (right_position - left_position)
                return left_value + (right_value - left_value) * ratio
        return normalized_anchors[-1][1]

    @classmethod
    def _resolve_ass_dimensions(cls, video_width, video_height):
        try: width = int(video_width)
        except Exception: width = 0
        try: height = int(video_height)
        except Exception: height = 0
        if width <= 0: width = cls._ASS_PLAY_RES_X
        if height <= 0: height = cls._ASS_PLAY_RES_Y
        return width, height

    @staticmethod
    def _format_ass_number(value):
        try: value_f = float(value)
        except Exception: return str(value)
        if value_f.is_integer(): return str(int(value_f))
        return f"{value_f:.2f}".rstrip('0').rstrip('.')

    @staticmethod
    def _seconds_to_ass_timestamp(seconds):
        try: total_cs = max(0, int(round(float(seconds) * 100)))
        except Exception: total_cs = 0
        hours = total_cs // 360000
        total_cs %= 360000
        minutes = total_cs // 6000
        total_cs %= 6000
        secs = total_cs // 100
        centis = total_cs % 100
        return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"

    @staticmethod
    def _escape_ass_text_line(text): return str(text or '').replace('\\', r'\\').replace('{', r'\{').replace('}', r'\}')

    @staticmethod
    def _escape_ass_text(text):
        normalized = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
        return r'\N'.join(TaskProcessor._escape_ass_text_line(line) for line in normalized.split('\n'))

    @classmethod
    def _compose_ass_dialogue_text(cls, lines, override_font_size=None):
        escaped_lines = [cls._escape_ass_text_line(line) for line in (lines or []) if str(line or '').strip()]
        if not escaped_lines: return ''
        payload = r'\N'.join(escaped_lines)
        if override_font_size is None: return payload
        try: override_font_size = int(round(float(override_font_size)))
        except Exception: override_font_size = 0
        if override_font_size <= 0: return payload
        return f"{{\\fs{override_font_size}}}{payload}"

    @classmethod
    def _build_streaming_ass_style(cls, video_width, video_height, style_overrides=None):
        width, height = cls._resolve_ass_dimensions(video_width, video_height)
        style = dict(cls._ASS_STYLE_BASE)
        style.update({'PlayResX': width, 'PlayResY': height})
        is_portrait = height > width
        if is_portrait:
            font_size = cls._clamp(cls._interpolate_anchor_value(height, cls._ASS_PORTRAIT_FONT_SIZE_ANCHORS), 58.0, 80.0)
            margin_v = cls._clamp(cls._interpolate_anchor_value(height, cls._ASS_PORTRAIT_MARGIN_V_ANCHORS), 150.0, 320.0)
            side_margin = cls._clamp(width * cls._ASS_PORTRAIT_SIDE_MARGIN_RATIO, cls._ASS_PORTRAIT_SIDE_MARGIN_MIN, cls._ASS_PORTRAIT_SIDE_MARGIN_MAX)
        else:
            font_size = cls._clamp(cls._interpolate_anchor_value(height, cls._ASS_LANDSCAPE_FONT_SIZE_ANCHORS), 46.0, 132.0)
            margin_v = cls._clamp(cls._interpolate_anchor_value(height, cls._ASS_LANDSCAPE_MARGIN_V_ANCHORS), 46.0, 156.0)
            side_margin = cls._clamp(width * cls._ASS_LANDSCAPE_SIDE_MARGIN_RATIO, cls._ASS_LANDSCAPE_SIDE_MARGIN_MIN, cls._ASS_LANDSCAPE_SIDE_MARGIN_MAX)
        style.update({'FontSize': font_size, 'Outline': cls._clamp(font_size * cls._ASS_OUTLINE_RATIO, cls._ASS_OUTLINE_MIN, cls._ASS_OUTLINE_MAX), 'Shadow': cls._clamp(font_size * cls._ASS_SHADOW_RATIO, cls._ASS_SHADOW_MIN, cls._ASS_SHADOW_MAX), 'MarginV': margin_v, 'MarginL': side_margin, 'MarginR': side_margin})
        return style if not style_overrides else apply_style_overrides(style, style_overrides)

    @staticmethod
    def _sanitize_ass_font_name(font_family):
        return str(font_family or 'Arial').replace('\r', ' ').replace('\n', ' ').strip() or 'Arial'

    @classmethod
    def _resolve_streaming_srt_template_height(cls, video_width, video_height):
        _, height = cls._resolve_ass_dimensions(video_width, video_height)
        for template_height in cls._STREAMING_SRT_TEMPLATE_HEIGHTS:
            if height <= template_height: return template_height
        return cls._STREAMING_SRT_TEMPLATE_HEIGHTS[-1]

    @classmethod
    def _build_streaming_srt_style_description(cls, font_family, video_width, video_height):
        width, height = cls._resolve_ass_dimensions(video_width, video_height)
        template_height = cls._resolve_streaming_srt_template_height(width, height)
        template = dict(cls._STREAMING_SRT_STYLE_TEMPLATES[template_height])
        is_portrait = height > width
        if is_portrait:
            template.update({'FontSize': cls._clamp(cls._interpolate_anchor_value(height, cls._STREAMING_SRT_PORTRAIT_FONT_SIZE_ANCHORS), 12.5, 13.5), 'MarginL': int(round(cls._clamp(width * cls._STREAMING_SRT_PORTRAIT_SIDE_MARGIN_RATIO, 40.0, 88.0))), 'MarginR': int(round(cls._clamp(width * cls._STREAMING_SRT_PORTRAIT_SIDE_MARGIN_RATIO, 40.0, 88.0))), 'MarginV': int(round(cls._clamp(cls._interpolate_anchor_value(height, cls._STREAMING_SRT_PORTRAIT_MARGIN_V_ANCHORS), 16.0, 44.0)))})
        template.update({'FontName': cls._sanitize_ass_font_name(font_family), 'Alignment': 2, 'BorderStyle': 1, 'OriginalSize': f"{width}x{height}", 'TemplateHeight': template_height})
        return template

    @classmethod
    def _build_streaming_srt_force_style(cls, font_family, video_width, video_height):
        style = cls._build_streaming_srt_style_description(font_family, video_width, video_height)
        entries = [f"FontName={style['FontName']}", f"FontSize={cls._format_ass_number(style['FontSize'])}", f"Outline={cls._format_ass_number(style['Outline'])}", f"Shadow={cls._format_ass_number(style['Shadow'])}", f"MarginL={int(style['MarginL'])}", f"MarginR={int(style['MarginR'])}", f"MarginV={int(style['MarginV'])}", f"Alignment={style['Alignment']}", f"BorderStyle={style['BorderStyle']}"]
        payload = ','.join(entries).replace("'", r"\'")
        return f"force_style='{payload}'"

    @classmethod
    def _build_streaming_srt_filter(cls, render_subtitle_name, font_family, video_width, video_height):
        style = cls._build_streaming_srt_style_description(font_family, video_width, video_height)
        filter_segments = [f"subtitles={render_subtitle_name}", f"original_size={style['OriginalSize']}", "wrap_unicode=1", "fontsdir=fonts", "charenc=UTF-8", cls._build_streaming_srt_force_style(font_family, video_width, video_height)]
        return ':'.join(filter_segments)

    @classmethod
    def _estimate_streaming_srt_layout_limits(cls, video_width, video_height):
        style = cls._build_streaming_srt_style_description('Arial', video_width, video_height)
        width, height = cls._resolve_ass_dimensions(video_width, video_height)
        is_portrait = height > width
        usable_width = max(120.0, float(width) - float(style['MarginL']) - float(style['MarginR']))
        font_size = max(1.0, float(style['FontSize']))
        density = cls._STREAMING_SRT_PORTRAIT_LAYOUT_DENSITY if is_portrait else cls._STREAMING_SRT_LANDSCAPE_LAYOUT_DENSITY
        max_line_length = int(round(usable_width / font_size * density))
        if is_portrait:
            max_line_length = int(cls._clamp(max_line_length, 12.0, 18.0))
            max_lines = 3
        else:
            max_line_length = int(cls._clamp(max_line_length, 20.0, 26.0))
            max_lines = 1
        return max_line_length, max_lines

    @classmethod
    def _create_streaming_srt_engine(cls, video_width=None, video_height=None):
        from .srt_transform_engine import SrtTransformConfig, SrtTransformEngine
        max_line_length, max_lines = cls._estimate_streaming_srt_layout_limits(video_width, video_height)
        return SrtTransformEngine(SrtTransformConfig(max_line_length=max_line_length, max_lines=max_lines, split_long_cues=False, preserve_line_breaks=False, normalize_punctuation=False, filter_filler_words=False), logger=logger)

    @classmethod
    def _wrap_streaming_srt_text(cls, text, video_width, video_height):
        normalized = cls._merge_subtitle_text_parts(str(text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n'))
        if not normalized: return ''
        width, height = cls._resolve_ass_dimensions(video_width, video_height)
        is_portrait = height > width
        style = cls._build_streaming_srt_style_description('Arial', width, height)
        max_line_length, max_lines = cls._estimate_streaming_srt_layout_limits(width, height)
        usable_width = max(120.0, float(width) - float(style['MarginL']) - float(style['MarginR']))
        font_size = max(1.0, float(style['FontSize']))
        outline = float(style['Outline'])
        shadow = float(style['Shadow'])
        single_line_limit = int(cls._clamp(round(usable_width / font_size * cls._ASS_LANDSCAPE_SINGLE_LINE_DENSITY), 18.0, 28.0))
        wrapped_lines = cls._build_wrapped_lines_for_ass(normalized, is_portrait=is_portrait, max_line_length=max_line_length, max_lines=max_lines, single_line_limit=single_line_limit, aggressive=False)
        fits, _, _, _ = cls._check_ass_lines_width_safety(wrapped_lines, usable_width, font_size, outline, shadow)
        if not fits:
            hard_wrap_lines, _ = cls._find_safe_hard_wrap_lines(normalized, max_line_length=max_line_length, max_lines=max_lines, usable_width=usable_width, font_size=font_size, outline=outline, shadow=shadow)
            if hard_wrap_lines: wrapped_lines = hard_wrap_lines
        return '\n'.join(line for line in wrapped_lines if line).strip() or normalized

    @classmethod
    def _prepare_streaming_srt_cues(cls, subtitle_text, video_width=None, video_height=None):
        engine = cls._create_streaming_srt_engine(video_width, video_height)
        cues = engine.parse_srt(subtitle_text or '')
        if not cues: return []
        total_duration = max(float(cue.get('end', 0.0) or 0.0) for cue in cues)
        cues = engine.resolve_overlaps(cues, total_duration)
        cues = engine.apply_text_processing(cues)
        cues = engine.finalize_cues(cues, total_duration)
        for cue in cues: cue['text'] = cls._wrap_streaming_srt_text(cue.get('text', ''), video_width, video_height)
        return cues

    def _build_streaming_srt_file(self, subtitle_path, srt_output_path, task_logger, *, video_width=None, video_height=None):
        try:
            source_path = subtitle_path
            subtitle_ext = os.path.splitext(subtitle_path)[1].lower()
            if subtitle_ext == '.vtt':
                converted_srt = self._convert_vtt_to_srt(subtitle_path, task_logger)
                if not converted_srt or not os.path.exists(converted_srt):
                    task_logger.error("VTT转SRT失败，无法生成流媒体SRT字幕")
                    return False
                source_path = converted_srt
            with open(source_path, 'r', encoding='utf-8-sig', errors='replace') as subtitle_file: subtitle_content = subtitle_file.read()
            cues = self._prepare_streaming_srt_cues(subtitle_content, video_width=video_width, video_height=video_height)
            if not cues: return False
            srt_text = self._create_streaming_srt_engine(video_width, video_height).render_srt(cues)
            if not srt_text: return False
            with open(srt_output_path, 'w', encoding='utf-8') as srt_file: srt_file.write(srt_text)
            return True
        except Exception as e:
            task_logger.error(f"生成流媒体SRT失败: {str(e)}")
            return False

    @classmethod
    def _build_subtitle_style_description(cls, font_family, video_width, video_height, style_overrides=None):
        style = cls._build_streaming_ass_style(video_width, video_height, style_overrides)
        font_name = cls._sanitize_ass_font_name(font_family)
        force_style = {'FontName': font_name, 'FontSize': cls._format_ass_number(style['FontSize']), 'Outline': cls._format_ass_number(style['Outline']), 'Shadow': cls._format_ass_number(style['Shadow']), 'MarginL': str(int(round(style['MarginL']))), 'MarginR': str(int(round(style['MarginR']))), 'MarginV': str(int(round(style['MarginV']))), 'Alignment': str(style['Alignment'])}
        for key in cls._FORCE_STYLE_APPEARANCE_KEYS:
            if key in style: force_style[key] = cls._format_ass_number(style[key])
        return style, force_style

    @classmethod
    def _build_subtitle_force_style(cls, font_family, video_width, video_height, style_overrides=None):
        _, force_style = cls._build_subtitle_style_description(font_family, video_width, video_height, style_overrides)
        entries = [f"{key}={value}" for key, value in force_style.items()]
        payload = ','.join(entries).replace("'", r"\'")
        return f"force_style='{payload}'"

    @classmethod
    def _estimate_subtitle_layout_limits(cls, video_width, video_height, style_overrides=None):
        style = cls._build_streaming_ass_style(video_width, video_height, style_overrides)
        is_portrait = float(style['PlayResY']) > float(style['PlayResX'])
        usable_width = max(120.0, float(style['PlayResX']) - float(style['MarginL']) - float(style['MarginR']))
        font_size = max(1.0, float(style['FontSize']))
        density = cls._ASS_PORTRAIT_LAYOUT_DENSITY if is_portrait else cls._ASS_LANDSCAPE_LAYOUT_DENSITY
        max_line_length = int(round(usable_width / font_size * density))
        if is_portrait:
            max_line_length = int(cls._clamp(max_line_length, 7.0, 14.0))
            max_lines = 5
        else:
            max_line_length = int(cls._clamp(max_line_length, 18.0, 22.0))
            max_lines = 1
        return max_line_length, max_lines

    @staticmethod
    def _is_cjk_like_char(char):
        if not char: return False
        return unicodedata.east_asian_width(char) in {'W', 'F'}

    @classmethod
    def _merge_subtitle_text_parts(cls, parts):
        merged = ''
        trailing_no_space = '([{\u3008\u300a\u300c\u300e\u3010'
        leading_no_space = '.,!?;:)]}，。！？；：、…】）》」』'
        for part in parts or []:
            piece = str(part or '').strip()
            if not piece: continue
            if not merged:
                merged = piece
                continue
            prev_char = merged[-1]
            curr_char = piece[0]
            if (prev_char.isspace() or curr_char.isspace() or prev_char in trailing_no_space or curr_char in leading_no_space or (cls._is_cjk_like_char(prev_char) and cls._is_cjk_like_char(curr_char))): merged += piece
            else: merged += f" {piece}"
        return merged.strip()

    @classmethod
    def _limit_wrapped_lines(cls, lines, max_lines):
        filtered_lines = [str(line or '').strip() for line in (lines or []) if str(line or '').strip()]
        if len(filtered_lines) <= max_lines: return filtered_lines
        if max_lines >= 4:
            visible_lines = filtered_lines[:max_lines - 1]
            remainder = cls._merge_subtitle_text_parts(filtered_lines[max_lines - 1:])
            if remainder: visible_lines.append(remainder)
            return [line for line in visible_lines if line]
        merged_text = cls._merge_subtitle_text_parts(filtered_lines)
        if not merged_text or max_lines <= 1: return filtered_lines[:max_lines]
        rebalanced_lines = []
        remaining_text = merged_text
        remaining_slots = int(max_lines)
        while remaining_slots > 1 and remaining_text:
            remaining_units = cls._estimate_subtitle_text_units(remaining_text)
            target_line_length = max(6.0, remaining_units / remaining_slots)
            split_index = cls._find_balanced_wrap_index(remaining_text, target_line_length)
            if split_index <= 0:
                fallback_lines = cls._wrap_subtitle_segment_greedily(remaining_text, target_line_length)
                if len(fallback_lines) <= 1: break
                current_line = str(fallback_lines[0] or '').strip()
                next_text = cls._merge_subtitle_text_parts(fallback_lines[1:])
            else:
                current_line = remaining_text[:split_index].strip()
                next_text = remaining_text[split_index:].strip()
            if not current_line or not next_text: break
            rebalanced_lines.append(current_line)
            remaining_text = next_text
            remaining_slots -= 1
        if remaining_text: rebalanced_lines.append(remaining_text.strip())
        return [line for line in rebalanced_lines[:max_lines] if line]

    @classmethod
    def _build_wrapped_lines_for_ass(cls, normalized, *, is_portrait, max_line_length, max_lines, single_line_limit, aggressive=False):
        raw_segments = [segment.strip() for segment in str(normalized or '').split('\n') if segment.strip()]
        wrapped_lines = []
        for segment in raw_segments:
            if is_portrait or aggressive:
                max_lines = max(1, int(max_lines))
                candidate_lines = cls._build_optimal_multiline_partition(segment, max_line_length=max_line_length, min_lines=1, max_lines=max_lines)
                if candidate_lines: wrapped_lines.extend(candidate_lines)
                else: wrapped_lines.extend(cls._wrap_subtitle_segment_greedily(segment, max_line_length))
            elif int(max_lines) <= 1: wrapped_lines.append(segment)
            else: wrapped_lines.extend(cls._wrap_landscape_segment_for_ass(segment, single_line_limit=single_line_limit, max_line_length=max_line_length))
        return cls._limit_wrapped_lines(wrapped_lines, max_lines)

    @classmethod
    def _estimate_ass_line_render_width(cls, line, font_size, outline, shadow):
        text_units = cls._estimate_subtitle_text_units(str(line or ''))
        if text_units <= 0: return 0.0
        padding = max(8.0, float(outline) * 2.8 + float(shadow) * 1.8 + float(font_size) * 0.14)
        return text_units * float(font_size) + padding

    @classmethod
    def _check_ass_lines_width_safety(cls, lines, usable_width, font_size, outline, shadow):
        safe_width = max(1.0, float(usable_width) * cls._ASS_SAFE_WIDTH_RATIO)
        line_widths = [cls._estimate_ass_line_render_width(line, font_size, outline, shadow) for line in (lines or []) if str(line or '').strip()]
        if not line_widths: return True, 0.0, safe_width, []
        max_width = max(line_widths)
        return max_width <= safe_width, max_width, safe_width, line_widths

    @classmethod
    def _estimate_safe_line_units(cls, usable_width, font_size, outline, shadow):
        safe_width = max(1.0, float(usable_width) * cls._ASS_SAFE_WIDTH_RATIO)
        padding = max(6.0, float(outline) * 4.0 + float(shadow) * 2.0 + float(font_size) * 0.08)
        return max(float(cls._ASS_HARD_WRAP_MIN_LINE_LENGTH), (safe_width - padding) / max(1.0, float(font_size)))

    @classmethod
    def _can_lines_fit_with_font_override(cls, lines, usable_width, font_size, outline, shadow):
        fits, _, _, _ = cls._check_ass_lines_width_safety(lines, usable_width, font_size, outline, shadow)
        if fits: return True
        _, override_fits = cls._resolve_safe_override_font_size(lines, usable_width, font_size, outline, shadow)
        return override_fits

    @classmethod
    def _score_partition_line(cls, line, target_units, max_line_length, *, is_last):
        stripped = str(line or '').strip()
        if not stripped: return float('inf')
        units = cls._estimate_subtitle_text_units(stripped)
        hard_limit = max(float(max_line_length) * 1.5, float(max_line_length) + 8.0)
        if units > hard_limit: return float('inf')
        score = (abs(units - float(target_units)) ** 2) * 1.3
        if units > float(max_line_length): score += ((units - float(max_line_length)) ** 2) * 36.0
        minimum_units = max(4.5, float(target_units) * (0.60 if is_last else 0.72))
        if units < minimum_units: score += (minimum_units - units) ** 2 * (8.0 if is_last else 16.0)
        if stripped[0] in '.,!?;:，。！？；：、)]}】）》」』': score += 25.0
        if stripped[-1] in '([{【（《“‘': score += 25.0
        if not is_last and cls._is_short_orphan_tail(stripped): score += 10.0
        return score

    @classmethod
    def _build_optimal_multiline_partition(cls, normalized, *, max_line_length, min_lines, max_lines):
        from functools import lru_cache
        raw_segments = [segment.strip() for segment in str(normalized or '').split('\n') if segment.strip()]
        merged_text = cls._merge_subtitle_text_parts(raw_segments)
        if not merged_text: return []
        minimum_lines = max(1, int(min_lines))
        maximum_lines = max(minimum_lines, int(max_lines))
        preferred_points = cls._collect_candidate_wrap_indices(merged_text, include_fallback=False)
        all_points = cls._collect_candidate_wrap_indices(merged_text, include_fallback=True)
        total_units = cls._estimate_subtitle_text_units(merged_text)
        best_score = None
        best_lines = []
        for point_source in (preferred_points, all_points):
            candidate_points = point_source
            if not candidate_points: continue
            points = [0] + sorted(set(idx for idx in candidate_points if 0 < idx < len(merged_text))) + [len(merged_text)]
            if len(points) < minimum_lines + 1: continue
            if len(points) < 2: return [merged_text]
            for line_count in range(minimum_lines, maximum_lines + 1):
                target_units = max(6.0, total_units / max(1, line_count))
                @lru_cache(maxsize=None)
                def solve(start_idx, lines_left):
                    remaining_text = merged_text[points[start_idx]:].strip()
                    if not remaining_text: return float('inf'), tuple()
                    if lines_left == 1:
                        line_score = cls._score_partition_line(remaining_text, target_units, max_line_length, is_last=True)
                        if line_score == float('inf'): return float('inf'), tuple()
                        return line_score, (remaining_text,)
                    best_local = float('inf'), tuple()
                    max_next_index = len(points) - lines_left
                    for next_idx in range(start_idx + 1, max_next_index + 1):
                        line = merged_text[points[start_idx]:points[next_idx]].strip()
                        if not line: continue
                        current_score = cls._score_partition_line(line, target_units, max_line_length, is_last=False)
                        if current_score == float('inf'): continue
                        tail_score, tail_lines = solve(next_idx, lines_left - 1)
                        total_score = current_score + tail_score
                        if total_score < best_local[0]: best_local = total_score, (line,) + tail_lines
                    return best_local
                score, lines = solve(0, line_count)
                if not lines: continue
                score += max(0, line_count - minimum_lines) * 3.0
                if best_score is None or score < best_score:
                    best_score = score
                    best_lines = list(lines)
            if best_lines: break
        return best_lines

    @classmethod
    def _find_portrait_rescue_lines(cls, normalized, *, max_line_length, usable_width, font_size, outline, shadow):
        rescue_font_size = max(float(cls._ASS_OVERRIDE_FONT_SIZE_MIN), float(font_size) * float(cls._ASS_OVERRIDE_FONT_SIZE_RATIO_MIN))
        rescue_outline = cls._clamp(rescue_font_size * cls._ASS_OVERRIDE_OUTLINE_RATIO, cls._ASS_OVERRIDE_OUTLINE_MIN, cls._ASS_OVERRIDE_OUTLINE_MAX)
        rescue_shadow = cls._clamp(rescue_font_size * 0.016, 0.7, 1.35)
        rescue_line_length = int(round(cls._estimate_safe_line_units(usable_width, rescue_font_size, rescue_outline, rescue_shadow)))
        rescue_line_length = int(cls._clamp(rescue_line_length, max_line_length + 1, cls._ASS_PORTRAIT_RESCUE_LINE_LENGTH_MAX))
        best_lines = []
        for line_count in (4, 5):
            candidate_lines = cls._build_optimal_multiline_partition(normalized, max_line_length=rescue_line_length, min_lines=line_count, max_lines=line_count)
            if not candidate_lines: continue
            if cls._can_lines_fit_with_font_override(candidate_lines, usable_width, font_size, outline, shadow): return candidate_lines, True
            if not best_lines: best_lines = candidate_lines
        return best_lines, False

    @classmethod
    def _find_landscape_rescue_lines(cls, normalized, *, max_line_length, usable_width, font_size, outline, shadow):
        rescue_line_length = int(round(cls._estimate_safe_line_units(usable_width, font_size, outline, shadow)))
        rescue_line_length = int(cls._clamp(rescue_line_length, max_line_length, cls._ASS_LANDSCAPE_SINGLE_LINE_LIMIT_MAX))
        best_lines = []
        for line_count in (3, 4):
            candidate_lines = cls._build_optimal_multiline_partition(normalized, max_line_length=rescue_line_length, min_lines=line_count, max_lines=line_count)
            if not candidate_lines: continue
            if cls._can_lines_fit_with_font_override(candidate_lines, usable_width, font_size, outline, shadow): return candidate_lines, True
            if not best_lines: best_lines = candidate_lines
        return best_lines, False

    @classmethod
    def _find_safe_hard_wrap_lines(cls, normalized, *, max_line_length, max_lines, usable_width, font_size, outline, shadow):
        best_lines = []
        best_width = None
        for line_limit in range(int(max_line_length), int(cls._ASS_HARD_WRAP_MIN_LINE_LENGTH) - 1, -1):
            candidate_lines = cls._build_aggressive_two_line_candidate(normalized, max_line_length=line_limit, max_lines=max_lines)
            fits, max_width, _, _ = cls._check_ass_lines_width_safety(candidate_lines, usable_width, font_size, outline, shadow)
            if best_width is None or max_width < best_width:
                best_lines = candidate_lines
                best_width = max_width
            if fits: return candidate_lines, True
        return best_lines, False

    @classmethod
    def _build_aggressive_two_line_candidate(cls, normalized, *, max_line_length, max_lines):
        raw_segments = [segment.strip() for segment in str(normalized or '').split('\n') if segment.strip()]
        merged_text = cls._merge_subtitle_text_parts(raw_segments)
        if not merged_text: return []
        if max_lines <= 1 or cls._estimate_subtitle_text_units(merged_text) <= max_line_length: return [merged_text]
        if max_lines > 2: return cls._limit_wrapped_lines(cls._wrap_subtitle_segment_greedily(merged_text, max_line_length), max_lines)
        split_index = cls._find_balanced_wrap_index(merged_text, max_line_length)
        if split_index > 0: return cls._limit_wrapped_lines([merged_text[:split_index].strip(), merged_text[split_index:].strip()], max_lines)
        return cls._limit_wrapped_lines(cls._wrap_subtitle_segment_greedily(merged_text, max_line_length), max_lines)

    @classmethod
    def _resolve_safe_override_font_size(cls, lines, usable_width, font_size, outline, shadow):
        fits, max_width, safe_width, _ = cls._check_ass_lines_width_safety(lines, usable_width, font_size, outline, shadow)
        if fits or max_width <= 0: return None, True
        min_font_size = max(float(cls._ASS_OVERRIDE_FONT_SIZE_MIN), float(font_size) * float(cls._ASS_OVERRIDE_FONT_SIZE_RATIO_MIN))
        target_font_size = max(min_font_size, float(font_size) * (safe_width / max_width))
        target_font_size = min(float(font_size), target_font_size)
        target_font_size = float(int(max(1, round(target_font_size))))
        if target_font_size >= float(font_size): return None, False
        adjusted_outline = cls._clamp(target_font_size * cls._ASS_OVERRIDE_OUTLINE_RATIO, cls._ASS_OVERRIDE_OUTLINE_MIN, cls._ASS_OVERRIDE_OUTLINE_MAX)
        adjusted_shadow = cls._clamp(target_font_size * 0.016, 0.7, 1.35)
        adjusted_fits, _, _, _ = cls._check_ass_lines_width_safety(lines, usable_width, target_font_size, adjusted_outline, adjusted_shadow)
        return target_font_size, adjusted_fits

    @classmethod
    def _resolve_single_line_scaled_font(cls, text, usable_width, font_size, outline, shadow, *, min_scale):
        single_line = [str(text or '').strip()]
        if not single_line[0]: return None, None, None
        min_allowed_font = max(float(cls._ASS_OVERRIDE_FONT_SIZE_MIN), float(font_size) * float(cls._ASS_OVERRIDE_FONT_SIZE_RATIO_MIN), float(font_size) * float(min_scale))
        if min_allowed_font >= float(font_size): return None, None, None
        def _fits_at_size(size):
            test_outline = cls._clamp(size * cls._ASS_OUTLINE_RATIO, cls._ASS_OUTLINE_MIN, cls._ASS_OUTLINE_MAX)
            test_shadow = cls._clamp(size * cls._ASS_SHADOW_RATIO, cls._ASS_SHADOW_MIN, cls._ASS_SHADOW_MAX)
            fits, _, _, _ = cls._check_ass_lines_width_safety(single_line, usable_width, size, test_outline, test_shadow)
            return fits
        lo = min_allowed_font
        hi = float(font_size)
        if _fits_at_size(hi): return None, None, None
        if not _fits_at_size(lo): return None, None, None
        best_size = lo
        for _ in range(12):
            mid = (lo + hi) / 2.0
            if _fits_at_size(mid):
                best_size = mid
                lo = mid
            else: hi = mid
        best_size = float(int(round(best_size)))
        best_size = min(best_size, font_size - 1.0)
        if best_size < min_allowed_font: return None, None, None
        best_outline = cls._clamp(best_size * cls._ASS_OUTLINE_RATIO, cls._ASS_OUTLINE_MIN, cls._ASS_OUTLINE_MAX)
        best_shadow = cls._clamp(best_size * cls._ASS_SHADOW_RATIO, cls._ASS_SHADOW_MIN, cls._ASS_SHADOW_MAX)
        return best_size, best_outline, best_shadow

    @staticmethod
    def _is_preferred_wrap_boundary(char):
        if not char: return False
        return char.isspace() or char in '.,!?;:，。！？；：、)]}】）》」』'

    @staticmethod
    def _is_latin_word_char(char):
        if not char: return False
        return char.isascii() and (char.isalnum() or char in "'#&+_./-")

    @classmethod
    def _is_disallowed_wrap_pair(cls, left_char, right_char):
        if not left_char or not right_char: return False
        if cls._is_latin_word_char(left_char) and cls._is_latin_word_char(right_char): return True
        if left_char in '([{【（《“‘' or right_char in ')]}】）》」』”’': return True
        if left_char.isdigit() and right_char.isascii() and right_char.isalpha(): return True
        if cls._is_latin_word_char(left_char) and right_char == '%': return True
        return False

    @classmethod
    def _is_cjk_cjk_split(cls, text, split_index):
        segment = str(text or '')
        if split_index <= 0 or split_index >= len(segment): return False
        return cls._is_cjk_like_char(segment[split_index - 1]) and cls._is_cjk_like_char(segment[split_index])

    @classmethod
    def _should_keep_ascii_phrase_together(cls, text, split_index):
        segment = str(text or '')
        if split_index <= 0 or split_index >= len(segment): return False
        if not segment[split_index - 1].isspace(): return False
        left_end = split_index - 1
        left_start = left_end - 1
        while left_start >= 0 and cls._is_latin_word_char(segment[left_start]): left_start -= 1
        left_token = segment[left_start + 1:left_end].strip()
        right_end = split_index
        while right_end < len(segment) and cls._is_latin_word_char(segment[right_end]): right_end += 1
        right_token = segment[split_index:right_end].strip()
        if not left_token or not right_token: return False
        combined_length = len(left_token) + len(right_token) + 1
        if combined_length <= 15: return True
        if left_token.isupper() and len(left_token) <= 4: return True
        return False

    @classmethod
    def _collect_candidate_wrap_indices(cls, segment, include_fallback=True):
        preferred = []
        fallback = []
        for idx in range(1, len(segment)):
            left_char = segment[idx - 1]
            right_char = segment[idx]
            if cls._is_disallowed_wrap_pair(left_char, right_char): continue
            if left_char.isspace() and cls._should_keep_ascii_phrase_together(segment, idx): continue
            right_text = segment[idx:].strip()
            if cls._is_preferred_wrap_boundary(left_char) or cls._semantic_wrap_bonus(right_text) > 0.0: preferred.append(idx)
            else: fallback.append(idx)
        return preferred if not include_fallback else preferred + fallback

    @classmethod
    def _find_wrap_boundary(cls, chars):
        joined_chars = ''.join(chars)
        for idx in range(len(chars) - 1, -1, -1):
            right_char = chars[idx + 1] if idx + 1 < len(chars) else ''
            if chars[idx].isspace() and cls._should_keep_ascii_phrase_together(joined_chars, idx + 1): continue
            if cls._is_preferred_wrap_boundary(chars[idx]) and not cls._is_disallowed_wrap_pair(chars[idx], right_char): return idx
        return -1

    @staticmethod
    def _estimate_subtitle_char_units(char):
        if not char: return 0.0
        if char.isspace(): return 0.35
        if unicodedata.east_asian_width(char) in {'W', 'F'}: return 0.7 if unicodedata.category(char).startswith('P') else 1.0
        if char.isascii(): return 0.6 if char.isalnum() else 0.45
        if unicodedata.category(char).startswith('P'): return 0.6
        return 0.8

    @classmethod
    def _estimate_subtitle_text_units(cls, text):
        return sum(cls._estimate_subtitle_char_units(char) for char in str(text or ''))

    @staticmethod
    def _is_punctuation_only_text(text):
        stripped = str(text or '').strip()
        if not stripped: return False
        return all(char.isspace() or unicodedata.category(char).startswith('P') for char in stripped)

    @classmethod
    def _is_short_orphan_tail(cls, text):
        stripped = str(text or '').strip()
        if not stripped: return False
        if cls._is_punctuation_only_text(stripped): return True
        tail_core = stripped.rstrip('.,!?;:，。！？；：、… ')
        if not tail_core: return True
        tail_units = cls._estimate_subtitle_text_units(tail_core)
        if tail_units <= 3.0: return True
        return tail_core in {'吗', '呢', '啊', '吧', '呀', '了', '嘛', '么', '呗', '哇', '哦', '喔'}

    @classmethod
    def _semantic_wrap_bonus(cls, text):
        stripped = str(text or '').strip()
        if not stripped: return 0.0
        strong_prefixes = ('而不是', '而非', '并不是', '不是', '但是', '不过', '然而', '因此', '所以', '因为', '如果', '虽然', '并且', '或者', '还是', '以及', '然后', '兼顾', '保持', '避免', '确保', '否则', 'rather than', 'instead of', 'because', 'however', 'therefore', 'although')
        weak_prefixes = ('而', '但', '却', '并', '或', 'and', 'but', 'or', 'if', 'when', 'while', 'that', 'which')
        lowered = stripped.lower()
        if lowered.startswith(strong_prefixes): return 18.0
        if lowered.startswith(weak_prefixes): return 8.0
        return 0.0

    @classmethod
    def _is_broken_compound_wrap(cls, left_text, right_text):
        left = str(left_text or '').strip().lower()
        right = str(right_text or '').strip().lower()
        if not left or not right: return False
        broken_pairs = (('而', '不是'), ('并', '不是'), ('rather', 'than'), ('instead', 'of'))
        return any(left.endswith(prefix) and right.startswith(suffix) for prefix, suffix in broken_pairs)

    @classmethod
    def _wrap_subtitle_segment_greedily(cls, segment, max_line_length):
        wrapped_lines = []
        chars = []
        current_units = 0.0
        idx = 0
        while idx < len(segment):
            char = segment[idx]
            char_units = cls._estimate_subtitle_char_units(char)
            if chars and current_units + char_units > max_line_length:
                break_at = cls._find_wrap_boundary(chars)
                if break_at >= 0:
                    line_chars = chars[:break_at + 1]
                    remainder = ''.join(chars[break_at + 1:]).strip()
                else:
                    tail_start = len(chars)
                    while tail_start > 0 and cls._is_latin_word_char(chars[tail_start - 1]): tail_start -= 1
                    if 0 < tail_start < len(chars):
                        line_chars = chars[:tail_start]
                        remainder = ''.join(chars[tail_start:]).strip()
                    elif tail_start == 0 and all(cls._is_latin_word_char(c) for c in chars):
                        line_chars = chars
                        remainder = ''
                    else:
                        line_chars = chars
                        remainder = ''
                line = ''.join(line_chars).strip()
                if line: wrapped_lines.append(line)
                chars = list(remainder)
                current_units = cls._estimate_subtitle_text_units(remainder)
                continue
            chars.append(char)
            current_units += char_units
            idx += 1
        line = ''.join(chars).strip()
        if line: wrapped_lines.append(line)
        return wrapped_lines

    @classmethod
    def _find_balanced_wrap_index(cls, segment, max_line_length):
        best_index = -1
        best_score = None
        candidate_indices = cls._collect_candidate_wrap_indices(segment)
        if not candidate_indices: return -1
        for idx in candidate_indices:
            left = segment[:idx].strip()
            right = segment[idx:].strip()
            if not left or not right: continue
            left_units = cls._estimate_subtitle_text_units(left)
            right_units = cls._estimate_subtitle_text_units(right)
            boundary_char = segment[idx - 1]
            overflow = max(0.0, left_units - max_line_length) + max(0.0, right_units - max_line_length)
            score = abs(left_units - right_units) + overflow * 8.0
            if not cls._is_preferred_wrap_boundary(boundary_char): score += 4.5
            elif boundary_char.isspace(): score -= 1.5
            else: score -= 4.0
            if cls._is_short_orphan_tail(right): score += 15.0
            if left_units <= 3.0: score += 8.0
            shorter = min(left_units, right_units)
            longer = max(left_units, right_units)
            if shorter > 0 and longer / shorter > 3.0: score += 6.0
            score -= cls._semantic_wrap_bonus(right)
            if cls._is_broken_compound_wrap(left, right): score += 12.0
            if cls._is_cjk_cjk_split(segment, idx): score += 4.0
            if best_score is None or score < best_score:
                best_score = score
                best_index = idx
        return best_index

    _SINGLE_LINE_TOLERANCE = 3.5

    @classmethod
    def _wrap_landscape_segment_for_ass(cls, segment, single_line_limit, max_line_length):
        total_units = cls._estimate_subtitle_text_units(segment)
        if total_units <= single_line_limit: return [segment]
        tolerance = cls._SINGLE_LINE_TOLERANCE
        split_index = cls._find_balanced_wrap_index(segment, max_line_length)
        if split_index <= 0:
            if total_units <= single_line_limit + tolerance: return [segment]
            return cls._wrap_subtitle_segment_greedily(segment, max_line_length)
        first_line = segment[:split_index].strip()
        second_line = segment[split_index:].strip()
        if not first_line or not second_line:
            if total_units <= single_line_limit + tolerance: return [segment]
            return cls._wrap_subtitle_segment_greedily(segment, max_line_length)
        if cls._is_short_orphan_tail(second_line) and total_units <= single_line_limit + tolerance: return [segment]
        first_units = cls._estimate_subtitle_text_units(first_line)
        second_units = cls._estimate_subtitle_text_units(second_line)
        shorter = min(first_units, second_units)
        longer = max(first_units, second_units)
        if shorter > 0 and longer / shorter > 3.0 and total_units <= single_line_limit + tolerance: return [segment]
        if first_units > max_line_length * 1.35 or second_units > max_line_length * 1.35:
            fallback_lines = cls._wrap_subtitle_segment_greedily(segment, max_line_length)
            if len(fallback_lines) == 2 and not cls._is_short_orphan_tail(fallback_lines[1]): return fallback_lines
            if total_units <= single_line_limit + tolerance: return [segment]
            return fallback_lines
        return [first_line, second_line]

    @classmethod
    def _wrap_subtitle_text_for_ass(cls, text, video_width, video_height, return_meta=False, *, prefer_single_line=True, single_line_min_font_scale=None, style_overrides=None):
        normalized = cls._merge_subtitle_text_parts(str(text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n'))
        wrap_meta = {'forced_wrap': False, 'font_override': None, 'overflow_warning': False}
        if not normalized: return ('', wrap_meta) if return_meta else ''
        max_line_length, max_lines = cls._estimate_subtitle_layout_limits(video_width, video_height, style_overrides)
        style = cls._build_streaming_ass_style(video_width, video_height, style_overrides)
        is_portrait = float(style['PlayResY']) > float(style['PlayResX'])
        usable_width = max(120.0, float(style['PlayResX']) - float(style['MarginL']) - float(style['MarginR']))
        font_size = max(1.0, float(style['FontSize']))
        outline = float(style['Outline'])
        shadow = float(style['Shadow'])
        single_line_limit = int(cls._clamp(round(usable_width / font_size * cls._ASS_LANDSCAPE_SINGLE_LINE_DENSITY), cls._ASS_LANDSCAPE_SINGLE_LINE_LIMIT_MIN, cls._ASS_LANDSCAPE_SINGLE_LINE_LIMIT_MAX))
        if prefer_single_line:
            min_scale = max(cls._ASS_SINGLE_LINE_FONT_SCALE_MIN, float(single_line_min_font_scale or cls._ASS_SINGLE_LINE_FONT_SCALE_MIN))
            single_line = [normalized]
            single_fits, _, _, _ = cls._check_ass_lines_width_safety(single_line, usable_width, font_size, outline, shadow)
            if single_fits: wrapped_lines = single_line
            else:
                scaled_font_size, scaled_outline, scaled_shadow = cls._resolve_single_line_scaled_font(normalized, usable_width, font_size, outline, shadow, min_scale=min_scale)
                if scaled_font_size is not None and scaled_font_size < font_size:
                    wrapped_lines = single_line
                    wrap_meta['font_override'] = int(round(scaled_font_size))
                    ass_text = cls._compose_ass_dialogue_text(wrapped_lines, override_font_size=wrap_meta['font_override'])
                    return (ass_text, wrap_meta) if return_meta else ass_text
                wrapped_lines = cls._build_wrapped_lines_for_ass(normalized, is_portrait=is_portrait, max_line_length=max_line_length, max_lines=max_lines, single_line_limit=single_line_limit, aggressive=False)
        else: wrapped_lines = cls._build_wrapped_lines_for_ass(normalized, is_portrait=is_portrait, max_line_length=max_line_length, max_lines=max_lines, single_line_limit=single_line_limit, aggressive=False)
        fits, _, _, _ = cls._check_ass_lines_width_safety(wrapped_lines, usable_width, font_size, outline, shadow)
        candidate_lines = wrapped_lines
        if not fits:
            hard_wrap_lines, hard_wrap_fits = cls._find_safe_hard_wrap_lines(normalized, max_line_length=max_line_length, max_lines=max_lines, usable_width=usable_width, font_size=font_size, outline=outline, shadow=shadow)
            if hard_wrap_lines:
                candidate_lines = hard_wrap_lines
                wrap_meta['forced_wrap'] = candidate_lines != wrapped_lines
            fits = hard_wrap_fits
        if not fits and is_portrait and max_lines < 5:
            portrait_rescue_lines, portrait_rescue_fits = cls._find_portrait_rescue_lines(normalized, max_line_length=max_line_length, usable_width=usable_width, font_size=font_size, outline=outline, shadow=shadow)
            if portrait_rescue_lines:
                candidate_lines = portrait_rescue_lines
                wrap_meta['forced_wrap'] = True
                fits = portrait_rescue_fits
            elif not portrait_rescue_lines:
                portrait_fallback_lines, portrait_fallback_fits = cls._find_safe_hard_wrap_lines(normalized, max_line_length=max(max_line_length, cls._ASS_HARD_WRAP_MIN_LINE_LENGTH), max_lines=5, usable_width=usable_width, font_size=font_size, outline=outline, shadow=shadow)
                if portrait_fallback_lines:
                    candidate_lines = portrait_fallback_lines
                    wrap_meta['forced_wrap'] = True
                    fits = portrait_fallback_fits
        if not fits and not is_portrait and 1 < max_lines < 4:
            landscape_rescue_lines, landscape_rescue_fits = cls._find_landscape_rescue_lines(normalized, max_line_length=max_line_length, usable_width=usable_width, font_size=font_size, outline=outline, shadow=shadow)
            if landscape_rescue_lines:
                candidate_lines = landscape_rescue_lines
                wrap_meta['forced_wrap'] = True
                fits = landscape_rescue_fits
            elif not landscape_rescue_lines:
                rescue_lines, rescue_fits = cls._find_safe_hard_wrap_lines(normalized, max_line_length=max(max_line_length - 1, cls._ASS_HARD_WRAP_MIN_LINE_LENGTH), max_lines=3, usable_width=usable_width, font_size=font_size, outline=outline, shadow=shadow)
                if rescue_lines:
                    candidate_lines = rescue_lines
                    wrap_meta['forced_wrap'] = True
                    fits = rescue_fits
            if not fits and not landscape_rescue_lines:
                deep_rescue_lines, deep_rescue_fits = cls._find_safe_hard_wrap_lines(normalized, max_line_length=max(max_line_length - 2, cls._ASS_HARD_WRAP_MIN_LINE_LENGTH), max_lines=4, usable_width=usable_width, font_size=font_size, outline=outline, shadow=shadow)
                if deep_rescue_lines:
                    candidate_lines = deep_rescue_lines
                    wrap_meta['forced_wrap'] = True
                    fits = deep_rescue_fits
        override_font_size = None
        if not fits and candidate_lines:
            override_font_size, override_fits = cls._resolve_safe_override_font_size(candidate_lines, usable_width, font_size, outline, shadow)
            if override_font_size is not None:
                wrap_meta['font_override'] = int(round(override_font_size))
                fits = override_fits
        if not fits and candidate_lines: wrap_meta['overflow_warning'] = True
        ass_text = cls._compose_ass_dialogue_text(candidate_lines, override_font_size=override_font_size)
        return (ass_text, wrap_meta) if return_meta else ass_text

    @classmethod
    def _rebalance_split_cue_durations(cls, cues):
        if not cues: return []
        fixed_cues = [dict(cue or {}) for cue in cues]
        minimum_visible = 0.35
        preferred_duration = 0.6
        for idx, cue in enumerate(fixed_cues):
            start = float(cue.get('start', 0.0) or 0.0)
            end = float(cue.get('end', 0.0) or 0.0)
            if end - start >= 0.05: continue
            if idx > 0:
                prev = fixed_cues[idx - 1]
                prev_start = float(prev.get('start', 0.0) or 0.0)
                prev_end = float(prev.get('end', 0.0) or 0.0)
                target_start = max(prev_start + minimum_visible, end - preferred_duration)
                if target_start < end:
                    prev['end'] = target_start
                    cue['start'] = target_start
                    cue['end'] = end
                    continue
            if idx + 1 < len(fixed_cues):
                nxt = fixed_cues[idx + 1]
                next_start = float(nxt.get('start', 0.0) or 0.0)
                next_end = float(nxt.get('end', 0.0) or 0.0)
                target_end = min(next_end - minimum_visible, start + preferred_duration)
                if target_end > start:
                    cue['start'] = start
                    cue['end'] = target_end
                    nxt['start'] = target_end
        return fixed_cues

    @classmethod
    def _parse_subtitle_text_to_cues(cls, subtitle_text, video_width=None, video_height=None):
        from .srt_transform_engine import SrtTransformConfig, SrtTransformEngine
        engine = SrtTransformEngine(SrtTransformConfig(max_line_length=999, max_lines=99, normalize_punctuation=False, filter_filler_words=False))
        cues = engine.parse_srt(subtitle_text or '')
        if not cues: return []
        processed = engine.apply_text_processing(cues)
        return cls._rebalance_split_cue_durations(processed)

    @staticmethod
    def _normalize_font_match_name(font_name): return ' '.join(str(font_name or '').strip().split()).casefold()

    @staticmethod
    def _normalize_font_filename(font_name): return os.path.basename(str(font_name or '').strip()).casefold()

    @classmethod
    def _iter_bundled_font_paths(cls):
        fonts_dir = get_app_subdir('fonts')
        if not os.path.isdir(fonts_dir): return []
        font_paths = []
        for entry in os.listdir(fonts_dir):
            if os.path.splitext(entry)[1].lower() in cls._BUNDLED_FONT_EXTENSIONS: font_paths.append(os.path.join(fonts_dir, entry))
        return sorted(font_paths)

    @classmethod
    def _read_font_display_names(cls, font_path):
        from PIL import ImageFont
        pil_font = ImageFont.truetype(font_path, size=18)
        family_name, style_name = pil_font.getname()
        family_name = str(family_name or '').strip()
        style_name = str(style_name or '').strip()
        candidates = []
        if family_name and style_name: candidates.append(f"{family_name} {style_name}")
        if family_name: candidates.append(family_name)
        return tuple(dict.fromkeys(name for name in candidates if name))

    @classmethod
    def _find_bundled_font_by_name(cls, font_name, task_logger=None):
        normalized_target = cls._normalize_font_match_name(font_name)
        normalized_filename = cls._normalize_font_filename(font_name)
        if not normalized_target: return None
        for font_path in cls._iter_bundled_font_paths():
            if normalized_filename and os.path.basename(font_path).casefold() == normalized_filename:
                try: display_names = cls._read_font_display_names(font_path)
                except Exception: continue
                primary_name = display_names[0] if display_names else os.path.basename(font_path)
                family_name = display_names[1] if len(display_names) > 1 else primary_name
                return {'font_path': font_path, 'font_name': primary_name, 'font_family': family_name}
            try: display_names = cls._read_font_display_names(font_path)
            except Exception: continue
            for display_name in display_names:
                if cls._normalize_font_match_name(display_name) == normalized_target:
                    primary_name = display_names[0] if display_names else str(font_name).strip()
                    family_name = display_names[1] if len(display_names) > 1 else primary_name
                    return {'font_path': font_path, 'font_name': primary_name, 'font_family': family_name}
        return None

    def _resolve_subtitle_font(self, task_logger, temp_fonts_dir):
        config = getattr(self, 'config', {}) or {}
        configured_font_name = str(config.get('SUBTITLE_FONT_NAME') or 'NotoSansCJKsc-Regular.otf').strip()
        if not configured_font_name: configured_font_name = 'NotoSansCJKsc-Regular.otf'
        resolved_font = {'configured_font_name': configured_font_name, 'font_name': configured_font_name, 'font_family': configured_font_name, 'matched_font_name': None, 'font_path': None, 'temp_font_path': None}
        matched_font = self._find_bundled_font_by_name(configured_font_name, task_logger)
        if not matched_font:
            for fallback_path in self._iter_bundled_font_paths():
                try: display_names = self._read_font_display_names(fallback_path)
                except Exception: continue
                primary_name = display_names[0] if display_names else os.path.basename(fallback_path)
                family_name = display_names[1] if len(display_names) > 1 else primary_name
                matched_font = {'font_path': fallback_path, 'font_name': primary_name, 'font_family': family_name}
                break
        if not matched_font: return resolved_font
        resolved_font['font_path'] = matched_font['font_path']
        resolved_font['matched_font_name'] = matched_font['font_name']
        resolved_font['font_family'] = matched_font['font_family']
        try:
            temp_font_path = os.path.join(temp_fonts_dir, os.path.basename(matched_font['font_path']))
            shutil.copy2(matched_font['font_path'], temp_font_path)
            resolved_font['temp_font_path'] = temp_font_path
        except Exception: pass
        return resolved_font

    def _resolve_subtitle_style_overrides(self, task_logger=None):
        try: return parse_style_overrides(getattr(self, 'config', {}) or {})
        except Exception: return None

    @staticmethod
    def _style_overrides_differ_from_defaults(style_overrides) -> bool:
        if not isinstance(style_overrides, dict): return False
        try: defaults = parse_style_overrides({})
        except Exception: return True
        for key, value in style_overrides.items():
            if key not in defaults: return True
            if value != defaults[key]: return True
        return False

    @classmethod
    def _build_default_ass_document(cls, cues, font_family, video_width, video_height, *, prefer_single_line=True, single_line_min_font_scale=None, style_overrides=None):
        style, force_style = cls._build_subtitle_style_description(font_family, video_width, video_height, style_overrides)
        font_name = force_style['FontName']
        ass_header = (
            "[Script Info]\nTitle: Streaming Subtitle\nScriptType: v4.00+\n"
            f"PlayResX: {style['PlayResX']}\nPlayResY: {style['PlayResY']}\n"
            "WrapStyle: 0\nScaledBorderAndShadow: yes\nCollisions: Normal\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Default,{font_name},{force_style['FontSize']},{style['PrimaryColour']},{style['SecondaryColour']},{style['OutlineColour']},{style['BackColour']},"
            f"{style['Bold']},0,0,0,100,100,0,0,{style['BorderStyle']},{force_style['Outline']},{force_style['Shadow']},{force_style['Alignment']},{force_style['MarginL']},{force_style['MarginR']},{force_style['MarginV']},1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
        ass_lines = []
        forced_wrap_count = 0
        font_override_count = 0
        overflow_warning_count = 0
        for cue in cues or []:
            cue_dict = cue if isinstance(cue, dict) else {}
            wrapped_result = cls._wrap_subtitle_text_for_ass(cue_dict.get('text', ''), video_width, video_height, return_meta=True, prefer_single_line=prefer_single_line, single_line_min_font_scale=single_line_min_font_scale, style_overrides=style_overrides)
            if isinstance(wrapped_result, tuple): text, wrap_meta = wrapped_result
            else:
                text = wrapped_result
                wrap_meta = {}
            if not text: continue
            if wrap_meta.get('forced_wrap'): forced_wrap_count += 1
            if wrap_meta.get('font_override'): font_override_count += 1
            if wrap_meta.get('overflow_warning'): overflow_warning_count += 1
            ass_lines.append(f"Dialogue: 0,{cls._seconds_to_ass_timestamp(cue_dict.get('start', 0.0))},{cls._seconds_to_ass_timestamp(cue_dict.get('end', 0.0))},Default,,0,0,0,,{text}")
        body = '\n'.join(ass_lines)
        if body: body += '\n'
        return ass_header + body

    def _convert_srt_to_ass(self, subtitle_path, ass_path, task_logger, *, video_width=None, video_height=None, font_family=None, prefer_single_line=True, single_line_min_font_scale=None, style_overrides=None):
        try:
            source_path = subtitle_path
            subtitle_ext = os.path.splitext(subtitle_path)[1].lower()
            if subtitle_ext == '.vtt':
                converted_srt = self._convert_vtt_to_srt(subtitle_path, task_logger)
                if not converted_srt or not os.path.exists(converted_srt): return False
                source_path = converted_srt
            with open(source_path, 'r', encoding='utf-8-sig', errors='replace') as subtitle_file: subtitle_content = subtitle_file.read()
            cues = self._parse_subtitle_text_to_cues(subtitle_content, video_width=video_width, video_height=video_height)
            if not cues: return False
            config = getattr(self, 'config', {}) or {}
            if style_overrides is None: style_overrides = self._resolve_subtitle_style_overrides(task_logger)
            ass_content = self._build_default_ass_document(cues, font_family=font_family, video_width=video_width, video_height=video_height, prefer_single_line=prefer_single_line, single_line_min_font_scale=(single_line_min_font_scale if single_line_min_font_scale is not None else config.get('SUBTITLE_SINGLE_LINE_MIN_FONT_SCALE', self._ASS_SINGLE_LINE_FONT_SCALE_MIN)), style_overrides=style_overrides)
            with open(ass_path, 'w', encoding='utf-8') as ass_file: ass_file.write(ass_content)
            return True
        except Exception: return False

    def _embed_subtitle_in_video(self, task_id, video_path, subtitle_path, task_logger):
        task_before_encoding = get_task(task_id)
        previous_status = task_before_encoding['status'] if task_before_encoding else TASK_STATES['TRANSLATING_SUBTITLE']
        try:
            import os, tempfile, shutil, re, time, threading, queue
            ffmpeg_bin = get_ffmpeg_path(logger=task_logger)
            if not ffmpeg_bin or not os.path.exists(ffmpeg_bin):
                update_task(task_id, upload_progress=None, status=previous_status, silent=True)
                return None
            ffprobe_bin = get_ffprobe_path(ffmpeg_path=ffmpeg_bin, logger=task_logger)
            if not ffprobe_bin:
                update_task(task_id, upload_progress=None, status=previous_status, silent=True)
                return None
            video_dir = os.path.dirname(video_path)
            video_name = os.path.splitext(os.path.basename(video_path))[0]
            embedded_video_path = os.path.join(video_dir, f"{video_name}_with_subtitle.mp4")
            update_task(task_id, status=TASK_STATES['ENCODING_VIDEO'])
            _raise_if_cancelled(task_id, task_logger)
            video_duration = self._get_video_duration(video_path, task_logger)
            stream_info = self._get_video_stream_info(video_path, task_logger)
            input_width = stream_info.get('width') or 0
            input_height = stream_info.get('height') or 0
            input_fps = stream_info.get('fps') or 30
            audio_info = self._get_audio_stream_info(video_path, task_logger)
            gop = max(24, int(round(2 * input_fps)))
            gop_hevc = max(48, int(round(4 * input_fps)))
            subtitle_ext = os.path.splitext(subtitle_path)[1].lower()
            if subtitle_ext not in ('.srt', '.ass', '.ssa', '.vtt'): subtitle_ext = '.srt'
            temp_dir = tempfile.mkdtemp(prefix='subtitle_embed_')
            simple_video = os.path.abspath(video_path)
            simple_output = os.path.join(video_dir, f".{video_name}_with_subtitle.tmp.mp4")
            temp_fonts_dir = os.path.join(temp_dir, "fonts")
            os.makedirs(temp_fonts_dir, exist_ok=True)
            try:
                if os.path.exists(simple_output): os.remove(simple_output)
                style_overrides = self._resolve_subtitle_style_overrides(task_logger)
                subtitle_font = self._resolve_subtitle_font(task_logger, temp_fonts_dir)
                font_family = subtitle_font.get('font_family') or subtitle_font.get('configured_font_name') or 'Noto Sans CJK SC'
                render_subtitle_ext = subtitle_ext
                render_subtitle_name = f"sub{render_subtitle_ext}"
                render_subtitle_path = os.path.join(temp_dir, render_subtitle_name)
                if subtitle_ext in ('.ass', '.ssa'):
                    shutil.copy2(subtitle_path, render_subtitle_path)
                    filter_segments = [f"subtitles={render_subtitle_name}", "fontsdir=fonts", "charenc=UTF-8"]
                    if self._style_overrides_differ_from_defaults(style_overrides):
                        force_style = self._build_subtitle_force_style(font_family, input_width, input_height, style_overrides)
                        if force_style: filter_segments.append(force_style)
                else:
                    render_subtitle_ext = '.ass'
                    render_subtitle_name = "sub.ass"
                    render_subtitle_path = os.path.join(temp_dir, render_subtitle_name)
                    config = getattr(self, 'config', {}) or {}
                    if not self._convert_srt_to_ass(subtitle_path, render_subtitle_path, task_logger, video_width=input_width, video_height=input_height, font_family=font_family, prefer_single_line=config.get('SUBTITLE_PREFER_SINGLE_LINE', True), single_line_min_font_scale=config.get('SUBTITLE_SINGLE_LINE_MIN_FONT_SCALE', self._ASS_SINGLE_LINE_FONT_SCALE_MIN), style_overrides=style_overrides):
                        update_task(task_id, upload_progress=None, status=previous_status, silent=True)
                        return None
                    filter_segments = [f"subtitles={render_subtitle_name}", "fontsdir=fonts", "charenc=UTF-8"]
                vf_filter = ':'.join(filter_segments)
                _hw_encoder_cache = {}
                _hw_encoder_error_cache = {}
                _hw_encoder_probe_meta_cache = {}
                amd_backend_cache = None
                def _is_encoder_listed(encoder_name: str) -> bool:
                    try:
                        list_result = subprocess.run([ffmpeg_bin, '-hide_banner', '-encoders'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10)
                        return list_result.returncode == 0 and encoder_name in f"{list_result.stdout or ''}\n{list_result.stderr or ''}"
                    except Exception: return False
                def _detect_hw_encoder(encoder_name: str) -> bool:
                    if encoder_name in _hw_encoder_cache: return _hw_encoder_cache[encoder_name]
                    try:
                        available, probe_err, probe_meta = self._probe_hw_encoder_availability(ffmpeg_bin=ffmpeg_bin, encoder_name=encoder_name)
                        _hw_encoder_probe_meta_cache[encoder_name] = dict(probe_meta or {})
                        _hw_encoder_cache[encoder_name] = available
                        if not available: _hw_encoder_error_cache[encoder_name] = probe_err or '未知错误'
                        else: _hw_encoder_error_cache[encoder_name] = ''
                        return available
                    except Exception as e:
                        _hw_encoder_cache[encoder_name] = False
                        _hw_encoder_error_cache[encoder_name] = self._short_error_text(str(e))
                        return False
                def _detect_amd_backend() -> str:
                    nonlocal amd_backend_cache
                    if amd_backend_cache is not None: return amd_backend_cache
                    if _detect_hw_encoder('hevc_amf'): amd_backend_cache = 'amf'
                    elif _detect_hw_encoder('hevc_vaapi'): amd_backend_cache = 'vaapi'
                    else: amd_backend_cache = 'none'
                    return amd_backend_cache
                def _detect_nvidia() -> bool: return _detect_hw_encoder('hevc_nvenc')
                def _detect_intel() -> bool: return _detect_hw_encoder('hevc_qsv')
                def _detect_amd() -> bool: return _detect_amd_backend() != 'none'
                def _get_best_encoder() -> str:
                    if _detect_nvidia(): return 'nvidia'
                    if _detect_intel(): return 'intel'
                    if _detect_amd(): return 'amd'
                    return 'cpu'
                custom_video_params = self._parse_custom_video_params(task_logger)
                encoder_settings = parse_encoder_config(getattr(self, 'config', {}) or {})
                cpu_codec = normalize_cpu_codec(encoder_settings.get('cpu_codec'))
                target_quality = recommend_quality(input_height)
                effective_quality = target_quality
                if encoder_settings.get('quality_mode') == 'manual' and encoder_settings.get('quality_value') is not None:
                    effective_quality = float(encoder_settings['quality_value'])
                target_quality_str = format_quality_value(effective_quality)
                color_params = []
                color_map = {}
                try:
                    color_map = normalize_color_metadata(encoder_settings.get('color_metadata_mode'), stream_info)
                    color_params = resolve_color_metadata(encoder_settings.get('color_metadata_mode'), stream_info, logger=task_logger)
                except Exception: pass
                def _video_param_ctx(amd_backend=None, cpu_codec_override=None, hw_quality_boost=None):
                    ctx = {'height': input_height, 'gop': gop, 'gop_hevc': gop_hevc, 'quality_mode': encoder_settings.get('quality_mode'), 'quality_value': encoder_settings.get('quality_value'), 'cpu_preset': encoder_settings.get('cpu_preset'), 'cpu_preset_hd': encoder_settings.get('cpu_preset_hd'), 'duration_s': video_duration, 'hw_quality_boost': (encoder_settings.get('hw_quality_boost') if hw_quality_boost is None else hw_quality_boost), 'hw_quality_level': encoder_settings.get('hw_quality_level'), 'cpu_codec': cpu_codec_override or encoder_settings.get('cpu_codec'), 'software_tune': encoder_settings.get('software_tune'), 'color_map': color_map, 'custom_params': custom_video_params}
                    if amd_backend is not None: ctx['amd_backend'] = amd_backend
                    return ctx
                def build_cpu_params(cpu_codec_override=None, hw_quality_boost=None): return build_encoder_params('cpu', _video_param_ctx(cpu_codec_override=cpu_codec_override, hw_quality_boost=hw_quality_boost))
                def build_nvidia_params(hw_quality_boost=None): return build_encoder_params('nvidia', _video_param_ctx(hw_quality_boost=hw_quality_boost))
                def build_intel_params(hw_quality_boost=None): return build_encoder_params('intel', _video_param_ctx(hw_quality_boost=hw_quality_boost))
                def build_amd_params(hw_quality_boost=None): return build_encoder_params('amd', _video_param_ctx(_detect_amd_backend(), hw_quality_boost=hw_quality_boost))
                def is_vaapi_encoder() -> bool: return actual_encoder == 'amd' and _detect_amd_backend() == 'vaapi'
                encoder_pref = str(self.config.get('VIDEO_ENCODER', 'auto')).lower().strip()
                actual_encoder = encoder_pref
                if encoder_pref == 'auto': actual_encoder = _get_best_encoder()
                elif encoder_pref == 'nvidia':
                    if not _detect_nvidia(): actual_encoder = _get_best_encoder()
                elif encoder_pref == 'intel':
                    if not _detect_intel(): actual_encoder = _get_best_encoder()
                elif encoder_pref == 'amd':
                    if not _detect_amd(): actual_encoder = _get_best_encoder()
                if actual_encoder == 'nvidia': vparams = build_nvidia_params()
                elif actual_encoder == 'intel': vparams = build_intel_params()
                elif actual_encoder == 'amd':
                    if _detect_amd_backend() == 'none':
                        actual_encoder = 'cpu'
                        vparams = build_cpu_params()
                    else: vparams = build_amd_params()
                else: vparams = build_cpu_params()
                aparams = self._build_audio_transcode_params(audio_info)
                main_color_params = list(color_params)
                if is_vaapi_encoder(): final_vf = f"{vf_filter},format=nv12,hwupload"
                else: final_vf = vf_filter
                cmd = self._build_embed_ffmpeg_cmd(ffmpeg_bin=ffmpeg_bin, input_video=simple_video, vf_filter=final_vf, vparams=vparams, aparams=aparams, output_video=simple_output, color_params=main_color_params)
                timeout = self._estimate_embed_timeout(video_duration, cpu_codec if actual_encoder == 'cpu' else None)
                def _execute_embed(embed_cmd, run_timeout, stage_label=''):
                    stage_suffix = f"[{stage_label}] " if stage_label else ''
                    proc = subprocess.Popen(embed_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=temp_dir, encoding='utf-8', errors='replace')
                    register_active_process(task_id, proc)
                    try:
                        stage_output_queue = queue.Queue()
                        stage_error_queue = queue.Queue()
                        def read_stream(stream, target_queue, stream_name):
                            try:
                                if stream is not None:
                                    for raw_line in stream: target_queue.put(raw_line.strip())
                            except Exception: pass
                            finally: target_queue.put(None)
                        output_thread = threading.Thread(target=read_stream, args=(proc.stdout, stage_output_queue, 'stdout'), daemon=True)
                        error_thread = threading.Thread(target=read_stream, args=(proc.stderr, stage_error_queue, 'stderr'), daemon=True)
                        output_thread.start()
                        error_thread.start()
                        stage_last_time = 0
                        stage_start_time = time.time()
                        stage_last_progress_time = stage_start_time
                        stage_error_messages = []
                        stage_timed_out = False
                        while True:
                            if is_task_cancelled(task_id):
                                proc.terminate()
                                try: proc.wait(timeout=PROCESS_TERMINATE_WAIT_SECONDS)
                                except subprocess.TimeoutExpired:
                                    if proc.poll() is None: proc.kill()
                                raise TaskCancelledError("任务已取消")
                            if time.time() - stage_start_time > run_timeout:
                                stage_timed_out = True
                                proc.terminate()
                                try: proc.wait(timeout=PROCESS_TERMINATE_WAIT_SECONDS)
                                except subprocess.TimeoutExpired:
                                    if proc.poll() is None: proc.kill()
                                break
                            if proc.poll() is not None: break
                            try:
                                line = stage_output_queue.get(timeout=1)
                                if line is None: break
                                if line.startswith('out_time_us='):
                                    try:
                                        time_us = int(line.split('=')[1])
                                        current_time = time_us / 1000000.0
                                        if video_duration and current_time > stage_last_time:
                                            progress = min((current_time / video_duration) * 100, 100)
                                            update_task(task_id, upload_progress=f"{progress:.1f}%", silent=True)
                                            stage_last_time = current_time
                                            stage_last_progress_time = time.time()
                                    except (ValueError, IndexError): continue
                            except queue.Empty: continue
                            try:
                                error_line = stage_error_queue.get_nowait()
                                if error_line:
                                    stage_error_messages.append(error_line)
                                    if len(stage_error_messages) > 50: stage_error_messages.pop(0)
                            except queue.Empty: pass
                        try: proc.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        for stream_thread in (output_thread, error_thread):
                            try: stream_thread.join(timeout=1.0)
                            except Exception: pass
                        for _ in range(200):
                            try:
                                drained = stage_error_queue.get_nowait()
                            except queue.Empty: break
                            if drained:
                                stage_error_messages.append(drained)
                                if len(stage_error_messages) > 50: stage_error_messages.pop(0)
                        return proc.returncode, '\n'.join(stage_error_messages), os.path.exists(simple_output), stage_timed_out
                    finally: unregister_active_process(task_id, proc)
                embed_started_at = time.monotonic()
                first_stage_budget = max(300.0, float(timeout))
                process_returncode, error_output_full, output_ready, first_timed_out = _execute_embed(cmd, first_stage_budget)
                if process_returncode == 0 and output_ready:
                    self._finalize_embedded_video_output(simple_output, embedded_video_path)
                    update_task(task_id, upload_progress=None, status=previous_status, silent=True)
                    return embedded_video_path
                hw_error_detected = self._is_known_hw_encoder_error(error_output_full)
                hw_option_error = self._is_hw_option_error(error_output_full)
                retry_stages = self._resolve_embed_retry_stages(actual_encoder, encoder_settings.get('hw_quality_boost'), hw_error_detected, hw_option_error, cpu_codec)
                if first_timed_out: retry_stages = self._drop_same_encoder_stage_after_timeout(retry_stages)
                def _stage_budget(stage): return self._embed_stage_budget(video_duration, cpu_codec, stage, first_stage_budget)
                overall_deadline = embed_started_at + first_stage_budget + sum(_stage_budget(stage) for stage in retry_stages)
                for stage in retry_stages:
                    if is_task_cancelled(task_id): raise TaskCancelledError("任务已取消")
                    remaining_s = overall_deadline - time.monotonic()
                    if remaining_s <= 0: break
                    if stage == 'hw_no_boost':
                        stage_label = f"{actual_encoder} 关闭质量增强"
                        stage_vparams = build_nvidia_params(hw_quality_boost=False) if actual_encoder == 'nvidia' else (build_intel_params(hw_quality_boost=False) if actual_encoder == 'intel' else (build_amd_params(hw_quality_boost=False) if actual_encoder == 'amd' else build_cpu_params(hw_quality_boost=False)))
                        stage_filter = final_vf
                        stage_color_params = list(color_params)
                    elif stage == 'cpu_x264':
                        stage_label = 'CPU 软编码 (libx265 回退至 libx264)'
                        stage_vparams = build_cpu_params(cpu_codec_override='x264')
                        stage_filter = vf_filter
                        stage_color_params = list(color_params)
                    else:
                        stage_label = 'CPU 软编码'
                        stage_vparams = build_cpu_params()
                        stage_filter = vf_filter
                        stage_color_params = list(color_params)
                    stage_budget = _stage_budget(stage)
                    stage_timeout = int(max(60.0, min(remaining_s, stage_budget)))
                    cmd_retry = self._build_embed_ffmpeg_cmd(ffmpeg_bin=ffmpeg_bin, input_video=simple_video, vf_filter=stage_filter, vparams=stage_vparams, aparams=aparams, output_video=simple_output, color_params=stage_color_params)
                    retry_returncode, retry_error, retry_ready, _stage_timed_out = _execute_embed(cmd_retry, stage_timeout, stage_label)
                    if retry_returncode == 0 and retry_ready:
                        self._finalize_embedded_video_output(simple_output, embedded_video_path)
                        update_task(task_id, upload_progress=None, status=previous_status, silent=True)
                        return embedded_video_path
                    try:
                        if os.path.exists(simple_output): os.remove(simple_output)
                    except Exception: pass
                update_task(task_id, upload_progress=None, status=previous_status, silent=True)
                return None
            finally:
                try:
                    if simple_output and os.path.exists(simple_output): os.remove(simple_output)
                except Exception: pass
                try: shutil.rmtree(temp_dir)
                except Exception: pass
        except TaskCancelledError:
            update_task(task_id, upload_progress=None, status=previous_status, silent=True)
            raise
        except Exception:
            update_task(task_id, upload_progress=None, status=previous_status, silent=True)
            return None

    def _get_video_duration(self, video_path, task_logger):
        try:
            ffmpeg_bin = get_ffmpeg_path(logger=task_logger)
            ffprobe_bin = get_ffprobe_path(ffmpeg_path=ffmpeg_bin, logger=task_logger)
            cmd = [ffprobe_bin, '-v', 'quiet', '-print_format', 'json', '-show_format', video_path]
            result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
            if result.returncode == 0:
                data = json.loads(result.stdout)
                return float(data['format']['duration'])
            return None
        except Exception: return None

    def _get_video_stream_info(self, video_path, task_logger):
        info: dict[str, float | int | str | None] = {"width": None, "height": None, "fps": None, "pix_fmt": None, "codec_name": None, "bit_rate": None, "color_space": None, "color_primaries": None, "color_transfer": None, "color_range": None}
        try:
            ffmpeg_bin = get_ffmpeg_path(logger=task_logger)
            ffprobe_bin = get_ffprobe_path(ffmpeg_path=ffmpeg_bin, logger=task_logger)
            cmd = [ffprobe_bin, '-v', 'quiet', '-print_format', 'json', '-select_streams', 'v:0', '-show_streams', video_path]
            result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)
            if result.returncode == 0:
                data = json.loads(result.stdout)
                streams = data.get('streams', [])
                if streams:
                    s = streams[0]
                    info['width'] = s.get('width')
                    info['height'] = s.get('height')
                    info['pix_fmt'] = s.get('pix_fmt')
                    info['codec_name'] = s.get('codec_name')
                    info['color_space'] = s.get('color_space')
                    info['color_primaries'] = s.get('color_primaries')
                    info['color_transfer'] = s.get('color_transfer')
                    info['color_range'] = s.get('color_range')
                    bit_rate = s.get('bit_rate')
                    if bit_rate:
                        try: info['bit_rate'] = int(bit_rate)
                        except Exception: pass
                    r = s.get('avg_frame_rate') or s.get('r_frame_rate')
                    if r and r != '0/0':
                        try:
                            num, den = r.split('/')
                            fps = float(num) / float(den) if float(den) != 0 else 0
                            if fps > 1: info['fps'] = fps  # type: ignore
                        except Exception: pass
        except Exception: pass
        return info

    def _get_audio_stream_info(self, video_path, task_logger):
        info: dict[str, int | str | None] = {"codec_name": None, "bit_rate": None, "sample_rate": None, "channels": None, "sample_fmt": None}
        try:
            ffmpeg_bin = get_ffmpeg_path(logger=task_logger)
            ffprobe_bin = get_ffprobe_path(ffmpeg_path=ffmpeg_bin, logger=task_logger)
            cmd = [ffprobe_bin, '-v', 'quiet', '-print_format', 'json', '-select_streams', 'a:0', '-show_streams', video_path]
            result = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)
            if result.returncode == 0:
                data = json.loads(result.stdout)
                streams = data.get('streams', [])
                if streams:
                    s = streams[0]
                    info['codec_name'] = s.get('codec_name')
                    bit_rate = s.get('bit_rate')
                    if bit_rate:
                        try: info['bit_rate'] = int(bit_rate)
                        except Exception: pass
                    sr = s.get('sample_rate')
                    if sr:
                        try: info['sample_rate'] = int(sr)
                        except Exception: pass
                    info['channels'] = s.get('channels')
                    info['sample_fmt'] = s.get('sample_fmt')
        except Exception: pass
        return info

    def _generate_tags(self, task_id, task_logger):
        from modules.ai_enhancer import generate_acfun_tags
        task = get_task(task_id)
        if not task: return
        update_task(task_id, status=TASK_STATES['TAGGING'])
        from modules.utils import safe_str
        title = safe_str(task.get('video_title_translated') or task.get('video_title_original'))
        description = safe_str(task.get('description_translated') or task.get('description_original'))
        openai_config = {'OPENAI_API_KEY': self.config.get('OPENAI_API_KEY', ''), 'OPENAI_BASE_URL': self.config.get('OPENAI_BASE_URL', ''), 'OPENAI_MODEL_NAME': self.config.get('OPENAI_MODEL_NAME', 'gpt-3.5-turbo'), 'OPENAI_THINKING_ENABLED': self.config.get('OPENAI_THINKING_ENABLED', False), 'OPENAI_ENABLED': self.config.get('OPENAI_ENABLED', True), 'FALLBACK_OPENAI_API_KEY': self.config.get('FALLBACK_OPENAI_API_KEY', ''), 'FALLBACK_OPENAI_BASE_URL': self.config.get('FALLBACK_OPENAI_BASE_URL', ''), 'FALLBACK_OPENAI_MODEL_NAME': self.config.get('FALLBACK_OPENAI_MODEL_NAME', ''), 'FIXED_PARTITION_ID': self.config.get('FIXED_PARTITION_ID', '')}
        openai_config = _backfill_openai_config(openai_config)
        preset_tags = parse_preset_tags(self.config.get('PRESET_TAGS', ''))
        preset_effective = is_preset_tags_effective(self.config)
        if not preset_effective:
            if self.config.get('GENERATE_TAGS', True) and (title or description):
                tags = generate_acfun_tags(title, description, openai_config=openai_config, task_id=task_id)
                if tags: update_task(task_id, tags_generated=json.dumps(tags[:6], ensure_ascii=False))
                else: update_task(task_id, tags_generated=json.dumps([], ensure_ascii=False))
            else: update_task(task_id, tags_generated=json.dumps([], ensure_ascii=False))
            return True
        existing_tags = _normalize_tags_list(task.get('tags_generated'))
        ai_tags = []
        if self.config.get('GENERATE_TAGS', True) and (title or description):
            raw_tags = generate_acfun_tags(title, description, openai_config=openai_config, task_id=task_id, avoid_tags=preset_tags) or []
            ai_tags = [str(tag).strip() for tag in raw_tags if str(tag or '').strip()]
        merged_tags = merge_tags(preset_tags, existing_tags + ai_tags, limit=BILIBILI_TAG_LIMIT)
        update_task(task_id, tags_generated=json.dumps(merged_tags, ensure_ascii=False))
        return True

    def _recommend_partition(self, task_id, task_logger):
        from modules.ai_enhancer import recommend_acfun_partition, recommend_bilibili_partition, recommend_partitions_aio
        task = get_task(task_id)
        if not task: return
        update_task(task_id, status=TASK_STATES['PARTITIONING'])
        title = task.get('video_title_translated', '') or task.get('video_title_original', '')
        description = task.get('description_translated', '') or task.get('description_original', '')
        title_original = task.get('video_title_original', '') or ''
        description_original = task.get('description_original', '') or ''
        title_translated = task.get('video_title_translated', '') or ''
        description_translated = task.get('description_translated', '') or ''
        tags_generated = _normalize_tags_list(task.get('tags_generated'))
        upload_target = _get_task_upload_target(task)
        openai_config = {'OPENAI_API_KEY': self.config.get('OPENAI_API_KEY', ''), 'OPENAI_BASE_URL': self.config.get('OPENAI_BASE_URL', ''), 'OPENAI_MODEL_NAME': self.config.get('OPENAI_MODEL_NAME', 'gpt-3.5-turbo'), 'OPENAI_THINKING_ENABLED': self.config.get('OPENAI_THINKING_ENABLED', False), 'OPENAI_ENABLED': self.config.get('OPENAI_ENABLED', True), 'OPENAI_TIMEOUT_SECONDS': self.config.get('OPENAI_TIMEOUT_SECONDS', 600), 'FALLBACK_OPENAI_API_KEY': self.config.get('FALLBACK_OPENAI_API_KEY', ''), 'FALLBACK_OPENAI_BASE_URL': self.config.get('FALLBACK_OPENAI_BASE_URL', ''), 'FALLBACK_OPENAI_MODEL_NAME': self.config.get('FALLBACK_OPENAI_MODEL_NAME', ''), 'FIXED_PARTITION_ID': self.config.get('FIXED_PARTITION_ID', ''), 'FIXED_PARTITION_ID_BILIBILI': self.config.get('FIXED_PARTITION_ID_BILIBILI', ''), 'RECOMMEND_PARTITION_WITH_COVER': self.config.get('RECOMMEND_PARTITION_WITH_COVER', False)}
        openai_config = _backfill_openai_config(openai_config)
        cover_path = task.get('cover_path_local', '')
        if not self.config.get('RECOMMEND_PARTITION', False) or not (title or description): return True
        targets_to_recommend = []
        if upload_target == UPLOAD_TARGET_BOTH: targets_to_recommend = [UPLOAD_TARGET_ACFUN, UPLOAD_TARGET_BILIBILI]
        elif upload_target == UPLOAD_TARGET_BILI_DOUYIN: targets_to_recommend = [UPLOAD_TARGET_BILIBILI]
        elif upload_target == UPLOAD_TARGET_BILIBILI: targets_to_recommend = [UPLOAD_TARGET_BILIBILI]
        else: targets_to_recommend = [UPLOAD_TARGET_ACFUN]
        platform_results = {}
        zone_data = []
        id_mapping_data = []
        if UPLOAD_TARGET_BILIBILI in targets_to_recommend:
            try:
                from .bilibili_zones import get_zone_list_sub
                zone_data = get_zone_list_sub()
            except Exception: pass
        if UPLOAD_TARGET_ACFUN in targets_to_recommend:
            from .utils import get_app_subdir
            id_mapping_path = os.path.join(get_app_subdir('acfunid'), 'id_mapping.json')
            try:
                if os.path.exists(id_mapping_path):
                    with open(id_mapping_path, 'r', encoding='utf-8') as f: id_mapping_data = json.load(f)
            except Exception: id_mapping_data = []
        if targets_to_recommend == [UPLOAD_TARGET_ACFUN, UPLOAD_TARGET_BILIBILI]:
            platform_results = recommend_partitions_aio(title, description, acfun_id_mapping_data=id_mapping_data, bilibili_zone_data=zone_data, title_original=title_original, description_original=description_original, title_translated=title_translated, description_translated=description_translated, tags=tags_generated, openai_config=openai_config, task_id=task_id, cover_path=cover_path, include_cover_for_ai=self.config.get('RECOMMEND_PARTITION_WITH_COVER', False))
        else:
            for platform in targets_to_recommend:
                partition_selection = None
                if platform == UPLOAD_TARGET_BILIBILI:
                    if not zone_data:
                        platform_results[platform] = {}
                        continue
                    partition_selection = recommend_bilibili_partition(title, description, zone_data, title_original=title_original, description_original=description_original, title_translated=title_translated, description_translated=description_translated, tags=tags_generated, openai_config=openai_config, task_id=task_id, cover_path=cover_path, include_cover_for_ai=self.config.get('RECOMMEND_PARTITION_WITH_COVER', False))
                else:
                    if not id_mapping_data:
                        platform_results[platform] = {}
                        continue
                    partition_selection = recommend_acfun_partition(title, description, id_mapping_data, title_original=title_original, description_original=description_original, title_translated=title_translated, description_translated=description_translated, tags=tags_generated, openai_config=openai_config, task_id=task_id, cover_path=cover_path, include_cover_for_ai=self.config.get('RECOMMEND_PARTITION_WITH_COVER', False))
                platform_results[platform] = partition_selection or {}
        for platform in targets_to_recommend:
            partition_selection = platform_results.get(platform) or {}
            recommended_partition_id = str(partition_selection.get('id') or '').strip()
            if recommended_partition_id:
                selected_field = _get_partition_field_name(platform, 'selected')
                recommended_field = _get_partition_field_name(platform, 'recommended')
                latest_task = get_task(task_id) or {}
                updates: Dict[str, Any] = {recommended_field: recommended_partition_id}
                if not str(latest_task.get(selected_field) or '').strip(): updates[selected_field] = recommended_partition_id
                update_task(task_id, **updates)
        return True

    def _moderate_content(self, task_id, task_logger):
        from modules.content_moderator import AlibabaCloudModerator
        task = get_task(task_id)
        if not task: return
        update_task(task_id, status=TASK_STATES['MODERATING'])
        title = task.get('video_title_translated', '') or task.get('video_title_original', '')
        description = task.get('description_translated', '') or task.get('description_original', '')
        tags_list = []
        if task.get('tags_generated'):
            try: tags_list = json.loads(task.get('tags_generated', '[]'))
            except json.JSONDecodeError: pass
        url_pattern = r'https?://(?:[-\w.]|(?:%[\da-fA-F]{2}))+'
        email_pattern = r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b'
        filtered_title = re.sub(url_pattern, '', title)
        filtered_title = re.sub(email_pattern, '', filtered_title)
        from modules.utils import safe_str
        filtered_description = re.sub(url_pattern, '', safe_str(description))
        filtered_description = re.sub(email_pattern, '', filtered_description)
        filtered_description = re.sub(r'\\n{3,}', '\\n\\n', filtered_description)
        aliyun_config = {'ALIYUN_ACCESS_KEY_ID': self.config.get('ALIYUN_ACCESS_KEY_ID', ''), 'ALIYUN_ACCESS_KEY_SECRET': self.config.get('ALIYUN_ACCESS_KEY_SECRET', ''), 'ALIYUN_CONTENT_MODERATION_REGION': self.config.get('ALIYUN_CONTENT_MODERATION_REGION', 'cn-shanghai')}
        text_moderation_service = self.config.get('ALIYUN_TEXT_MODERATION_SERVICE', 'comment_detection')
        moderator = AlibabaCloudModerator(aliyun_config, task_id)
        title_result = moderator.moderate_text(filtered_title, service_type=text_moderation_service)
        description_result = moderator.moderate_text(filtered_description, service_type=text_moderation_service)
        tags_for_moderation_string = ""
        if tags_list: tags_for_moderation_string = "，".join(tags_list)
        tags_moderation_result = {"pass": True, "details": [{"label": "skipped", "suggestion": "pass", "reason": "没有生成标签或标签为空"}]}
        if tags_for_moderation_string: tags_moderation_result = moderator.moderate_text(tags_for_moderation_string, service_type=text_moderation_service)
        cover_result = {"pass": True, "details": [{"label": "skipped", "suggestion": "pass", "reason": "封面审核已禁用"}]}
        moderation_result = {"title": title_result, "description": description_result, "tags": tags_moderation_result, "cover": cover_result, "overall_pass": title_result.get("pass", True) and description_result.get("pass", True) and tags_moderation_result.get("pass", True)}
        update_task(task_id, moderation_result=json.dumps(moderation_result, ensure_ascii=False))
        if not moderation_result["overall_pass"]:
            update_task(task_id, status=TASK_STATES['AWAITING_REVIEW'], error_category=CONTENT_MODERATION_ERROR_CATEGORY)

    def _get_embedded_video_candidate(self, video_path: str, subtitle_paths=None) -> str:
        def _is_fresh(candidate: str) -> bool:
            if not candidate or not os.path.exists(candidate): return False
            try: candidate_mtime = os.path.getmtime(candidate)
            except OSError: return False
            for subtitle_path in (subtitle_paths or []):
                if not subtitle_path or not os.path.exists(subtitle_path): continue
                try:
                    if os.path.getmtime(subtitle_path) > candidate_mtime + 1e-6: return False
                except OSError: continue
            return True
        if not video_path: return ''
        if os.path.exists(video_path):
            base_name_no_ext = os.path.splitext(os.path.basename(video_path))[0]
            if base_name_no_ext.endswith('_with_subtitle') and _is_fresh(video_path): return video_path
        video_dir = os.path.dirname(video_path)
        video_name = os.path.splitext(os.path.basename(video_path))[0]
        candidate = os.path.join(video_dir, f"{video_name}_with_subtitle.mp4")
        return candidate if _is_fresh(candidate) else ''

    def _resolve_existing_subtitle_assets(self, task_id: str, task: dict, task_dir: str):
        def _existing_path(value):
            path_value = str(value or '').strip()
            return path_value if path_value and os.path.exists(path_value) else ''
        subtitle_path_original = _existing_path(task.get('subtitle_path_original'))
        subtitle_path_translated = _existing_path(task.get('subtitle_path_translated'))
        subtitle_language = str(task.get('subtitle_language_detected') or '').strip().lower()
        if not subtitle_path_translated:
            translated_candidate = os.path.join(task_dir, f"translated_{task_id}.srt")
            if os.path.exists(translated_candidate): subtitle_path_translated = translated_candidate
        if not subtitle_path_original:
            for ext in ('.srt', '.vtt'):
                asr_candidate = os.path.join(task_dir, f"asr_{task_id}{ext}")
                if os.path.exists(asr_candidate):
                    subtitle_path_original = asr_candidate
                    break
        subtitle_candidates = []
        try:
            for name in os.listdir(task_dir):
                lower = name.lower()
                if lower.endswith('.srt') or lower.endswith('.vtt'): subtitle_candidates.append(os.path.join(task_dir, name))
        except Exception: subtitle_candidates = []
        subtitle_candidates = sorted(set(subtitle_candidates))
        for candidate in subtitle_candidates:
            lower_name = os.path.basename(candidate).lower()
            if lower_name.startswith('translated_'):
                if not subtitle_path_translated: subtitle_path_translated = candidate
                continue
            if not subtitle_path_original: subtitle_path_original = candidate
        return subtitle_path_original, subtitle_path_translated, subtitle_language

    def _prepare_subtitle_for_upload(self, task_id, task_logger):
        task = get_task(task_id)
        if not task: return None
        video_path = task.get('video_path_local', '')
        if not video_path or not os.path.exists(video_path): return get_task(task_id)
        try:
            _raise_if_cancelled(task_id, task_logger)
            task_dir = os.path.dirname(video_path)
            embed_quality_state = str(task.get('subtitle_quality_state') or '').strip().lower() or 'ok'
            qc_failed = task.get('subtitle_qc_failed') == 1
            embed_blocked = not _subtitle_embed_allowed(self.config, embed_quality_state, qc_failed, qc_reason=task.get('subtitle_qc_reason'), task_logger=task_logger)
            config_embed_enabled = _as_bool(self.config.get('SUBTITLE_EMBED_IN_VIDEO', True))
            embed_allowed = config_embed_enabled and not embed_blocked
            reusable_embedded_video = self._get_embedded_video_candidate(video_path, subtitle_paths=_candidate_subtitle_paths(task, task_dir))
            if reusable_embedded_video and not embed_blocked:
                if reusable_embedded_video != video_path: update_task(task_id, video_path_local=reusable_embedded_video)
                return get_task(task_id)
            should_embed_subtitle = embed_allowed
            translation_enabled = _as_bool(self.config.get('SUBTITLE_TRANSLATION_ENABLED', False))
            subtitle_path_original, subtitle_path_translated, subtitle_language = self._resolve_existing_subtitle_assets(task_id, task, task_dir)
            if subtitle_path_original and not subtitle_language: subtitle_language = self._detect_subtitle_language(subtitle_path_original)
            reusable_updates = {}
            if subtitle_path_original and task.get('subtitle_path_original') != subtitle_path_original: reusable_updates['subtitle_path_original'] = subtitle_path_original
            if subtitle_path_translated and task.get('subtitle_path_translated') != subtitle_path_translated: reusable_updates['subtitle_path_translated'] = subtitle_path_translated
            if subtitle_language and task.get('subtitle_language_detected') != subtitle_language: reusable_updates['subtitle_language_detected'] = subtitle_language
            if reusable_updates:
                update_task(task_id, **reusable_updates)
                task = get_task(task_id) or task
            if subtitle_path_translated and os.path.exists(subtitle_path_translated):
                if not should_embed_subtitle: return get_task(task_id)
                recorded_original = str(task.get('subtitle_path_original') or '')
                if subtitle_path_original and os.path.exists(subtitle_path_original):
                    qc_target = subtitle_path_original
                    qc_force_asr = None
                else:
                    qc_target = subtitle_path_translated
                    qc_force_asr = _is_asr_subtitle_artifact(task_id, recorded_original)
                if not self._ensure_asr_subtitle_qc(task_id, qc_target, task_logger, embed_quality_state, force_asr=qc_force_asr)[0]: return get_task(task_id)
                embedded_video_path = self._embed_subtitle_in_video(task_id, video_path, subtitle_path_translated, task_logger)
                if embedded_video_path:
                    update_task(task_id, video_path_local=embedded_video_path, subtitle_path_original=subtitle_path_original, subtitle_path_translated=subtitle_path_translated, subtitle_language_detected=subtitle_language, subtitle_warning_message=None)
                else:
                    update_task(task_id, subtitle_warning_message='subtitle_embed_failed')
                return get_task(task_id)
            if subtitle_path_original and (str(subtitle_language or '').startswith('zh') or not translation_enabled):
                if not should_embed_subtitle: return get_task(task_id)
                if not self._ensure_asr_subtitle_qc(task_id, subtitle_path_original, task_logger, embed_quality_state)[0]: return get_task(task_id)
                embedded_video_path = self._embed_subtitle_in_video(task_id, video_path, subtitle_path_original, task_logger)
                if embedded_video_path:
                    update_task(task_id, video_path_local=embedded_video_path, subtitle_path_original=subtitle_path_original, subtitle_path_translated=None, subtitle_language_detected=subtitle_language or 'zh', subtitle_warning_message=None)
                else:
                    update_task(task_id, subtitle_warning_message='subtitle_embed_failed')
                return get_task(task_id)
            if not translation_enabled and (subtitle_path_original or subtitle_path_translated): return get_task(task_id)
            subtitle_files = []
            try:
                for name in os.listdir(task_dir):
                    lower = name.lower()
                    if lower.endswith('.srt') or lower.endswith('.vtt'): subtitle_files.append(os.path.join(task_dir, name))
            except Exception: pass
            if _is_asr_enabled(self.config):
                if translation_enabled: self._translate_subtitle(task_id, task_logger)
                else:
                    if not subtitle_files:
                        try:
                            from modules.speech_recognition import create_speech_recognizer_from_config
                            recognizer = create_speech_recognizer_from_config(self.config, task_id)
                        except Exception: recognizer = None
                        if recognizer:
                            _t2 = get_task(task_id)
                            prev_status2 = _t2['status'] if _t2 else TASK_STATES['UPLOADING']
                            update_task(task_id, status=TASK_STATES['ASR_TRANSCRIBING'])
                            asr_ext = '.srt' if str(self.config.get('SPEECH_RECOGNITION_OUTPUT_FORMAT', 'srt')).lower() == 'srt' else '.vtt'
                            asr_subtitle_path = os.path.join(task_dir, f"asr_{task_id}{asr_ext}")
                            _raise_if_cancelled(task_id, task_logger)
                            should_embed_subtitle = config_embed_enabled
                            update_task(task_id, asr_warning_message=None, subtitle_qc_failed=0, subtitle_qc_reason=None, subtitle_qc_score=None, subtitle_qc_checked_at=None, subtitle_warning_message=None, subtitle_quality_state=None)
                            out_path = recognizer.transcribe_video_to_subtitles(video_path, asr_subtitle_path)
                            update_task(task_id, status=prev_status2)
                            quality_state = str(getattr(recognizer, 'last_quality_state', '') or 'ok').strip().lower() or 'ok'
                            if out_path and os.path.exists(out_path):
                                detected_lang = self._detect_subtitle_language(out_path)
                                update_task(task_id, asr_warning_message=(getattr(recognizer, 'last_warning_message', '') or None), subtitle_quality_state=quality_state, subtitle_path_original=out_path, subtitle_path_translated=None, subtitle_language_detected=detected_lang)
                                if quality_state == 'failed' and _as_bool(self.config.get('ASR_FAILURE_BLOCKS_EMBED', True)):
                                    self._quarantine_rejected_subtitle(out_path, task_logger)
                                    update_task(task_id, subtitle_warning_message='asr_failed_block_embed')
                                elif should_embed_subtitle:
                                    qc_result = self._run_subtitle_qc(task_id, out_path, task_logger, strict=(quality_state == 'degraded'))
                                    if _qc_result_allows_embed(qc_result, self.config):
                                        embedded_video_path = self._embed_subtitle_in_video(task_id, video_path, out_path, task_logger)
                                        if embedded_video_path:
                                            update_task(task_id, video_path_local=embedded_video_path, subtitle_path_original=out_path, subtitle_path_translated=None, subtitle_language_detected=detected_lang, subtitle_warning_message=None)
                                        else:
                                            update_task(task_id, subtitle_warning_message='subtitle_embed_failed')
                                    else:
                                        reason_text = 'qc_unavailable' if qc_result is None else 'subtitle_qc_rejected'
                                        self._quarantine_rejected_subtitle(out_path, task_logger)
                                        update_task(task_id, subtitle_warning_message=reason_text)
                            else:
                                update_task(task_id, asr_warning_message=(getattr(recognizer, 'last_warning_message', '') or None), subtitle_quality_state='failed')
                                self._mark_subtitle_issue(task_id, 'asr_no_subtitle')
        except TaskCancelledError: raise
        except Exception as e: task_logger.error(f"上传前字幕处理出现异常: {e}")
        return get_task(task_id)

    def _upload_to_target(self, task_id, task_logger, allow_missing_translations=False):
        """上传入口：整条上传链（前置准备 + 双平台投稿）占用 1 个「上传任务」配额。

        配额上限 = 设置 → 运维与安全 → 资源控制 → 最大并发上传数，
        由 UploadSlotLimiter 每次获取前实时重读，改设置即时生效。

        排队等待配额前先把状态置为「准备上传」，让任务列表立刻可见
        （否则点击「开始」后界面长时间毫无反应）；拿到配额真正开始上传后
        由 _do_upload_to_* 置为「上传中」。
        """
        label = f"任务 {str(task_id)[:8]}"
        cancel_check = lambda: is_task_cancelled(task_id)
        acquired = upload_slots.acquire(label, cancel_check=cancel_check, blocking=False)
        if not acquired:
            # 没有空闲配额：先落库为「准备上传 + 排队等待」，界面立刻可见，
            # 且进程重启后能凭这个标记把队列续上（内存里的等待线程重启就没了）。
            try:
                current = get_task(task_id)
                if current and current.get('status') != TASK_STATES['UPLOADING']:
                    update_task(task_id, status=TASK_STATES['READY_FOR_UPLOAD'], upload_progress=QUEUE_WAITING_MARK + '…', silent=True)
                    task_logger.info("任务已加入上传队列：状态置为「准备上传」，等待上传配额后自动开始上传")
            except Exception as exc:
                task_logger.debug(f"标记排队状态失败（忽略）: {exc}")
            upload_slots.acquire(label, cancel_check=cancel_check)
        try:
            # 停止任务时上传调用可能无法立刻中断，交给看门狗在宽限期后强制交还配额
            threading.Thread(
                target=_watch_stopped_upload,
                args=(task_id, threading.get_ident()),
                name=f"upload_watch_{str(task_id)[:8]}",
                daemon=True
            ).start()
            return self._upload_to_target_with_slot(task_id, task_logger, allow_missing_translations)
        finally:
            upload_slots.release()
            # 配额已释放：立刻把队列里下一个任务接上（完成/终止/失败都要接）
            try:
                pump_upload_queue('上传结束释放配额')
            except Exception:
                pass

    def _upload_to_target_with_slot(self, task_id, task_logger, allow_missing_translations=False):
        task = get_task(task_id)
        if not task: return
        if not self._ensure_required_translations_ready(task_id, task, task_logger, allow_missing_translations=allow_missing_translations): return
        if allow_missing_translations:
            task = self._ensure_force_upload_metadata_ready(task_id, task_logger)
            if not task: return
        upload_target = _get_task_upload_target(task)
        pending_platforms = _get_pending_upload_platforms(task, upload_target)
        if not pending_platforms:
            if task.get('status') != TASK_STATES['COMPLETED']: update_task(task_id, status=TASK_STATES['COMPLETED'], error_message=None, upload_progress=None)
            return
        if upload_target == UPLOAD_TARGET_BOTH:
            subtitle_prepared_in_this_round = False
            if UPLOAD_TARGET_ACFUN in pending_platforms:
                self._upload_to_acfun(task_id, task_logger, subtitle_prepared=False)
                subtitle_prepared_in_this_round = True
                task = get_task(task_id)
                if not task or task.get('status') == TASK_STATES['FAILED']: return
            if UPLOAD_TARGET_BILIBILI in pending_platforms: self._upload_to_bilibili(task_id, task_logger, subtitle_prepared=subtitle_prepared_in_this_round)
            return
        if upload_target == UPLOAD_TARGET_BILI_DOUYIN:
            self._upload_to_bili_douyin_parallel(task_id, task_logger, pending_platforms)
            return
        if upload_target == UPLOAD_TARGET_BILIBILI:
            if UPLOAD_TARGET_BILIBILI in pending_platforms: self._upload_to_bilibili(task_id, task_logger)
            return
        if upload_target == UPLOAD_TARGET_DOUYIN:
            if UPLOAD_TARGET_DOUYIN in pending_platforms: self._upload_to_douyin(task_id, task_logger)
            return
        if UPLOAD_TARGET_ACFUN in pending_platforms: self._upload_to_acfun(task_id, task_logger)

    def _ensure_force_upload_metadata_ready(self, task_id, task_logger):
        task = get_task(task_id)
        if not task: return None
        from modules.utils import safe_str
        completed_stages = _get_completed_stages(task, getattr(self, 'config', None))
        def _has_usable_text(current_task):
            return bool(safe_str(current_task.get('video_title_translated') or current_task.get('video_title_original')) or safe_str(current_task.get('description_translated') or current_task.get('description_original')))
        tags = _normalize_tags_list(task.get('tags_generated'))
        preset_effective = is_preset_tags_effective(self.config)
        if (self.config.get('GENERATE_TAGS', True) or preset_effective) and not tags:
            if _has_usable_text(task):
                self._generate_tags(task_id, task_logger)
                task = get_task(task_id) or task
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_GENERATE_TAGS)
            elif preset_effective:
                preset_only = parse_preset_tags(self.config.get('PRESET_TAGS', ''))
                update_task(task_id, tags_generated=json.dumps(preset_only, ensure_ascii=False), silent=True)
                task = get_task(task_id) or task
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_GENERATE_TAGS)
            else:
                update_task(task_id, tags_generated=json.dumps([], ensure_ascii=False), silent=True)
                task = get_task(task_id) or task
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_GENERATE_TAGS)
        if self.config.get('RECOMMEND_PARTITION', False):
            task = get_task(task_id) or task
            upload_target = _get_task_upload_target(task)
            missing_partition_platforms = [platform for platform in _get_upload_platforms_for_target(upload_target) if not _get_task_partition_id(task, platform, prefer_selected=True)]
            if missing_partition_platforms and _has_usable_text(task):
                self._recommend_partition(task_id, task_logger)
                task = get_task(task_id) or task
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_RECOMMEND_PARTITION)
        if self.config.get('CONTENT_MODERATION_ENABLED', False):
            task = get_task(task_id) or task
            if not task.get('moderation_result'):
                self._moderate_content(task_id, task_logger)
                task = get_task(task_id) or task
                if task.get('status') == TASK_STATES['AWAITING_REVIEW']: return None
                completed_stages = _mark_stage_done(task_id, completed_stages, PIPELINE_STAGE_MODERATE_CONTENT)
        return get_task(task_id) or task

    def _upload_to_bilibili(self, task_id, task_logger, subtitle_prepared=False, skip_delete_files=False, parallel_ctx=None):
        """平台上传（并发配额已在 _upload_to_target 统一占用，这里不再重复加锁）。"""
        task = get_task(task_id)
        if not task: return
        try:
            self._do_upload_to_bilibili(task_id, task_logger, subtitle_prepared=subtitle_prepared, skip_delete_files=skip_delete_files, parallel_ctx=parallel_ctx)
        except TaskCancelledError: raise
        except Exception as e:
            if parallel_ctx is not None:
                self._parallel_upload_failure(task_id, task_logger, 'bilibili', parallel_ctx, f"上传异常: {str(e)}")
            else:
                _mark_failed_unless_interrupted(task_id, f"上传异常: {str(e)}")

    def _upload_to_acfun(self, task_id, task_logger, subtitle_prepared=False):
        """平台上传（并发配额已在 _upload_to_target 统一占用，这里不再重复加锁）。"""
        task = get_task(task_id)
        if not task: return
        try:
            self._do_upload_to_acfun(task_id, task_logger, subtitle_prepared=subtitle_prepared)
        except TaskCancelledError: raise
        except Exception as e:
            _mark_failed_unless_interrupted(task_id, f"上传异常: {str(e)}")

    def _upload_to_douyin(self, task_id, task_logger, subtitle_prepared=False, skip_delete_files=False, parallel_ctx=None):
        """抖音平台上传（并发配额已在 _upload_to_target 统一占用，这里不再重复加锁）。"""
        task = get_task(task_id)
        if not task: return
        try:
            self._do_upload_to_douyin(task_id, task_logger, subtitle_prepared=subtitle_prepared, skip_delete_files=skip_delete_files, parallel_ctx=parallel_ctx)
        except TaskCancelledError: raise
        except Exception as e:
            if parallel_ctx is not None:
                self._parallel_upload_failure(task_id, task_logger, 'douyin', parallel_ctx, f"抖音上传异常: {str(e)}")
            else:
                _mark_failed_unless_interrupted(task_id, f"抖音上传异常: {str(e)}")

    def _parallel_upload_failure(self, task_id, task_logger, platform, parallel_ctx, error_message, **kwargs):
        """单平台上传失败的落库守卫。

        并行模式（parallel_ctx 不为 None）：只把失败记入共享结果表，不写终态 status，
        由协调者在两平台都结束后统一判定；同时尊重「用户暂停/停止/让位」的中断语义。
        串行模式：沿用原有 _mark_failed_unless_interrupted 行为。
        """
        if parallel_ctx is not None:
            if is_task_cancelled(task_id) or is_task_pause_requested(task_id) or is_task_preempt_requested(task_id):
                task_logger.info(f"{platform} 并行上传被中断，忽略失败标记: {error_message}")
                parallel_ctx[platform] = {'success': False, 'error': error_message, 'interrupted': True}
                return
            task_logger.warning(f"{platform} 并行上传失败: {error_message}")
            parallel_ctx[platform] = {'success': False, 'error': error_message}
            # 失败原因也写库，方便界面展示；但不动 status
            update_task(task_id, silent=True, **kwargs, error_message=error_message)
        else:
            _mark_failed_unless_interrupted(task_id, error_message, **kwargs)

    def _upload_to_bili_douyin_parallel(self, task_id, task_logger, pending_platforms):
        """bilibili + 抖音 并行上传协调器。

        - 字幕准备只做一次（在两个平台线程启动前），避免重复重编码视频；
        - 两个平台各自写自己的 *_upload_response，不写终态 status、不发通知；
        - 等两者都结束后统一判定终态：任一成功即 COMPLETED（失败平台原因写入 error_message），
          全部失败才 FAILED；被用户中断则跳过判定，交给统一收尾；
        - 文件删除在两平台都完成后统一处理一次。
        """
        task = get_task(task_id)
        if not task: return

        # 共享结果表：线程各自写自己的键，GIL 下 dict 赋值原子，无需额外加锁
        parallel_ctx = {}

        # 先把任务置为上传中（两个平台线程不再各自写 status）
        update_task(task_id, status=TASK_STATES['UPLOADING'], error_message=None, upload_progress='0.0%')

        # 字幕准备只做一次：两平台共用同一个已处理视频
        try:
            self._prepare_subtitle_for_upload(task_id, task_logger)
        except Exception as exc:
            task_logger.warning(f"并行上传前字幕准备异常（继续上传）: {exc}")

        threads = []

        def _run(platform_name, fn):
            try:
                fn()
            except TaskCancelledError:
                parallel_ctx[platform_name] = {'success': False, 'error': '任务已取消', 'interrupted': True}
            except Exception as exc:
                parallel_ctx[platform_name] = {'success': False, 'error': f'上传异常: {exc}'}

        if UPLOAD_TARGET_BILIBILI in pending_platforms:
            t = threading.Thread(
                target=_run,
                args=('bilibili', lambda: self._upload_to_bilibili(
                    task_id, task_logger, subtitle_prepared=True, skip_delete_files=True, parallel_ctx=parallel_ctx)),
                name=f"upl_bili_{str(task_id)[:8]}", daemon=True)
            threads.append(t)
        if UPLOAD_TARGET_DOUYIN in pending_platforms:
            t = threading.Thread(
                target=_run,
                args=('douyin', lambda: self._upload_to_douyin(
                    task_id, task_logger, subtitle_prepared=True, skip_delete_files=True, parallel_ctx=parallel_ctx)),
                name=f"upl_douyin_{str(task_id)[:8]}", daemon=True)
            threads.append(t)

        for t in threads: t.start()
        for t in threads: t.join()

        # 用户中断：交给统一收尾，不写终态
        if is_task_cancelled(task_id) or is_task_pause_requested(task_id) or is_task_preempt_requested(task_id):
            task_logger.info("并行上传被用户中断，跳过终态判定，交给统一收尾")
            return

        # 汇总两平台结果（只统计本次参与的平台）
        success_platforms = [p for p in parallel_ctx if parallel_ctx[p].get('success')]
        failed_infos = [f"{p}: {parallel_ctx[p].get('error')}" for p in parallel_ctx if not parallel_ctx[p].get('success')]

        # upload_id：优先 bilibili 的 bvid，否则抖音的 aweme_id
        upload_id_value = (
            (parallel_ctx.get('bilibili') or {}).get('upload_id')
            or (parallel_ctx.get('douyin') or {}).get('upload_id')
            or None
        )

        if success_platforms:
            error_msg = ("部分平台上传失败（" + "；".join(failed_infos) + "），成功的平台已上线") if failed_infos else None
            update_task(task_id, status=TASK_STATES['COMPLETED'], error_message=error_msg, upload_progress=None, upload_id=upload_id_value)
            task_logger.info(f"并行上传完成：成功 {success_platforms}" + (f"；失败 {failed_infos}" if failed_infos else ""))
            # 文件删除：两平台都结束后统一处理一次（有平台成功才删，与原串行逻辑一致）
            try:
                if self.config.get('DELETE_DOWNLOAD_FILES_AFTER_UPLOAD', False):
                    delete_task_files(task_id)
            except Exception: pass
        else:
            update_task(task_id, status=TASK_STATES['FAILED'], error_message="并行上传全部失败：" + "；".join(failed_infos), upload_progress=None)
            task_logger.error(f"并行上传全部失败：{failed_infos}")

    def _do_upload_to_douyin(self, task_id, task_logger, subtitle_prepared=False, skip_delete_files=False, parallel_ctx=None):
        from modules.douyin_uploader import DouyinUploader, DOUYIN_TITLE_LIMIT, DOUYIN_DESCRIPTION_LIMIT
        task = get_task(task_id)
        if not task: return
        if parallel_ctx is None:
            update_task(task_id, status=TASK_STATES['UPLOADING'], error_message=None)
        video_path = task.get('video_path_local', '') if task else ''
        title = (task.get('video_title_translated', '') or task.get('video_title_original', '')) if task else ''
        description = (task.get('description_translated', '') or task.get('description_original', '')) if task else ''
        if not video_path or not os.path.exists(video_path):
            youtube_url = task.get('youtube_url', '') if task else ''
            if not youtube_url:
                self._parallel_upload_failure(task_id, task_logger, 'douyin', parallel_ctx, "无法获取YouTube URL，无法下载视频")
                return
            try:
                _download_ok = self._download_video_file(task_id, youtube_url, task_logger)
            except TaskDeferredError:
                return
            if not _download_ok:
                return
            task = get_task(task_id)
            video_path = task.get('video_path_local', '') if task else ''
        if parallel_ctx is None:
            update_task(task_id, status=TASK_STATES['UPLOADING'], error_message=None)
        if not subtitle_prepared:
            task = self._prepare_subtitle_for_upload(task_id, task_logger) or task
            video_path = task.get('video_path_local', '') if task else video_path
        tags = resolve_upload_tags(self.config, task.get('tags_generated') if task else None, PLATFORM_DOUYIN, logger_obj=task_logger)
        douyin_cookies_path = resolve_cookie_file_path(path_value=self.config.get('DOUYIN_COOKIES_PATH', 'cookies/douyin_cookies.json'), default_relative_path='cookies/douyin_cookies.json', service_name='Douyin', logger_obj=task_logger, allow_json_txt_fallback=True)
        missing_params = []
        if not video_path or not os.path.exists(video_path): missing_params.append("video_path")
        if not title: missing_params.append("title")
        if missing_params:
            self._parallel_upload_failure(task_id, task_logger, 'douyin', parallel_ctx, f"抖音上传参数不完整，缺少: {', '.join(missing_params)}")
            return
        if not os.path.exists(douyin_cookies_path):
            self._parallel_upload_failure(task_id, task_logger, 'douyin', parallel_ctx, f"抖音 Cookies 文件不存在（{douyin_cookies_path}），请到设置页上传 creator.douyin.com 的 Cookie 文件")
            return
        try:
            uploader = DouyinUploader(cookie_file=douyin_cookies_path, headless=bool(self.config.get('DOUYIN_HEADLESS', True)))
            cancel_event = get_task_cancel_event(task_id)
            success, result = uploader.upload_video(
                video_file_path=video_path,
                title=(title or '')[:DOUYIN_TITLE_LIMIT],
                description=(description or '')[:DOUYIN_DESCRIPTION_LIMIT],
                tags=tags,
                cover_file_path=task.get('cover_path_local', '') if task else '',
                task_id=task_id,
                cancel_event=cancel_event,
                visibility=str(self.config.get('DOUYIN_VISIBILITY', '公开') or '公开'),
            )
            if success:
                response_json = json.dumps(result, ensure_ascii=False)
                if parallel_ctx is not None:
                    # 并行模式：只写自己的 response，终态由协调者统一判定
                    update_task(task_id, douyin_upload_response=response_json, silent=True)
                    parallel_ctx['douyin'] = {'success': True, 'response': response_json, 'upload_id': str((result or {}).get('aweme_id') or '').strip() or None}
                else:
                    update_task(task_id, status=TASK_STATES['COMPLETED'], douyin_upload_response=response_json, upload_id=str((result or {}).get('aweme_id') or '').strip() or None)
                    try:
                        if not skip_delete_files and self.config.get('DELETE_DOWNLOAD_FILES_AFTER_UPLOAD', False) and _get_task_upload_target(task) == UPLOAD_TARGET_DOUYIN: delete_task_files(task_id)
                    except Exception: pass
            else:
                self._parallel_upload_failure(task_id, task_logger, 'douyin', parallel_ctx, f"抖音上传失败: {(result or {}).get('error') or result}")
        except TaskCancelledError: raise
        except Exception as e:
            self._parallel_upload_failure(task_id, task_logger, 'douyin', parallel_ctx, f"抖音上传异常: {str(e)}")

    def _do_upload_to_acfun(self, task_id, task_logger, subtitle_prepared=False):
        from modules.acfun_uploader import AcfunUploader
        task = get_task(task_id)
        if not task: return
        update_task(task_id, status=TASK_STATES['UPLOADING'], error_message=None)
        video_path = task.get('video_path_local', '') if task else ''
        cover_path = task.get('cover_path_local', '') if task else ''
        title = (task.get('video_title_translated', '') or task.get('video_title_original', '')) if task else ''
        description = (task.get('description_translated', '') or task.get('description_original', '')) if task else ''
        partition_id = _get_task_partition_id(task, UPLOAD_TARGET_ACFUN, prefer_selected=True) if task else ''
        fixed_acfun_pid = str(self.config.get('FIXED_PARTITION_ID', '') or '').strip()
        if fixed_acfun_pid: partition_id = fixed_acfun_pid
        if not video_path or not os.path.exists(video_path):
            youtube_url = task.get('youtube_url', '') if task else ''
            if not youtube_url:
                update_task(task_id, status=TASK_STATES['FAILED'], error_message="无法获取YouTube URL，无法下载视频")
                return
            try:
                _download_ok = self._download_video_file(task_id, youtube_url, task_logger)
            except TaskDeferredError:
                # 下载被暂停 / YouTube 限流：状态已由 _download_video_file 写好（退回等待队列），
                # 这里直接结束上传流程，不能继续往下走「缺少 video_path」的失败分支。
                return
            if not _download_ok:
                # 下载失败时状态与真实原因已由 _download_video_file 写入，这里直接结束，
                # 避免被后面的「上传参数不完整，缺少 video_path」覆盖掉真正的原因。
                return
            task = get_task(task_id)
            video_path = task.get('video_path_local', '') if task else ''
            cover_path = task.get('cover_path_local', '') if task else ''
        cover_path = self._ensure_upload_cover(task_id, task, task_logger)
        if not subtitle_prepared:
            task = self._prepare_subtitle_for_upload(task_id, task_logger) or task
            video_path = task.get('video_path_local', '') if task else video_path
        update_task(task_id, status=TASK_STATES['UPLOADING'], error_message=None)
        tags = resolve_upload_tags(self.config, task.get('tags_generated') if task else None, PLATFORM_ACFUN, logger_obj=task_logger)
        metadata_path = task.get('metadata_json_path_local', '') if task else ''
        original_url = ''
        original_uploader = ''
        original_upload_date = ''
        if metadata_path and os.path.exists(metadata_path):
            try:
                with open(metadata_path, 'r', encoding='utf-8') as f:
                    metadata = json.load(f)
                    original_url = metadata.get('webpage_url', '')
                    original_uploader = metadata.get('uploader', '')
                    original_upload_date = metadata.get('upload_date', '')
            except Exception: pass
        if self.config.get('YOUTUBE_UPLOADER_AS_FIRST_TAG', False):
            from modules.utils import safe_str
            uploader_tag = safe_str(original_uploader).strip()
            if uploader_tag:
                normalized_uploader = uploader_tag.lower()
                cleaned_tags = [safe_str(tag).strip() for tag in tags if safe_str(tag).strip() and safe_str(tag).strip().lower() != normalized_uploader]
                upload_tags = [uploader_tag] + cleaned_tags
                tags = upload_tags[:6]
                try:
                    persist_base = resolve_upload_tags(self.config, task.get('tags_generated') if task else None, PLATFORM_BILIBILI)
                    persisted_tags = [uploader_tag] + [safe_str(tag).strip() for tag in persist_base if safe_str(tag).strip() and safe_str(tag).strip().lower() != normalized_uploader]
                    update_task(task_id, tags_generated=json.dumps(persisted_tags[:BILIBILI_TAG_LIMIT], ensure_ascii=False))
                except Exception: pass
        acfun_cookies_path = resolve_cookie_file_path(path_value=self.config.get('ACFUN_COOKIES_PATH', 'cookies/ac_cookies.json'), default_relative_path='cookies/ac_cookies.json', service_name='AcFun', logger_obj=task_logger, allow_json_txt_fallback=True)
        cover_mode = self.config.get('COVER_PROCESSING_MODE', 'crop')
        missing_params = []
        if not video_path or not os.path.exists(video_path): missing_params.append("video_path")
        if not cover_path or not os.path.isfile(cover_path): missing_params.append("cover_path")
        if not title: missing_params.append("title")
        if not partition_id: missing_params.append("partition_id")
        if missing_params:
            update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"上传参数不完整，缺少: {', '.join(missing_params)}")
            return
        if os.path.exists(acfun_cookies_path):
            is_valid, error_msg = validate_cookies(acfun_cookies_path, "AcFun")
            if not is_valid:
                update_task(task_id, status=TASK_STATES['FAILED'], error_message=f"AcFun Cookies无效，请重新登录: {error_msg}")
                return
        try:
            uploader = AcfunUploader(cookie_file=acfun_cookies_path)
            cancel_event = get_task_cancel_event(task_id)
            success, result = uploader.upload_video(video_file_path=video_path, cover_file_path=cover_path, title=title, description=description, tags=tags, partition_id=partition_id, original_url=original_url, original_uploader=original_uploader, original_upload_date=original_upload_date, upload_append_repost_notice=bool(self.config.get('UPLOAD_APPEND_REPOST_NOTICE', True)), task_id=task_id, cover_mode=cover_mode, cancel_event=cancel_event)
            if success:
                update_task(task_id, status=TASK_STATES['COMPLETED'], acfun_upload_response=json.dumps(result, ensure_ascii=False), upload_id=str((result or {}).get('ac_number') or '').strip() or None)
                try:
                    if self.config.get('DELETE_DOWNLOAD_FILES_AFTER_UPLOAD', False) and _get_task_upload_target(task) == UPLOAD_TARGET_ACFUN: delete_task_files(task_id)
                except Exception: pass
            else:
                _mark_failed_unless_interrupted(task_id, f"上传失败: {result}")
        except TaskCancelledError: raise
        except Exception as e:
            _mark_failed_unless_interrupted(task_id, f"上传异常: {str(e)}")

    def _do_upload_to_bilibili(self, task_id, task_logger, subtitle_prepared=False, skip_delete_files=False, parallel_ctx=None):
        from modules.bilibili_uploader import BilibiliUploader
        task = get_task(task_id)
        if not task: return
        if parallel_ctx is None:
            update_task(task_id, status=TASK_STATES['UPLOADING'], upload_progress='0.0%', error_message=None)
        video_path = task.get('video_path_local', '') if task else ''
        cover_path = task.get('cover_path_local', '') if task else ''
        title = (task.get('video_title_translated', '') or task.get('video_title_original', '')) if task else ''
        description = (task.get('description_translated', '') or task.get('description_original', '')) if task else ''
        upload_target = _get_task_upload_target(task)
        effective_limits = _get_effective_metadata_limits(upload_target)
        partition_id = ''
        if not video_path or not os.path.exists(video_path):
            youtube_url = task.get('youtube_url', '') if task else ''
            if not youtube_url:
                self._parallel_upload_failure(task_id, task_logger, 'bilibili', parallel_ctx, "无法获取YouTube URL，无法下载视频", upload_progress=None)
                return
            try:
                _download_ok = self._download_video_file(task_id, youtube_url, task_logger)
            except TaskDeferredError:
                # 下载被暂停 / YouTube 限流：状态已由 _download_video_file 写好（退回等待队列），
                # 这里直接结束上传流程，不能继续往下走「缺少 video_path」的失败分支。
                return
            if not _download_ok:
                # 下载失败时状态与真实原因已由 _download_video_file 写入，这里直接结束，
                # 避免被后面的「上传参数不完整，缺少 video_path」覆盖掉真正的原因。
                return
            task = get_task(task_id)
            video_path = task.get('video_path_local', '') if task else ''
            cover_path = task.get('cover_path_local', '') if task else ''
        cover_path = self._ensure_upload_cover(task_id, task, task_logger)
        if not subtitle_prepared:
            task = self._prepare_subtitle_for_upload(task_id, task_logger) or task
            video_path = task.get('video_path_local', '') if task else video_path
        if parallel_ctx is None:
            update_task(task_id, status=TASK_STATES['UPLOADING'], upload_progress='0.0%', error_message=None)
        tags = resolve_upload_tags(self.config, task.get('tags_generated') if task else None, PLATFORM_BILIBILI, logger_obj=task_logger)
        metadata_path = task.get('metadata_json_path_local', '') if task else ''
        original_url = task.get('youtube_url', '') if task else ''
        original_uploader = ''
        original_upload_date = ''
        if metadata_path and os.path.exists(metadata_path):
            try:
                with open(metadata_path, 'r', encoding='utf-8') as f:
                    metadata = json.load(f)
                    original_url = metadata.get('webpage_url', original_url)
                    original_uploader = metadata.get('uploader', '')
                    original_upload_date = metadata.get('upload_date', '')
            except Exception: pass
        try:
            from modules.bilibili_uploader import format_bilibili_description
            description = format_bilibili_description(base_desc=description, original_url=original_url, original_uploader=original_uploader, original_upload_date=original_upload_date, append_repost_notice=bool(self.config.get('UPLOAD_APPEND_REPOST_NOTICE', True)), max_len=effective_limits['description_limit'])
        except Exception: pass
        if self.config.get('YOUTUBE_UPLOADER_AS_FIRST_TAG', False):
            from modules.utils import safe_str
            uploader_tag = safe_str(original_uploader).strip()
            if uploader_tag:
                normalized_uploader = uploader_tag.lower()
                cleaned_tags = [safe_str(tag).strip() for tag in tags if safe_str(tag).strip() and safe_str(tag).strip().lower() != normalized_uploader]
                tags = [uploader_tag] + cleaned_tags
                if len(tags) > 12: tags = tags[:12]
                try: update_task(task_id, tags_generated=json.dumps(tags, ensure_ascii=False))
                except Exception: pass
        bilibili_cookies_path = resolve_cookie_file_path(path_value=self.config.get('BILIBILI_COOKIES_PATH', 'cookies/bili_cookies.json'), default_relative_path='cookies/bili_cookies.json', service_name='Bilibili', logger_obj=task_logger, allow_json_txt_fallback=False)
        task_partition_id = _get_task_partition_id(task, UPLOAD_TARGET_BILIBILI, prefer_selected=True) if task else ''
        fixed_bili_pid = str(self.config.get('FIXED_PARTITION_ID_BILIBILI', '') or '').strip()
        partition_id = fixed_bili_pid or task_partition_id
        try:
            from .bilibili_zones import collect_valid_tids
            valid_tids = collect_valid_tids()
            if partition_id and str(partition_id) not in valid_tids: partition_id = ''
            if not partition_id and task_partition_id and str(task_partition_id) in valid_tids: partition_id = str(task_partition_id)
        except Exception: pass
        missing_params = []
        if not video_path or not os.path.exists(video_path): missing_params.append("video_path")
        if not cover_path or not os.path.isfile(cover_path): missing_params.append("cover_path")
        if not title: missing_params.append("title")
        if not partition_id: missing_params.append("partition_id")
        if not bilibili_cookies_path: missing_params.append("BILIBILI_COOKIES_PATH")
        if missing_params:
            self._parallel_upload_failure(task_id, task_logger, 'bilibili', parallel_ctx, f"上传参数不完整，缺少: {', '.join(missing_params)}", upload_progress=None)
            return
        if not os.path.exists(bilibili_cookies_path):
            self._parallel_upload_failure(task_id, task_logger, 'bilibili', parallel_ctx, f"Bilibili Cookies文件不存在: {bilibili_cookies_path}", upload_progress=None)
            return
        is_valid, error_msg = validate_cookies(bilibili_cookies_path, "Bilibili")
        if not is_valid:
            self._parallel_upload_failure(task_id, task_logger, 'bilibili', parallel_ctx, f"Bilibili Cookies无效: {error_msg}", upload_progress=None)
            return
        try:
            uploader = BilibiliUploader(cookie_file=bilibili_cookies_path)
            last_progress_text = '0.0%'
            try:
                upload_total_bytes = os.path.getsize(video_path)
            except OSError:
                upload_total_bytes = None
            # B站 SDK 只回报百分比，用「百分比增量 × 文件大小 ÷ 耗时」估算上传速度
            upload_speed = SpeedEstimator(total_bytes=upload_total_bytes)

            def _on_progress(progress_text):
                if is_task_cancelled(task_id):
                    return  # 任务已停止：僵尸上传的进度不再刷到界面上
                nonlocal last_progress_text
                text = str(progress_text or '').strip()
                if not text: return
                match = re.search(r'(\d+(?:\.\d+)?)\s*%', text)
                if match:
                    percent = float(match.group(1))
                    normalized_text = f"{max(0.0, min(100.0, percent)):.1f}%"
                else:
                    try:
                        numeric = float(text)
                        if 0.0 <= numeric <= 1.0: numeric *= 100.0
                        normalized_text = f"{max(0.0, min(100.0, numeric)):.1f}%"
                    except Exception: return
                if normalized_text == last_progress_text: return
                last_progress_text = normalized_text
                speed_bps = upload_speed.record_percent(float(normalized_text.rstrip('%')))
                update_task(task_id, upload_progress=normalized_text, progress_speed=speed_bps, silent=True)
            success, result = uploader.upload_video(video_file_path=video_path, cover_file_path=cover_path, title=title, description=description, tags=tags, partition_id=partition_id, youtube_url=original_url, task_id=task_id, progress_callback=_on_progress, title_limit=effective_limits['title_limit'], description_limit=effective_limits['description_limit'])
            if success:
                if is_task_cancelled(task_id):
                    task_logger.warning("任务已被停止，但平台侧上传已完成：保持停止状态，不再标记为已完成")
                    return
                response_json = json.dumps(result, ensure_ascii=False)
                upload_id_value = str((result or {}).get('bvid') or '').strip() or None
                if parallel_ctx is not None:
                    # 并行模式：只写自己的 response（不写终态 status / upload_progress）
                    update_task(task_id, bilibili_upload_response=response_json, silent=True)
                    parallel_ctx['bilibili'] = {'success': True, 'response': response_json, 'upload_id': upload_id_value}
                else:
                    update_task(task_id, status=TASK_STATES['COMPLETED'], bilibili_upload_response=response_json, upload_progress=None, upload_id=upload_id_value)
                    try:
                        if not skip_delete_files and self.config.get('DELETE_DOWNLOAD_FILES_AFTER_UPLOAD', False) and _get_task_upload_target(task) != UPLOAD_TARGET_ACFUN: delete_task_files(task_id)
                    except Exception: pass
                # 加入合集与终态无关，两种模式都执行
                self._maybe_add_to_bilibili_season(task_id, result, task_logger)
            else:
                self._parallel_upload_failure(task_id, task_logger, 'bilibili', parallel_ctx, f"上传失败: {result}", upload_progress=None)
        except TaskCancelledError: raise
        except Exception as e:
            self._parallel_upload_failure(task_id, task_logger, 'bilibili', parallel_ctx, f"上传异常: {str(e)}", upload_progress=None)

    def _maybe_add_to_bilibili_season(self, task_id, upload_result, task_logger):
        """B 站上传成功后，按任务来源（source_name）自动加入/创建同名合集。

        - 合集开关关闭或任务没有来源信息时跳过；
        - 后台线程执行，失败只记日志，不影响任务已完成状态。
        """
        try:
            if not self.config.get('BILIBILI_SEASON_ENABLED', True):
                return
            task = get_task(task_id) or {}
            season_title = (task.get('source_name') or '').strip()
            if not season_title:
                return
            if not isinstance(upload_result, dict):
                return
            aid = upload_result.get('aid')
            bvid = upload_result.get('bvid')
            if not aid and not bvid:
                return
            ep_title = task.get('video_title_translated') or task.get('video_title_original') or ''

            def _work():
                try:
                    from modules.bilibili_season import add_video_to_season_by_title
                    cookie_file = resolve_cookie_file_path(
                        path_value=self.config.get('BILIBILI_COOKIES_PATH', 'cookies/bili_cookies.json'),
                        default_relative_path='cookies/bili_cookies.json',
                        service_name='Bilibili',
                        logger_obj=task_logger,
                    )
                    ok, reason = add_video_to_season_by_title(
                        season_title=season_title,
                        aid=aid if isinstance(aid, int) else None,
                        bvid=bvid,
                        ep_title=ep_title,
                        cookie_file=cookie_file,
                    )
                    if ok:
                        task_logger.info(f"已加入 B 站合集「{season_title}」{f'（{reason}）' if reason else ''}")
                    else:
                        task_logger.warning(f"加入 B 站合集「{season_title}」失败: {reason}")
                except Exception as exc:
                    task_logger.warning(f"加入 B 站合集「{season_title}」异常: {exc}")

            import threading as _threading
            _threading.Thread(target=_work, daemon=True, name=f"season-{str(task_id)[:8]}").start()
        except Exception as exc:
            task_logger.warning(f"合集挂接流程异常（不影响任务状态）: {exc}")

def start_task(task_id, config=None):
    clear_task_cancel(task_id)
    clear_task_pause(task_id)
    # 用户手动启动时也清掉可能残留的并发让位标记，避免后续真实失败被当成「让位」
    clear_task_preempt(task_id)
    task = get_task(task_id)
    if not task: return False
    allowed_states = [
        TASK_STATES['PENDING'], TASK_STATES['AWAITING_REVIEW'],
        TASK_STATES['FAILED'], TASK_STATES['PAUSED'],
    ]
    if task['status'] not in allowed_states:
        # 「准备上传」里只有并发让位（preempted=1）的任务能从断点继续处理；
        # 其余任务是上传队列，不应该被「继续」按钮重新跑一遍流程。
        if (task['status'] == TASK_STATES['READY_FOR_UPLOAD']
                and int(task.get('preempted') or 0) == 1):
            pass
        else:
            return False
    # 用户手动点「开始/继续」= 明确想马上处理：打插队标记，等空位时排在
    # 普通 pending 任务前面（扫描器按 queue_priority 排序）。
    try:
        update_task(task_id, queue_priority=1, silent=True)
    except Exception:
        pass
    if not config:
        try:
            from flask import current_app
            if 'Y2A_SETTINGS' in current_app.config: config = current_app.config['Y2A_SETTINGS']
        except (ImportError, RuntimeError): config = {}
    # 已经下载完、只差上传的任务：直接进上传队列。不能让它去抢下载并发配额，
    # 更不能让 process_task 从头再跑一遍下载/翻译。
    if task['status'] != TASK_STATES['READY_FOR_UPLOAD'] and task_can_enter_upload_queue(task, config):
        update_task(
            task_id,
            status=TASK_STATES['READY_FOR_UPLOAD'],
            upload_progress=QUEUE_WAITING_MARK,
            preempted=0,
            queue_priority=1,
            queue_position=None,
            error_message=None,
            suppress_notification=True,
            silent=True,
        )
        try:
            pump_upload_queue(reason='点击开始时转上传队列')
        except Exception:
            pass
        logger.info(f"任务 {task_id} 已下载完成，直接转入上传队列（不占用下载并发配额）")
        return True
    processor = get_global_task_processor(config)
    job_id = processor.schedule_task(task_id)
    if job_id == TASK_WAITING_FOR_SLOT:
        # 并发已满：不丢请求，也不无限重试。把任务放回「等待处理」队首，
        # 空出配额后由扫描器优先启动；暂停任务点「继续」后也能立刻看到反馈。
        # 例外：已下载完成、只差上传的任务和下载并发无关，直接回上传队列，
        # 否则会显示「等待处理」却永远等不到上传。
        upload_only = task['status'] == TASK_STATES['READY_FOR_UPLOAD'] or task_can_enter_upload_queue(task, config)
        if upload_only:
            already_queued = task['status'] == TASK_STATES['READY_FOR_UPLOAD']
            update_task(
                task_id,
                status=TASK_STATES['READY_FOR_UPLOAD'],
                upload_progress=(f"{QUEUE_PREEMPT_MARK}（等待上传配额）…" if already_queued else QUEUE_WAITING_MARK),
                preempted=1 if already_queued else 0,
                queue_priority=2 if already_queued else 1,
                queue_position=None,
                error_message=None,
                suppress_notification=True,
                silent=True,
            )
            # 用户手动点「继续」：排到所有让位任务的最前面（第 1 位）
            try:
                _refresh_queue_positions()
            except Exception:
                pass
            try:
                pump_upload_queue(reason='点击开始时转上传队列')
            except Exception:
                pass
            logger.info(f"任务 {task_id} 已下载完成，转入上传队列（不受下载并发限制）")
        else:
            update_task(
                task_id,
                status=TASK_STATES['PENDING'],
                upload_progress='排队等待并发配额…',
                error_message=None,
                queue_priority=1,
                queue_position=None,
                suppress_notification=True,
                silent=True,
            )
            logger.info(f"任务 {task_id} 已排到等待处理队首，等并发空位后自动继续")
        return True
    return job_id is not None

def force_upload_task(task_id, config=None):
    clear_task_cancel(task_id)
    # 每天第一次上传前：自动激活失败任务（当天只做一次；内部记账可防止重试链路递归）
    try:
        activate_failed_tasks_for_today_once(config)
    except Exception:
        pass
    task = get_task(task_id)
    if not task: return False
    allowed_states = [TASK_STATES['AWAITING_REVIEW'], TASK_STATES['COMPLETED'], TASK_STATES['PENDING'], TASK_STATES['READY_FOR_UPLOAD'], TASK_STATES['FAILED']]
    if task['status'] not in allowed_states: return False
    # 没有成品视频就没有可上传的东西，别把任务塞进上传队列
    if not task_has_downloaded_video(task): return False
    if not config:
        try:
            from flask import current_app
            if 'Y2A_SETTINGS' in current_app.config: config = current_app.config['Y2A_SETTINGS']
        except (ImportError, RuntimeError): config = {}
    processor = get_global_task_processor(config)
    task_logger = setup_task_logger(task_id)
    try:
        _raise_if_cancelled(task_id, task_logger)
        processor._upload_to_target(task_id, task_logger, allow_missing_translations=True)
        try:
            import threading, time
            def delayed_check():
                time.sleep(1)
                processor._check_and_start_next_pending_task()
            threading.Thread(target=delayed_check, daemon=True).start()
        except Exception: pass
        return True
    except TaskCancelledError:
        return False
    except Exception as e:
        _mark_failed_unless_interrupted(task_id, f"强制上传失败: {str(e)}")
        return False

_global_task_processor = None

def get_global_task_processor(config=None):
    global _global_task_processor
    if _global_task_processor is None: _global_task_processor = TaskProcessor(config)
    elif config: _global_task_processor.refresh_config(config)
    return _global_task_processor

def shutdown_global_task_processor():
    global _global_task_processor
    if _global_task_processor:
        _global_task_processor.shutdown()
        _global_task_processor = None

init_db()