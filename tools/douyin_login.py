#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""抖音创作者中心扫码登录工具。

弹出有头 Chromium 打开 creator.douyin.com，等待用户用抖音 App 扫码登录；
登录成功后把 storage_state 保存为 cookies/douyin_cookies.json，
供 DouyinUploader 直接使用（支持 storage_state 格式）。

用法：
  python tools/douyin_login.py           # 默认 180 秒扫码超时
  python tools/douyin_login.py --timeout 300
"""
import argparse
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PATH = os.path.join(BASE_DIR, 'cookies', 'douyin_cookies.json')
CREATOR_URL = 'https://creator.douyin.com/creator-micro/content/upload'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')


def _qr_visible(page):
    try:
        return page.locator('text=扫码登录').first.is_visible()
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--timeout', type=int, default=180, help='扫码等待秒数')
    args = parser.parse_args()

    from playwright.sync_api import sync_playwright

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=['--disable-blink-features=AutomationControlled', '--no-sandbox'],
        )
        context = browser.new_context(
            viewport={'width': 1440, 'height': 900},
            user_agent=UA,
            locale='zh-CN',
        )
        page = context.new_page()
        print('打开抖音创作者中心，请在弹出的浏览器窗口中扫码登录...')
        print(f'（等待上限 {args.timeout} 秒）')
        page.goto(CREATOR_URL, wait_until='domcontentloaded', timeout=60000)

        deadline = time.time() + args.timeout
        logged_in = False
        while time.time() < deadline:
            url = page.url or ''
            if 'login' not in url and not _qr_visible(page):
                # 登录页消失：再等 3 秒让 Cookie 写入完整，然后复核
                time.sleep(3)
                url = page.url or ''
                if 'login' not in url and not _qr_visible(page):
                    logged_in = True
                    break
            time.sleep(2)

        if not logged_in:
            print('FAIL: 超时未检测到登录成功')
            browser.close()
            sys.exit(1)

        state = context.storage_state(path=OUT_PATH)
        cookies = state.get('cookies', [])
        names = [c.get('name', '') for c in cookies]
        has_session = any(n in ('sessionid', 'sessionid_ss', 'sid_tt') for n in names)
        print(f'OK: 登录态已保存 -> {OUT_PATH}')
        print(f'cookie 条数: {len(cookies)}，含登录态 sessionid: {has_session}')
        if not has_session:
            print('WARN: 未捕获到 sessionid，登录态可能不完整，上传时可能仍被判未登录')
        browser.close()


if __name__ == '__main__':
    main()
