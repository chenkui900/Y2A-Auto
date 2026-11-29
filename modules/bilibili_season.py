# -*- coding: utf-8 -*-
"""B 站 UP 主合集（seasons-archives）管理。

能力：
- 读取创作中心的合集列表（带 TTL 缓存）
- get_or_create_season：已有同名合集直接复用，否则自动创建
- add_video_to_season_by_title：把新投稿（aid）加入指定标题的合集

接口（创作中心 web 端，需要 SESSDATA/bili_jct）：
- 列表:   GET  https://member.bilibili.com/x2/creative/web/seasons?pn=&ps=
- 创建:   POST https://member.bilibili.com/x2/creative/web/season/add
- 加入:   POST https://member.bilibili.com/x2/creative/web/season/seasons-archives
- cid:    GET  https://api.bilibili.com/x/web-interface/view?aid=/bvid=（公开接口）

所有函数失败时返回 (False, 原因) 而不抛异常，调用方（上传成功钩子）可安全忽略。
"""

import json
import logging
import threading
import time

import requests

from .bilibili_auth import load_cookie_dict

logger = logging.getLogger(__name__)

_SEASON_LIST_URL = "https://member.bilibili.com/x2/creative/web/seasons"
_SEASON_ADD_URL = "https://member.bilibili.com/x2/creative/web/season/add"
_SEASON_ADD_ARCHIVE_URL = (
    "https://member.bilibili.com/x2/creative/web/season/section/episodes/add"
)
_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://member.bilibili.com/",
    "Origin": "https://member.bilibili.com",
}

# 接口约定（bilibili-API-collect creativecenter/season.md）：
# - 列表:   GET  /x2/creative/web/seasons（含 sections[].id 小节 ID）
# - 创建:   POST /x2/creative/web/season/add（form: title/desc/cover/season_price/csrf）
# - 加入:   POST /x2/creative/web/season/section/episodes/add
#          csrf 必须放 URL query；body 为 JSON {"sectionId": n, "episodes": [{title, aid, cid, charging_pay: 0}]}
# - 20080「当前稿件已存在在合集中」视为成功（幂等）

_CACHE_TTL_SECONDS = 300.0
_CACHE_LOCK = threading.Lock()
# cookie_file -> (expire_ts, {title: {'season_id': n, 'section_id': n}})
_SEASON_CACHE = {}

# 新投稿可能还在审核中，公开 view 接口查不到 cid；后台重试直到可见
_CID_RETRY_DELAYS = (0, 20, 40, 60, 120)

# 创建合集时的占位封面（B 站默认透明图，官方文档示例中的空封面形态）
_SEASON_PLACEHOLDER_COVER = "http://static.hdslb.com/images/transparent.gif"


def _cookie_pairs(cookie_file: str) -> dict:
    raw = load_cookie_dict(cookie_file) or {}
    pairs = {}
    for name, value in raw.items():
        if value is None:
            continue
        text = str(value).strip().strip('"')
        if text:
            pairs[name] = text
    return pairs


def _member_request(cookie_file: str, method: str, url: str, **kwargs):
    pairs = _cookie_pairs(cookie_file)
    if not pairs.get("SESSDATA") or not pairs.get("bili_jct"):
        raise RuntimeError("bilibili cookies 缺少 SESSDATA/bili_jct，无法操作合集")
    cookies = {
        "SESSDATA": pairs["SESSDATA"],
        "bili_jct": pairs["bili_jct"],
        "DedeUserID": pairs.get("DedeUserID", ""),
        # 带 buvid3/buvid4 更稳，避免触发风控返回空页面
        "buvid3": pairs.get("buvid3", ""),
        "buvid4": pairs.get("buvid4", ""),
    }
    kwargs.setdefault("headers", _HEADERS)
    kwargs.setdefault("timeout", 20)
    return requests.request(method, url, cookies=cookies, **kwargs)


def _refresh_season_cache(cookie_file: str, force: bool = False):
    with _CACHE_LOCK:
        cached = _SEASON_CACHE.get(cookie_file)
        now = time.time()
        if not force and cached and cached[0] > now:
            return cached[1]
        resp = _member_request(
            cookie_file, "GET", _SEASON_LIST_URL, params={"pn": 1, "ps": 50}
        )
        data = resp.json()
        code = data.get("code")
        if code != 0:
            raise RuntimeError(f"读取合集列表失败 code={code}: {data.get('message')}")
        seasons = {}
        for item in (data.get("data") or {}).get("seasons") or []:
            season = item.get("season") or {}
            title = (season.get("title") or "").strip()
            sid = season.get("id")
            section_id = None
            sections = ((item.get("sections") or {}).get("sections") or [])
            for sec in sections:
                if sec.get("id"):
                    section_id = sec["id"]
                    break
            if title and sid:
                seasons[title] = {"season_id": sid, "section_id": section_id}
        _SEASON_CACHE[cookie_file] = (now + _CACHE_TTL_SECONDS, seasons)
        return seasons


def _extract_season_id(data) -> int:
    """兼容 {season_id: n} 与 {season: {id: n}} 两种返回结构。"""
    if isinstance(data, dict):
        sid = data.get("season_id")
        if isinstance(sid, int):
            return sid
        season = data.get("season")
        if isinstance(season, dict) and isinstance(season.get("id"), int):
            return season["id"]
    raise RuntimeError(f"创建合集响应中未找到 season_id: {json.dumps(data, ensure_ascii=False)[:400]}")


def get_or_create_season(season_title: str, cookie_file: str):
    """按标题取合集信息（season_id + section_id），不存在则创建。

    返回 ({'season_id': n, 'section_id': n}, None) 或 (None, 原因)。
    """
    title = (season_title or "").strip()
    if not title:
        return None, "合集标题为空"
    try:
        seasons = _refresh_season_cache(cookie_file)
        if title in seasons:
            return seasons[title], None
        with _CACHE_LOCK:
            pairs = _cookie_pairs(cookie_file)
            # season/add 为 form 表单提交；cover 为必填，用 B 站默认透明图占位
            form = {
                "title": title,
                "desc": "",
                "cover": _SEASON_PLACEHOLDER_COVER,
                "season_price": "0",
                "csrf": pairs.get("bili_jct", ""),
            }
            resp = _member_request(cookie_file, "POST", _SEASON_ADD_URL, data=form)
            data = resp.json()
            code = data.get("code")
            if code != 0:
                # 已存在但缓存未命中时（例如别的进程刚建），刷新缓存再试一次
                refreshed = _refresh_season_cache(cookie_file, force=True)
                if title in refreshed:
                    return refreshed[title], None
                return None, f"创建合集失败 code={code}: {data.get('message')}"
            raw_id = (data.get("data") or {})
            season_id = _extract_season_id({"season_id": raw_id} if isinstance(raw_id, int) else raw_id)
            refreshed = _refresh_season_cache(cookie_file, force=True)
            info = refreshed.get(title) or {"season_id": season_id, "section_id": None}
            _SEASON_CACHE[cookie_file] = (
                time.time() + _CACHE_TTL_SECONDS,
                {**refreshed, title: info},
            )
            logger.info(f"已创建 B 站合集「{title}」(season_id={season_id})")
            return info, None
    except Exception as exc:
        return None, f"合集操作异常: {exc}"


def get_video_cid(aid: int = None, bvid: str = None, cookie_file: str = None):
    """公开 view 接口拿 cid；审核中的稿件查不到，返回 None。"""
    params = {"aid": aid} if aid else {"bvid": bvid}
    try:
        headers = dict(_HEADERS)
        headers["Referer"] = "https://www.bilibili.com/"
        kwargs = {"params": params, "headers": headers, "timeout": 15}
        if cookie_file:
            pairs = _cookie_pairs(cookie_file)
            # view 接口带 buvid3 等完整 cookie 更稳定，避免触发风控返回空页面
            cookies = {k: v for k, v in pairs.items() if k in (
                "SESSDATA", "buvid3", "buvid4", "DedeUserID", "bili_jct",
            )}
            if cookies:
                kwargs["cookies"] = cookies
        resp = requests.get(_VIEW_URL, **kwargs)
        try:
            data = resp.json()
        except ValueError:
            return None, f"view 接口返回非 JSON (HTTP {resp.status_code})，疑似风控"
        if data.get("code") != 0:
            return None, f"view 接口 code={data.get('code')}: {data.get('message')}"
        cid = (data.get("data") or {}).get("cid")
        if not isinstance(cid, int):
            return None, "view 接口未返回 cid"
        return cid, None
    except Exception as exc:
        return None, f"view 接口异常: {exc}"


def add_video_to_season(section_id: int, aid: int, ep_title: str, cookie_file: str):
    """把稿件加入合集小节（section）。返回 (True, '') 或 (False, 原因)。"""
    try:
        pairs = _cookie_pairs(cookie_file)
        payload = {
            "sectionId": int(section_id),
            "episodes": [
                {
                    "title": (ep_title or "").strip()[:120],
                    "aid": int(aid),
                    "cid": 0,
                    "charging_pay": 0,
                }
            ],
        }
        resp = _member_request(
            cookie_file,
            "POST",
            _SEASON_ADD_ARCHIVE_URL,
            params={"csrf": pairs.get("bili_jct", "")},
            json=payload,
        )
        data = resp.json()
        code = data.get("code")
        if code == 0:
            return True, ""
        text = str(data.get("message") or "")
        # 20080「当前稿件已存在在合集中」视为幂等成功
        if code == 20080 or "已存在" in text or "重复" in text:
            return True, "已存在于该合集"
        return False, f"加入合集失败 code={code}: {text}"
    except Exception as exc:
        return False, f"加入合集异常: {exc}"


def _add_with_cid_retry(season_info: dict, aid: int, ep_title: str, cookie_file: str):
    section_id = season_info.get("section_id")
    if not section_id:
        return False, "合集缺少小节(section) ID，无法添加稿件"
    for attempt, delay in enumerate(_CID_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        cid, err = get_video_cid(aid=aid, cookie_file=cookie_file)
        if cid:
            ok, msg = add_video_to_season(section_id, aid, ep_title, cookie_file)
            if ok:
                logger.info(f"视频 aid={aid} 已加入合集小节 {section_id}{('（' + msg + '）') if msg else ''}")
                return True, ""
            # cid 拿到了但加入失败：重试由外层控制，直接返回
            return False, msg
        if attempt == len(_CID_RETRY_DELAYS) - 1:
            return False, f"等待稿件可见超时，无法获取 cid: {err}"
        logger.debug(f"aid={aid} 暂不可见（{err}），{delay}s 后重试获取 cid")
    return False, "cid 重试耗尽"


def add_video_to_season_by_title(
    season_title: str,
    aid: int = None,
    bvid: str = None,
    ep_title: str = "",
    cookie_file: str = "cookies/bili_cookies.json",
    wait_visible: bool = True,
):
    """按合集标题把视频加入合集（不存在则自动创建）。

    返回 (True, '') / (False, 原因)。设计为上传成功后的后台调用，
    任何失败只记日志不抛异常。
    """
    title = (season_title or "").strip()
    if not title:
        return False, "未提供合集标题"
    if not aid and not bvid:
        return False, "未提供 aid/bvid"
    try:
        season_info, err = get_or_create_season(title, cookie_file)
        if not season_info:
            logger.warning(f"视频未加入合集「{title}」: {err}")
            return False, err
        if wait_visible:
            return _add_with_cid_retry(season_info, aid, ep_title, cookie_file)
        cid, err = get_video_cid(aid=aid, bvid=bvid, cookie_file=cookie_file)
        if not cid:
            return False, err or "未获取到 cid"
        return add_video_to_season(season_info.get("section_id"), aid, ep_title, cookie_file)
    except Exception as exc:
        logger.warning(f"视频未加入合集「{title}」: {exc}")
        return False, str(exc)


def list_seasons(cookie_file: str = "cookies/bili_cookies.json", force: bool = False):
    """返回 {title: {'season_id': n, 'section_id': n}}，异常时返回空 dict。"""
    try:
        return dict(_refresh_season_cache(cookie_file, force=force))
    except Exception as exc:
        logger.warning(f"读取合集列表失败: {exc}")
        return {}
