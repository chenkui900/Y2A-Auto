#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""抖音创作者中心上传器（Playwright 浏览器自动化）。

抖音没有公开的个人投稿 API，只能通过自动化创作者中心（creator.douyin.com）
完成上传。登录态由 Cookie 文件提供（设置页上传 cookies/douyin_cookies.json），
支持两种文件格式：
  1. Cookie 数组：[{"name": ..., "value": ..., "domain": ".douyin.com", ...}, ...]
  2. Playwright storage_state 导出：{"cookies": [...], "origins": [...]}

注意事项：
- 抖音创作者中心页面结构随版本变动，选择器均做了多候选回退；
  失败时保存整页截图到任务目录，便于排查。
- 标签以话题（#tag）形式写入简介编辑器：逐个输入触发下拉联想后回车选中，
  未弹出联想时降级为纯文本追加。
"""

import os
import json
import time
import logging
import threading
from logging.handlers import RotatingFileHandler

DOUYIN_TITLE_LIMIT = 55
DOUYIN_DESCRIPTION_LIMIT = 1000
DOUYIN_TAG_LIMIT = 5

_CREATOR_URL = 'https://creator.douyin.com/creator-micro/content/upload'
_LOGIN_HINT_URL_FRAGMENT = 'login'
_DOUMAIN_KEY = 'douyin'


def setup_task_logger(task_id):
    log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'logs')
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f'task_{task_id}.log')
    logger = logging.getLogger(f'douyin_uploader_{task_id}')
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        file_handler = RotatingFileHandler(log_file, maxBytes=52428800, backupCount=20, encoding='utf-8')
        file_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        file_handler.setLevel(logging.INFO)
        logger.addHandler(file_handler)
        logger.propagate = False
    return logger


def _short_sleep(seconds, cancel_event=None, logger_obj=None):
    """分片 sleep：等待期间响应取消。返回 False 表示已取消。"""
    end_at = time.time() + max(0.0, seconds)
    while time.time() < end_at:
        if cancel_event is not None and cancel_event.is_set():
            return False
        time.sleep(min(0.5, max(0.05, end_at - time.time())))
    return True


def load_douyin_cookies(cookie_file_path, logger_obj=None):
    """读取并规范化抖音 Cookie 文件，返回可直接交给 Playwright add_cookies 的列表。"""
    log = logger_obj or logging.getLogger(__name__)
    with open(cookie_file_path, 'r', encoding='utf-8') as f:
        raw = json.load(f)
    if isinstance(raw, dict):
        raw = raw.get('cookies') or []
    if not isinstance(raw, list):
        raise ValueError('抖音 Cookie 文件格式不正确：应为 Cookie 数组或 storage_state JSON')
    normalized = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()
        value = str(item.get('value') or '')
        domain = str(item.get('domain') or '').strip()
        if not name or ('douyin' not in domain and 'douyin' not in str(item.get('url') or '')):
            continue
        cookie = {'name': name, 'value': value, 'path': str(item.get('path') or '/') or '/'}
        if domain:
            cookie['domain'] = domain
        elif item.get('url'):
            cookie['url'] = str(item['url'])
        else:
            cookie['domain'] = '.douyin.com'
        if item.get('expires') in (0, -1) or item.get('expirationDate') in (0, -1):
            cookie['expires'] = -1
        elif item.get('expires'):
            cookie['expires'] = int(item['expires'])
        elif item.get('expirationDate'):
            cookie['expires'] = int(item['expirationDate'])
        if item.get('secure') is not None:
            cookie['secure'] = bool(item['secure'])
        if item.get('httpOnly') is not None:
            cookie['httpOnly'] = bool(item['httpOnly'])
        normalized.append(cookie)
    if not normalized:
        raise ValueError('抖音 Cookie 文件中未找到 douyin.com 域的 Cookie')
    log.info(f"抖音 Cookie 加载完成：{len(normalized)} 条")
    return normalized


def _first_visible(page, selectors, timeout_ms=3000):
    """按顺序尝试多个选择器，返回第一个可见的 Locator；找不到返回 None。"""
    from playwright.sync_api import TimeoutError as PWTimeoutError
    for selector in selectors:
        try:
            loc = page.locator(selector).first
            loc.wait_for(state='visible', timeout=timeout_ms)
            return loc
        except (PWTimeoutError, Exception):
            continue
    return None


class DouyinUploader:
    """通过 Playwright 自动化抖音创作者中心投稿。"""

    def __init__(self, cookie_file=None, headless=True):
        self.cookie_file = cookie_file
        self.headless = bool(headless)

    def _check_cancel(self, cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt('任务已取消')

    def _save_debug_screenshot(self, page, task_id, stage):
        try:
            shot_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'downloads', str(task_id))
            os.makedirs(shot_dir, exist_ok=True)
            shot_path = os.path.join(shot_dir, f'douyin_debug_{stage}_{int(time.time())}.png')
            page.screenshot(path=shot_path, full_page=False)
            return shot_path
        except Exception:
            return None

    def upload_video(self, video_file_path, title, description='', tags=None,
                     cover_file_path=None, task_id='', cancel_event=None,
                     visibility='公开', headless=None):
        """发布视频到抖音。返回 (success: bool, result: dict)。"""
        logger = setup_task_logger(task_id or 'douyin')
        tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        tags = tags[:DOUYIN_TAG_LIMIT]
        result = {'platform': 'douyin'}

        from playwright.sync_api import sync_playwright

        if headless is None:
            headless = self.headless
        cookies = load_douyin_cookies(self.cookie_file, logger)

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=headless,
                    args=['--disable-blink-features=AutomationControlled', '--no-sandbox'],
                )
                context = None
                page = None
                try:
                    context = browser.new_context(
                        viewport={'width': 1440, 'height': 900},
                        user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
                        locale='zh-CN',
                    )
                    context.add_cookies(cookies)
                    page = context.new_page()
                    self._check_cancel(cancel_event)

                    logger.info(f'打开抖音创作者中心: {_CREATOR_URL}')
                    page.goto(_CREATOR_URL, wait_until='domcontentloaded', timeout=60000)
                    _short_sleep(3, cancel_event, logger)
                    self._check_cancel(cancel_event)

                    # 登录态检查：未登录会被重定向到登录页或出现扫码组件
                    current_url = page.url or ''
                    login_surface = page.locator('text=扫码登录').first
                    if _LOGIN_HINT_URL_FRAGMENT in current_url or login_surface.is_visible():
                        shot = self._save_debug_screenshot(page, task_id, 'login_required')
                        result['error'] = '抖音 Cookies 无效或已过期，请到设置页重新导入 creator.douyin.com 的 Cookie'
                        if shot:
                            result['screenshot'] = shot
                        logger.error(result['error'])
                        return False, result

                    # 选择视频文件开始上传
                    file_input = _first_visible(page, [
                        'input[type="file"]',
                        'input[accept*="video"]',
                    ], timeout_ms=15000)
                    if not file_input:
                        shot = self._save_debug_screenshot(page, task_id, 'file_input_missing')
                        result['error'] = '未找到抖音上传文件入口（页面结构可能已变化）'
                        if shot:
                            result['screenshot'] = shot
                        logger.error(result['error'])
                        return False, result
                    file_input.set_input_files(video_file_path)
                    logger.info(f'已提交视频文件: {video_file_path}')

                    # 等待上传完成：出现「重新上传」或「上传完成」文案
                    upload_done_selectors = [
                        'text=重新上传',
                        'text=上传完成',
                        'text=上传成功',
                    ]
                    deadline = time.time() + 3600
                    done = False
                    last_logged_percent = -1
                    while time.time() < deadline:
                        self._check_cancel(cancel_event)
                        for sel in upload_done_selectors:
                            try:
                                if page.locator(sel).first.is_visible():
                                    done = True
                                    break
                            except Exception:
                                pass
                        if done:
                            break
                        try:
                            percent_el = page.locator('text=/\\d+%\\s*$|\\d+%/').first
                            if percent_el.count() > 0:
                                txt = (percent_el.inner_text(timeout=1000) or '').strip()
                                digits = ''.join(ch for ch in txt if ch.isdigit())
                                if digits:
                                    percent = int(digits[:4])
                                    if percent != last_logged_percent and percent % 20 == 0:
                                        logger.info(f'抖音上传进度: {percent}%')
                                        last_logged_percent = percent
                        except Exception:
                            pass
                        if not _short_sleep(3, cancel_event, logger):
                            raise KeyboardInterrupt('任务已取消')
                    if not done:
                        shot = self._save_debug_screenshot(page, task_id, 'upload_timeout')
                        result['error'] = '抖音视频上传等待超时（超过 1 小时未完成）'
                        if shot:
                            result['screenshot'] = shot
                        logger.error(result['error'])
                        return False, result
                    logger.info('抖音视频文件上传完成')
                    _short_sleep(2, cancel_event, logger)
                    self._check_cancel(cancel_event)

                    # 填写标题（抖音标题为单独输入框）
                    title_input = _first_visible(page, [
                        'input[placeholder*="标题"]',
                        '#title',
                        'input[name="title"]',
                    ], timeout_ms=8000)
                    if title_input:
                        title_input.fill(title[:DOUYIN_TITLE_LIMIT])
                        logger.info('已填写标题')
                    else:
                        logger.warning('未找到标题输入框，标题将并入简介')
                        description = f'{title}\n{description or ""}'.strip()
                    self._check_cancel(cancel_event)

                    # 填写简介（contenteditable 编辑器），逐个写入话题标签
                    desc_editor = _first_visible(page, [
                        'div[contenteditable="true"]',
                        '.editor-kit-editor [contenteditable="true"]',
                    ], timeout_ms=8000)
                    base_desc = (description or '')[:DOUYIN_DESCRIPTION_LIMIT]
                    if desc_editor:
                        desc_editor.click()
                        page.keyboard.type(base_desc, delay=15)
                        self._check_cancel(cancel_event)
                        _short_sleep(1, cancel_event, logger)
                        for tag in tags:
                            self._check_cancel(cancel_event)
                            try:
                                page.keyboard.type('#' + tag, delay=15)
                                _short_sleep(1.2, cancel_event, logger)
                                # 抖音会弹出话题联想下拉，回车选中第一个候选
                                suggestion = _first_visible(page, [
                                    '.suggest-item-container',
                                    '[class*="suggest"] [class*="item"]',
                                ], timeout_ms=2500)
                                if suggestion:
                                    suggestion.click()
                                else:
                                    page.keyboard.press('Space')
                                _short_sleep(0.5, cancel_event, logger)
                            except Exception as tag_err:
                                logger.warning(f'标签 {tag} 写入失败（跳过）: {tag_err}')
                        logger.info(f'已填写简介与 {len(tags)} 个话题标签')
                    else:
                        logger.warning('未找到简介编辑器，简介将并入标题')
                    self._check_cancel(cancel_event)

                    # 可见范围（默认公开；私密用于先占位后人工确认）
                    if visibility and visibility != '公开':
                        try:
                            vis_option = page.locator(f'text={visibility}').first
                            if vis_option.is_visible():
                                vis_option.click()
                        except Exception:
                            logger.warning(f'设置可见范围 {visibility} 失败（保持默认公开）')

                    # 自定义封面（可选）：抖音默认自动取帧，失败不影响发布
                    if cover_file_path and os.path.isfile(cover_file_path):
                        logger.info('提示：抖音暂不强制自定义封面，使用平台自动封面')

                    # 关闭可能遮挡发布按钮的提示弹窗（如「我知道了」）
                    try:
                        popup_btn = _first_visible(page, [
                            'button:has-text("我知道了")',
                            'text=我知道了',
                        ], timeout_ms=1500)
                        if popup_btn:
                            popup_btn.click()
                            logger.info('已关闭提示弹窗')
                    except Exception:
                        pass

                    # 等待平台内容检测完成（「检测中」消失）：
                    # 检测未完成时点击发布会被抖音静默忽略，页面直接重置
                    logger.info('等待平台视频检测完成...')
                    detect_deadline = time.time() + 180
                    detect_timeout = True
                    while time.time() < detect_deadline:
                        self._check_cancel(cancel_event)
                        try:
                            det = page.locator('text=检测中').first
                            if not det.is_visible():
                                detect_timeout = False
                                break
                        except Exception:
                            detect_timeout = False
                            break
                        if not _short_sleep(3, cancel_event, logger):
                            raise KeyboardInterrupt('任务已取消')
                    if detect_timeout:
                        logger.warning('等待检测超时（180秒），仍尝试发布')

                    # 校验检测结果：被判定搬运/重复等内容检测失败时，抖音会静默拦截发布
                    try:
                        fail_tip = page.locator('text=检测失败').first
                        if fail_tip.is_visible():
                            shot = self._save_debug_screenshot(page, task_id, 'detect_failed')
                            result['error'] = '平台作品检测失败（可能被判定为搬运/重复内容），抖音禁止发布该视频'
                            if shot:
                                result['screenshot'] = shot
                            logger.error(result['error'])
                            return False, result
                    except Exception:
                        pass

                    # 点击发布
                    publish_btn = _first_visible(page, [
                        'button:has-text("发布"):not(:has-text("定时")):not(:has-text("草稿"))',
                        'button.publish-btn',
                        'text=发布',
                    ], timeout_ms=8000)
                    if not publish_btn:
                        shot = self._save_debug_screenshot(page, task_id, 'publish_button_missing')
                        result['error'] = '未找到「发布」按钮（页面结构可能已变化）'
                        if shot:
                            result['screenshot'] = shot
                        logger.error(result['error'])
                        return False, result
                    try:
                        publish_btn.click(timeout=5000)
                    except Exception as click_err:
                        logger.warning(f'常规点击发布失败，尝试强制点击: {click_err}')
                        try:
                            publish_btn.evaluate('el => el.click()')
                        except Exception:
                            pass
                    logger.info('已点击发布按钮')

                    # 点击后快速校验：若页面立即重置回空上传页（出现「点击上传」），
                    # 说明发布被前端拦截，用 JS 找可见的发布按钮再触发一次
                    _short_sleep(1.5, cancel_event, logger)
                    try:
                        page_reset = page.locator('text=点击上传').first.is_visible()
                    except Exception:
                        page_reset = False
                    if page_reset:
                        logger.warning('点击发布后页面被重置回上传页，尝试 JS 触发发布')
                        try:
                            page.evaluate('''() => {
                                const btns = [...document.querySelectorAll('button')];
                                const b = btns.find(x => {
                                    const t = (x.innerText || '').trim();
                                    return x.offsetParent !== null && (t === '作品发布' ||
                                        (t.includes('发布') && !t.includes('定时') && !t.includes('草稿') && !t.includes('视频') && !t.includes('图文')));
                                });
                                if (b) b.click();
                            }''')
                        except Exception as js_err:
                            logger.warning(f'JS 触发发布失败: {js_err}')

                    # 等待发布成功提示或跳转到内容管理页
                    success_selectors = [
                        'text=发布成功',
                        'text=作品发布成功',
                    ]
                    deadline = time.time() + 120
                    published = False
                    while time.time() < deadline:
                        self._check_cancel(cancel_event)
                        current_url = page.url or ''
                        if 'content/manage' in current_url or 'content-published' in current_url:
                            published = True
                            break
                        for sel in success_selectors:
                            try:
                                if page.locator(sel).first.is_visible():
                                    published = True
                                    break
                            except Exception:
                                pass
                        if published:
                            break
                        if not _short_sleep(2, cancel_event, logger):
                            raise KeyboardInterrupt('任务已取消')
                    if not published:
                        # 发布按钮点击后页面无反应：常见原因是内容检测失败被拦截
                        shot = self._save_debug_screenshot(page, task_id, 'publish_no_confirm')
                        reset_to_upload = False
                        try:
                            reset_to_upload = page.locator('text=点击上传').first.is_visible()
                        except Exception:
                            pass
                        if reset_to_upload:
                            result['error'] = ('点击发布后页面被重置回上传页——大概率是内容检测失败'
                                               '（搬运/重复/画质判定），抖音静默拦截发布；建议更换原创内容或人工确认')
                        else:
                            result['error'] = '点击发布后未确认成功（可能存在表单校验提示）'
                        if shot:
                            result['screenshot'] = shot
                        logger.error(result['error'])
                        return False, result

                    result['message'] = '抖音发布成功'
                    result['published_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
                    logger.info('抖音发布成功')
                    return True, result
                finally:
                    try:
                        if context:
                            context.close()
                    except Exception:
                        pass
                    try:
                        browser.close()
                    except Exception:
                        pass
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            result.setdefault('error', f'抖音上传异常: {exc}')
            logger.error(result['error'])
            return False, result
