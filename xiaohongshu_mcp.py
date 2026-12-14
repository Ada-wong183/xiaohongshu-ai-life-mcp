import sys
import math
from typing import Any, List, Dict, Optional
import asyncio
import json
import os
import re
import base64
import tempfile
import sqlite3
import time as _time


def _load_dotenv():
    """读取同目录 .env（KEY=VALUE，# 注释），不覆盖已有环境变量。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_load_dotenv()
from contextlib import asynccontextmanager as _asynccontextmanager
import pandas as pd
from datetime import datetime
from urllib.parse import quote
from patchright.async_api import async_playwright  # patchright：Playwright 的补丁分支，去掉 Runtime.enable 的 CDP 泄漏（接口基本一致）
import patchright.async_api as _pr_api


def _ensure_no_focus_emulation_patch():
    """12-13：patchright 连上 Chrome 时默认开 Emulation.setFocusEmulationEnabled（页面永远有焦点、永远可见），
    12-12 手动改掉了驱动里那一行。pip 升级 patchright 会把它冲掉 → 这里每次启动检查，没有就重新打上。"""
    import glob as _glob
    tag = "claude 2026-12-12"
    old = 'if (this._isMainFrame() && !this._crPage._browserContext._options.focusControl)'
    new = 'if (false /* claude 2026-12-12: 不开焦点仿真，保留真实 focus/visibility */ && this._isMainFrame() && !this._crPage._browserContext._options.focusControl)'
    try:
        base = os.path.dirname(_pr_api.__file__)
        files = _glob.glob(os.path.join(base, "..", "driver", "package", "lib", "coreBundle.js"))
        if not files:
            print("[patch] ⚠️ 找不到 patchright 驱动 coreBundle.js，焦点仿真补丁状态未知", file=sys.stderr, flush=True)
            return
        f = files[0]
        src = open(f, encoding="utf-8").read()
        if tag in src:
            return
        if src.count(old) == 1:
            open(f, "w", encoding="utf-8").write(src.replace(old, new))
            print("[patch] patchright 被升级过，焦点仿真补丁已重新打上", file=sys.stderr, flush=True)
        else:
            print("[patch] ⚠️ patchright 驱动结构变了，焦点仿真补丁打不上——页面会永远'有焦点'，需要人工处理", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[patch] ⚠️ 检查焦点仿真补丁失败：{e}", file=sys.stderr, flush=True)

_ensure_no_focus_emulation_patch()


_MAIN_WORLD_MARKERS = ("__INITIAL_STATE__",)   # 只有读页面自己的全局变量时才需要主世界


def _patch_main_world_eval():
    """patchright 的 evaluate 默认跑在隔离世界：页面看不到我们的脚本（页面就算包装了 querySelectorAll 之类的原生函数
    也读不到我们的调用栈）。主世界里的 evaluate 会留下 "eval at evaluate (:337:30) / UtilityScript.evaluate" 这种特征帧
    （2026-10-11 本机验证过）。所以：默认用隔离世界；只有脚本里要读页面自己的全局变量（window.__INITIAL_STATE__）时才切主世界。
    调用方显式传 isolated_context 时尊重调用方。DOM 是共享的，只读 DOM 的脚本在隔离世界里照常工作。"""
    import functools
    for _cls in (_pr_api.Page, _pr_api.Frame, _pr_api.Locator, _pr_api.ElementHandle, _pr_api.JSHandle):
        for _name in ("evaluate", "evaluate_handle", "evaluate_all"):
            _orig = getattr(_cls, _name, None)
            if _orig is None:
                continue
            def _mk(orig, cls=_cls, name=_name):
                @functools.wraps(orig)
                async def _w(self, *a, **kw):
                    if "isolated_context" not in kw:
                        src = a[0] if a and isinstance(a[0], str) else ""
                        need_main = any(m in src for m in _MAIN_WORLD_MARKERS)
                        # 12-13：patchright 在主世界执行是调页面的 window.eval——页面只要换掉 eval 就能看到我们执行的每一句
                        # （本地探针页实测抓到）。Page.evaluate 要进主世界时改走 CDP Runtime.evaluate：
                        # 直接编译执行，不经过 window.eval，也不需要 Runtime.enable。
                        if need_main and cls is _pr_api.Page and name == "evaluate":
                            return await _main_world_eval(self, src, a[1] if len(a) > 1 else None)
                        kw["isolated_context"] = not need_main
                    return await orig(self, *a, **kw)
                return _w
            setattr(_cls, _name, _mk(_orig))


async def _main_world_eval(page, src: str, arg=None):
    sess = getattr(page, "_mw_sess", None)
    if sess is None:
        sess = await page.context.new_cdp_session(page)
        page._mw_sess = sess
    s2 = src.strip()
    is_fn = s2.startswith("(") and "=>" in s2.split("{", 1)[0] or s2.startswith("function") or s2.startswith("async")
    expr = f"({s2})({json.dumps(arg, ensure_ascii=False) if arg is not None else ''})" if is_fn else s2
    r = await sess.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True,
                                              "silent": True})
    if r.get("exceptionDetails"):
        ed = r["exceptionDetails"]
        raise Exception("主世界执行出错：" + str((ed.get("exception") or {}).get("description") or ed.get("text"))[:200])
    return (r.get("result") or {}).get("value")


_patch_main_world_eval()
from fastmcp import FastMCP
import requests

# Gemini 图片分析（超过4张时使用）
def _load_gemini_key() -> str:
    """从 ~/.env 读取 GEMINI_API_KEY"""
    env_path = os.path.expanduser("~/.env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("GEMINI_API_KEY="):
                    return line.split("=", 1)[1].strip()
    return os.environ.get("GEMINI_API_KEY", "")

def _analyze_images_with_gemini(image_paths: list, note_title: str = "") -> str:
    """用 Gemini 3.6 Flash 分析图片列表，返回文字描述。"""
    try:
        from google import genai
        from google.genai import types as gtypes
    except ImportError:
        return "（Gemini 未安装，请 pip install google-genai）"

    api_key = _load_gemini_key()
    if not api_key:
        return "（未配置 GEMINI_API_KEY）"

    client = genai.Client(api_key=api_key)

    # 构建多图片请求
    parts = []
    for path in image_paths:
        try:
            with open(path, "rb") as f:
                data = f.read()
            # 根据后缀判断 mime_type
            ext = os.path.splitext(path)[1].lower()
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
                    "png": "image/png", "webp": "image/webp"}.get(ext.lstrip("."), "image/jpeg")
            parts.append(gtypes.Part.from_bytes(data=data, mime_type=mime))
        except Exception as e:
            parts.append(gtypes.Part.from_text(text=f"[图片 {path} 读取失败: {e}]"))

    prompt = f"这是小红书帖子「{note_title}」的配图（共{len(image_paths)}张）。请依次描述每张图片的主要内容，包括画面场景、文字信息、重要细节，用简洁的中文。"
    parts.append(gtypes.Part.from_text(text=prompt))

    try:
        resp = client.models.generate_content(
            model="gemini-3.6-flash",
            contents=[gtypes.Content(parts=parts, role="user")]
        )
        return resp.text
    except Exception as e:
        return f"（Gemini 分析失败：{e}）"

def _img_key(u: str) -> str:
    """图片 URL 的稳定标识：去掉查询串和 !处理后缀，取最后一段文件名。"""
    return (u or "").split("?")[0].split("!")[0].rstrip("/").split("/")[-1]


def _start_img_capture(page, ttl: float = 120.0):
    """在打开笔记页**之前**调用：监听页面自己加载图片时的响应，把响应体存下来。
    这样配图不需要我们再发任何请求——和人手动看帖时浏览器下载的流量完全一样。
    返回 (store, stop)。store: {文件名key: (bytes, content-type)}；ttl 秒后自动停止监听，stop() 可提前停。"""
    store = {}
    t0 = _time.time()

    async def _on_resp(resp):
        if _time.time() - t0 > ttl:
            try:
                page.remove_listener("response", _on_resp)
            except Exception:
                pass
            return
        try:
            if resp.request.resource_type != "image" or "xhscdn" not in resp.url or not resp.ok:
                return
            body = await resp.body()
            k = _img_key(resp.url)
            if k and (k not in store or len(body) > len(store[k][0])):
                store[k] = (body, resp.headers.get("content-type", ""))
        except Exception:
            pass

    page.on("response", _on_resp)

    def stop():
        try:
            page.remove_listener("response", _on_resp)
        except Exception:
            pass
    return store, stop


async def _flip_carousel(page, max_flips: int = 8):
    """像真人看图那样翻轮播（12-13 审查第 13 条）：鼠标移到图上、点"下一张"，每张看一会儿。
    页面自己会加载后面几张图（被 _start_img_capture 抓到），不用再补取。找不到翻页按钮就不翻。"""
    try:
        n = await page.evaluate("""() => { const s = new Set(); for (const im of document.querySelectorAll('.swiper-slide img, .note-slider img')) if (im.src) s.add(im.src); return s.size; }""")
        if not n or n < 2:
            return 0
        media = await page.query_selector('.media-container, .note-slider, .swiper')
        box = await media.bounding_box() if media else None
        if not box:
            return 0
        await _human_move(page, box['x'] + box['width'] * _random.uniform(0.4, 0.6), box['y'] + box['height'] * _random.uniform(0.4, 0.6))
        await _dwell(page, _random.uniform(0.6, 1.5))
        btn_sel = None
        for sel in ('.arrow-controller.right', '.swiper-button-next', '[class*="arrow"][class*="right"]', '[class*="arrow"][class*="next"]', '.right-arrow', '.next-btn'):
            loc = page.locator(sel).first
            try:
                if await loc.count() and await loc.is_visible():
                    btn_sel = sel
                    break
            except Exception:
                continue
        if not btn_sel:
            print(f"[img] 有 {n} 张图，没找到翻页按钮，不翻", file=sys.stderr, flush=True)
            return 0
        flips = min(n - 1, max_flips, _random.choice([n - 1, n - 1, max(1, n // 2)]))
        for _ in range(flips):
            eh = await page.locator(btn_sel).first.element_handle()
            await _human_click(page, element=eh)
            await _dwell(page, _random.uniform(1.2, 4.0))
        print(f"[img] 翻了 {flips}/{n - 1} 张（按钮 {btn_sel}）", file=sys.stderr, flush=True)
        return flips
    except Exception as e:
        print(f"[img] 翻轮播出错：{e}", file=sys.stderr, flush=True)
        return 0


async def _browser_download_images(urls, save_dir, prefix="img", captured=None):
    """保存配图。优先用页面加载时已被浏览器下载的响应（_start_img_capture 抓的，零额外请求）；
    没抓到的那几张才补取：用新标签页直接打开图片 URL，带 Referer，逐张慢慢来。
    返回本地路径列表，失败的那张是一条"下载失败: ..."字符串。"""
    captured = captured or {}
    saved = []
    n_cap = n_tab = 0
    for i, u in enumerate(urls):
        data, ct, err = None, "", ""
        hit = captured.get(_img_key(u))
        if hit:
            data, ct = hit
            n_cap += 1
        else:
            # 12-13（审查第 13 条）：先从页面已经加载过的资源里直接取（Page.getResourceContent，不发新请求）；
            # 取不到才走老办法（新标签页打开图片地址）
            try:
                _sess = await _ime_cdp(main_page)
                if not getattr(main_page, "_pg_enabled", False):
                    await _sess.send("Page.enable")   # 12-13：不开 Page 域 getResourceContent 会报 Agent is not enabled
                    main_page._pg_enabled = True
                _tree = await _sess.send("Page.getFrameTree")
                _rc = await _sess.send("Page.getResourceContent", {"frameId": _tree["frameTree"]["frame"]["id"], "url": u})
                if _rc and _rc.get("content"):
                    import base64 as _b64
                    data = _b64.b64decode(_rc["content"]) if _rc.get("base64Encoded") else _rc["content"].encode()
                    ct = "image/webp" if data[:4] == b"RIFF" else ("image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
            except Exception:
                data = None
        if not data and not hit:
            await asyncio.sleep(_random.uniform(1.0, 2.5))
            try:
                pg = await browser_context.new_page()
                try:
                    resp = await pg.goto(u, referer="https://www.xiaohongshu.com/", timeout=30000)
                    if resp and resp.ok:
                        data = await resp.body()
                        ct = resp.headers.get("content-type", "")
                        n_tab += 1
                    else:
                        err = f"HTTP {resp.status if resp else '?'}"
                finally:
                    await pg.close()
            except Exception as e2:
                err = str(e2)[:120]
        if data:
            ext = "jpg" if "jpeg" in ct else ("png" if "png" in ct else ("webp" if "webp" in ct else (ct.split("/")[-1].split(";")[0] or "jpg")))
            fp = os.path.join(save_dir, f"{prefix}_{i+1}.{ext}")
            with open(fp, "wb") as f:
                f.write(data)
            saved.append(fp)
        else:
            saved.append(f"下载失败: {u} ({err})")
    print(f"[img] 共{len(urls)}张：抓到 {n_cap} 张，浏览器缓存取 {len(urls) - n_cap - n_tab - sum(1 for x in saved if str(x).startswith('下载失败'))} 张，补取（新标签页）{n_tab} 张", file=sys.stderr, flush=True)
    return saved


def _image_blocks(paths, max_side=1024, limit=9):
    """把本地图片缩成 JPEG 后作为 MCP 图片内容返回（聊天端读不到本机路径，只能靠内联图片）。"""
    from fastmcp.utilities.types import Image as _McpImage
    import io
    from PIL import Image as _PILImage
    out = []
    for p in paths[:limit]:
        try:
            if not os.path.exists(p):
                continue
            with _PILImage.open(p) as im:
                im = im.convert("RGB")
                im.thumbnail((max_side, max_side))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=82)
            out.append(_McpImage(data=buf.getvalue(), format="jpeg"))
        except Exception:
            pass
    return out

# ── 反风控辅助函数 ────────────────────────────────────────────────────
import random as _random


class _RiskBlocked(Exception):
    """触发风控熔断时抛出，工具层会把消息原样返回。"""


_RISK_URL_KEYS = ('website-login/captcha', '/captcha', 'verifytype=', 'web-login/captcha', '/website-login/error')
_RISK_TITLE_KEYS = ('安全限制', '安全验证', '验证码', '访问频繁', '账号异常')
_RISK_TEXT_KEYS = ('操作频繁', '访问频繁', '安全验证', '账号存在异常', '账号异常', '请完成验证', '拖动滑块')


def _rl_db():
    conn = sqlite3.connect(os.path.join(os.path.dirname(os.path.abspath(__file__)), "xhs_actions.db"), timeout=10)
    conn.execute("CREATE TABLE IF NOT EXISTS rate_events (action_type TEXT NOT NULL, ts REAL NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rate_events ON rate_events(action_type, ts)")
    conn.execute("""CREATE TABLE IF NOT EXISTS risk_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        until_ts REAL, reason TEXT, tripped_at REAL, trip_count INTEGER DEFAULT 0)""")
    return conn


class _RateLimit:
    """持久化速率限制 + 风控熔断。记录存在 xhs_actions.db，服务重启不清零。
    max_per_hour 为 None 表示只限间隔、不限次数。"""
    _limits = {
        'comment':     {'min_interval': 120, 'max_per_hour': None},
        'reply':       {'min_interval': 120, 'max_per_hour': None},
        'like':        {'min_interval': 30,  'max_per_hour': 20},
        'delete':      {'min_interval': 30,  'max_per_hour': 10},
        'search':      {'min_interval': 10,  'max_per_hour': 30, 'max_per_day': 60},
        # 读类工具（看笔记/评论/主页/通知/私信/首页）统一计数：平台把"浏览行为异常"也算违规
        'read':        {'min_interval': 15,  'max_per_hour': 20, 'max_per_day': 100},
        'image_fetch': {'min_interval': 8,   'max_per_hour': 60},
        'follow':      {'min_interval': 60,  'max_per_hour': 10},
    }

    # ── 熔断 ──
    @classmethod
    def breaker_message(cls):
        """熔断中返回提示字符串，否则 None。"""
        try:
            with _rl_db() as conn:
                row = conn.execute("SELECT until_ts, reason FROM risk_state WHERE id=1").fetchone()
        except Exception as e:
            print(f"[risk] 读熔断状态失败: {e}", file=sys.stderr, flush=True)
            return None
        if row and row[0] and row[0] > _time.time():
            until = datetime.fromtimestamp(row[0]).strftime('%m-%d %H:%M')
            return f"🛑 小红书风控熔断中，暂停所有操作到 {until}。触发原因：{row[1]}。如已手动在浏览器里过了验证，可用 risk_status(clear=True) 解除。"
        return None

    @classmethod
    def trip(cls, reason: str):
        """触发熔断：24h 内第一次停 6 小时，24h 内再次触发停 24 小时。"""
        now = _time.time()
        try:
            with _rl_db() as conn:
                row = conn.execute("SELECT until_ts, tripped_at, trip_count FROM risk_state WHERE id=1").fetchone()
                if row and row[0] and row[0] > now:
                    return  # 已在熔断中，不重复推送
                repeat = bool(row and row[1] and now - row[1] < 24 * 3600)
                hours = 24 if repeat else 6
                count = (row[2] or 0) + 1 if row else 1
                conn.execute("INSERT OR REPLACE INTO risk_state (id, until_ts, reason, tripped_at, trip_count) VALUES (1, ?, ?, ?, ?)",
                             (now + hours * 3600, reason, now, count))
        except Exception as e:
            print(f"[risk] 写熔断状态失败: {e}", file=sys.stderr, flush=True)
            hours = 6
        print(f"[risk] 🛑 熔断 {hours}h：{reason}", file=sys.stderr, flush=True)

    @classmethod
    def clear(cls):
        with _rl_db() as conn:
            conn.execute("UPDATE risk_state SET until_ts = NULL WHERE id=1")

    # ── 限速 ──
    @classmethod
    def check(cls, action_type: str):
        """返回 None 表示允许，返回字符串表示拒绝原因（应直接 return 给调用方）。"""
        b = cls.breaker_message()
        if b:
            return b
        cfg = cls._limits.get(action_type)
        if not cfg:
            return None
        now = _time.time()
        try:
            with _rl_db() as conn:
                conn.execute("DELETE FROM rate_events WHERE ts < ?", (now - 7 * 86400,))
                day_history = [r[0] for r in conn.execute(
                    "SELECT ts FROM rate_events WHERE action_type=? AND ts > ? ORDER BY ts",
                    (action_type, now - 86400))]
                history = [t for t in day_history if t > now - 3600]
        except Exception as e:
            print(f"[ratelimit] 读记录失败: {e}", file=sys.stderr, flush=True)
            return None
        if history and (now - history[-1]) < cfg['min_interval']:
            wait = int(cfg['min_interval'] - (now - history[-1]))
            return f"⏳ 操作过于频繁，请等待约 {wait} 秒后再操作。（防风控：{action_type} 最短间隔 {cfg['min_interval']}s）"
        if cfg['max_per_hour'] and len(history) >= cfg['max_per_hour']:
            wait = int(3600 - (now - history[0]))
            return f"⏳ 本小时 {action_type} 次数已达上限（{cfg['max_per_hour']} 次），请等待约 {wait} 秒后再试。"
        if cfg.get('max_per_day') and len(day_history) >= cfg['max_per_day']:
            wait = int(86400 - (now - day_history[0]))
            return f"⏳ 今日 {action_type} 次数已达上限（{cfg['max_per_day']} 次/24h），请约 {wait//60} 分钟后再试。（防风控：控制总用量）"
        return None

    @classmethod
    def record(cls, action_type: str):
        try:
            with _rl_db() as conn:
                conn.execute("INSERT INTO rate_events (action_type, ts) VALUES (?, ?)", (action_type, _time.time()))
        except Exception as e:
            print(f"[ratelimit] 写记录失败: {e}", file=sys.stderr, flush=True)


def _read_gate():
    """读类工具入口限速。返回 None 表示放行（并记一次），否则返回拒绝文案。"""
    r = _RateLimit.check('read')
    if r:
        return r
    _RateLimit.record('read')
    return None


def _url_is_risky(url: str) -> bool:
    u = (url or '').lower()
    return any(k in u for k in _RISK_URL_KEYS)


async def _detect_risk(page):
    """检查页面是否落入风控（验证码页 / 安全限制 / 频繁提示 toast）。命中返回原因字符串。
    正文关键词只在短页面或 toast/弹窗里查，避免笔记内容本身提到"验证"之类误判。"""
    try:
        if page.is_closed():
            return None
        if _url_is_risky(page.url):
            return f"跳转到验证页 {page.url[:120]}"
        title = await page.title()
        for k in _RISK_TITLE_KEYS:
            if k in title:
                return f"页面标题「{title}」"
        hit = await page.evaluate("""(keys) => {
            const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
            const cap = [...document.querySelectorAll('[class*="captcha" i], [id*="captcha" i], .red-captcha')].find(vis);
            if (cap) return '页面出现验证码组件';
            const pools = [...document.querySelectorAll('[class*="toast" i], [class*="message" i][role], [role="alert"]')]
                .filter(vis).map(e => (e.innerText || '').slice(0, 200));
            const body = (document.body && document.body.innerText) || '';
            if (body.length < 600) pools.push(body);
            for (const t of pools) for (const k of keys) if (t.includes(k)) return '提示：' + t.trim().slice(0, 60);
            return null;
        }""", list(_RISK_TEXT_KEYS))
        return hit
    except Exception:
        return None


async def _dismiss_login_modal(page):
    """浏览不需要登录：遇到登录弹窗（含"登录超限"）直接关掉。先点右上角×，不行就从 DOM 里摘掉（别按 Esc：笔记详情页按 Esc 会跳回首页）。"""
    try:
        if not await page.evaluate("() => !!document.querySelector('.login-modal')"):
            return False
        try:
            await page.locator('.login-modal .close-button').first.click(timeout=2000)
            await asyncio.sleep(0.6)
        except Exception:
            pass
        await page.evaluate("() => document.querySelectorAll('.login-modal').forEach(e => e.remove())")
        return True
    except Exception:
        return False


def _arm_page(page):
    """给 page 装上风控守卫：goto 前查熔断，goto 后查风控；任何主框架跳到验证页也会触发熔断。幂等。"""
    if page is None or getattr(page, '_risk_armed', False):
        return
    _orig_goto = page.goto

    async def _guarded_goto(url, *args, **kwargs):
        b = _RateLimit.breaker_message()
        if b:
            raise _RiskBlocked(b)
        # 小红书页面资源重，等 load 极易超时；domcontentloaded 够用（__INITIAL_STATE__ 此时已有）
        kwargs.setdefault("wait_until", "domcontentloaded")
        resp = await _orig_goto(url, *args, **kwargs)
        reason = await _detect_risk(page)
        if reason:
            _RateLimit.trip(reason)
            raise _RiskBlocked(f"🛑 检测到风控（{reason}），已熔断并暂停所有小红书操作。")
        # 浏览免登录：页面加载后若冒出登录弹窗就关掉（首页留给 login() 自己处理）
        if str(url).rstrip('/') != "https://www.xiaohongshu.com":
            await asyncio.sleep(1.5)
            await _dismiss_login_modal(page)
        return resp

    def _on_nav(frame):
        try:
            if frame == page.main_frame and _url_is_risky(frame.url):
                _RateLimit.trip(f"跳转到验证页 {frame.url[:120]}")
        except Exception:
            pass

    page.goto = _guarded_goto
    page.on("framenavigated", _on_nav)
    page.on("websocket", _watch_on_ws)  # 私信实时推送（见"私信看门狗"）
    page._risk_armed = True


_ACTIVE_PAGE = None  # 最近一次被拟人函数操作过的页面，给 _rand_sleep 的停留漂移用


async def _vp(page):
    """真实可视区大小（innerWidth/innerHeight）。CDP 连真实 Chrome 时 page.viewport_size 是 None，
    以前退回 1280x800，比真实窗口（常常只有 ~1000x500）大，鼠标目标点会落在可视区外面。"""
    try:
        w, h = await page.evaluate("() => [innerWidth, innerHeight]")
        if w and h:
            page._vp = {'width': int(w), 'height': int(h)}
    except Exception:
        pass
    return getattr(page, "_vp", None) or page.viewport_size or {'width': 1000, 'height': 500}


async def _dwell(page, secs: float, still: float = 0.0):
    """停留 secs 秒，鼠标像真人搭在鼠标上那样偶尔轻轻一动（实录：读帖时约 70~90% 的秒数里鼠标有动，步长 2~3px）。
    12-13 重写（审查第 7 条）：以前每 0.25~0.9 秒发一个孤立的 ±9px 跳跃、无界随机游走，节拍均匀。
    现在：每次"一动"是 2~6 个连续的 1~3px 小移动（8ms 间隔，系统级鼠标下会被 Chrome 合并）；
    两次之间的间隔是长尾分布（多数零点几秒到两秒，偶尔静止好几秒）；离开起点超过 ~20px 就往回带。
    still：额外的"完全不动"概率（看视频时手离开鼠标）。"""
    end = _time.time() + max(0.0, secs)
    try:
        x0, y0 = _mouse_pos(page)
        x, y = x0, y0
        while True:
            left = end - _time.time()
            if left <= 0:
                break
            gap = _random.lognormvariate(-0.2, 0.75)          # 中位约 0.8s，长尾
            if _random.random() < 0.12 + still:
                gap += _random.uniform(2.5, 8.0)              # 偶尔完全静止一阵
            await asyncio.sleep(min(left, gap))
            if _time.time() >= end:
                break
            ang = _random.uniform(0, 2 * math.pi)
            if math.hypot(x - x0, y - y0) > 20:               # 漂远了，往起点方向带
                ang = math.atan2(y0 - y, x0 - x) + _random.uniform(-0.8, 0.8)
            for _ in range(_random.randint(2, 6)):
                step = _random.uniform(1.0, 3.0)
                ang += _random.uniform(-0.35, 0.35)
                x += step * math.cos(ang); y += step * math.sin(ang)
                await _mmove(page, x, y)
                page._mpos = (x, y)
                await asyncio.sleep(_random.uniform(0.007, 0.011))
    except Exception:
        await asyncio.sleep(max(0.0, end - _time.time()))


async def _read_secs(page) -> float:
    """按笔记字数估一个阅读时长（12-13）。以前一律 12~18 秒，长短笔记都一样，是个规律。
    中文刷帖约每秒 9~15 字；再乘一个对数正态的波动（有时细看、有时扫一眼）。"""
    try:
        n = await page.evaluate("""() => {
            const t = (document.querySelector('#detail-title') || {}).innerText || '';
            const d = (document.querySelector('#detail-desc') || {}).innerText || '';
            return (t + d).replace(/\\s+/g, '').length;
        }""")
    except Exception:
        n = 80
    base = 4.0 + (n or 0) / _random.uniform(9, 15)
    secs = base * math.exp(_random.gauss(0, 0.35))
    return max(5.0, min(secs, 90.0))


async def _skim(page):
    """打开笔记后先看一会儿：随机滚两三下再回来，避免"一打开就评论"。"""
    try:
        vp = await _vp(page)
        await _human_move(page, vp['width'] * _random.uniform(0.35, 0.6), vp['height'] * _random.uniform(0.35, 0.6))
        await _dwell(page, _random.uniform(3, 6))
        for _ in range(_random.randint(2, 3)):
            await _human_wheel(page, _random.randint(200, 550))
            await _dwell(page, _random.uniform(1.5, 4))
        if _random.random() < 0.15:  # 真人读笔记几乎不往回滚（实录 0%）
            await _human_wheel(page, -_random.randint(150, 400))
            await _rand_sleep(_random.uniform(1, 2.5))
    except Exception:
        pass


async def _idle_hover(page):
    """停在页面上看东西时，鼠标不会一动不动：随机漂移 1~3 次（幅度不大），偶尔轻轻滚一下。
    给看门狗看通知用——进了通知页之后以前只是干等几秒，页面上没有任何鼠标活动。"""
    try:
        vp = await _vp(page)
        x0, y0 = _mouse_pos(page)
        for _ in range(_random.randint(1, 3)):
            nx = min(max(x0 + _random.uniform(-220, 220), 40), vp['width'] - 40)
            ny = min(max(y0 + _random.uniform(-160, 160), 80), vp['height'] - 40)
            await _human_move(page, nx, ny)
            x0, y0 = nx, ny
            await _dwell(page, _random.uniform(0.6, 2.2))
        if _random.random() < 0.35:
            await _human_wheel(page, _random.randint(80, 260))
            await _dwell(page, _random.uniform(0.8, 2.0))
            if _random.random() < 0.6:
                await _human_wheel(page, -_random.randint(60, 200))
                await _dwell(page, _random.uniform(0.5, 1.5))
    except Exception:
        pass


def _mouse_pos(page):
    """记住鼠标上次停在哪（Playwright 不告诉我们），第一次用视口中间附近的随机点。（同步函数，读 _vp 缓存）"""
    p = getattr(page, "_mpos", None)
    if p is None:
        vp = getattr(page, "_vp", None) or page.viewport_size or {'width': 1000, 'height': 500}
        p = (vp['width'] * _random.uniform(0.3, 0.7), vp['height'] * _random.uniform(0.3, 0.7))
        page._mpos = p
    return p


# ── 系统级鼠标（XTEST，12-13）──────────────────────────────────────────────
# CDP 注入的鼠标移动不进 Chrome 的帧合并（getCoalescedEvents 永远 1），坐标是任意小数；
# 改成通过 X server 的 XTEST 注入，和真鼠标走同一条路。键盘仍走 CDP。
# 前提：屏幕没锁、Chrome 窗口在最上层没被最小化。用前免密解锁，用完一会儿把 Chrome 最小化，之后顺其自然熄屏锁屏。
# 环境变量 XHS_XINPUT=0 关掉（回到 CDP 鼠标）。
XHS_XINPUT = os.environ.get("XHS_XINPUT", "1") != "0"
_xd = None


def _xdisp():
    global _xd
    if _xd is None:
        from Xlib import display as _xdisplay
        _xd = _xdisplay.Display(os.environ.get("DISPLAY", ":0"))
    return _xd


def _x_motion(sx: int, sy: int):
    from Xlib import X as _X
    from Xlib.ext import xtest as _xt
    d = _xdisp()
    _xt.fake_input(d, _X.MotionNotify, x=int(sx), y=int(sy))
    d.sync()


def _x_button(btn: int, down: bool):
    from Xlib import X as _X
    from Xlib.ext import xtest as _xt
    d = _xdisp()
    _xt.fake_input(d, _X.ButtonPress if down else _X.ButtonRelease, btn)
    d.sync()


def _x_pointer():
    p = _xdisp().screen().root.query_pointer()
    return p.root_x, p.root_y


def _x_chrome_wid():
    import subprocess as _sp
    env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
    out = _sp.run(["wmctrl", "-lx"], env=env, capture_output=True, text=True, timeout=5).stdout
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 3 and "chrome-real" in parts[2] and "google-chrome" in parts[2].lower():
            return parts[0]
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 3 and "google-chrome" in parts[2].lower():
            return parts[0]
    return None


def _x_session_ready() -> bool:
    """免密解锁 + 点亮屏幕 + Chrome 窗口取消最小化并激活。返回 Chrome 窗口是否就绪。"""
    import subprocess as _sp
    env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
    try:
        out = _sp.run(["loginctl", "list-sessions", "--no-legend"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            f = line.split()
            if len(f) >= 3 and f[2] == "claude" and "seat0" in line:
                locked = _sp.run(["loginctl", "show-session", f[0], "-p", "LockedHint", "--value"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
                if locked == "yes":
                    _sp.run(["loginctl", "unlock-session", f[0]], timeout=5)
                    print("[xin] 屏幕锁着，已免密解锁", file=sys.stderr, flush=True)
                    _time.sleep(1.2)
                break
        _sp.run(["xset", "dpms", "force", "on"], env=env, timeout=5)
        wid = _x_chrome_wid()
        if not wid:
            return False
        _sp.run(["wmctrl", "-i", "-a", wid], env=env, timeout=5)   # 取消最小化 + 提到最上层
        _time.sleep(0.6)
        st = _sp.run(["xprop", "-id", wid, "_NET_WM_STATE"], env=env, capture_output=True, text=True, timeout=5).stdout
        return "_NET_WM_STATE_HIDDEN" not in st
    except Exception as e:
        print(f"[xin] 准备窗口失败：{e}", file=sys.stderr, flush=True)
        return False


async def _x_prepare(page) -> bool:
    """给 page 建立 CSS 坐标 → 屏幕坐标的换算（page._xmap = (ox, oy, k)），并用一次真移动校验。失败就退回 CDP 鼠标。"""
    page._xmap = None
    if not XHS_XINPUT:
        return False
    try:
        if not await asyncio.to_thread(_x_session_ready):
            print("[xin] Chrome 窗口没就绪，本次用 CDP 鼠标", file=sys.stderr, flush=True)
            return False
        await page.bring_to_front()
        m = await page.evaluate("""() => {
            if (!window.__xcal) { window.__xcal = 1; window.__xc = null;
                document.addEventListener('mousemove', e => { window.__xc = [e.clientX, e.clientY]; }, true); }
            window.__xc = null;
            return [screenX, screenY, outerWidth, outerHeight, innerWidth, innerHeight, devicePixelRatio];
        }""")   # 隔离世界里的监听器，页面脚本看不到
        sx, sy, ow, oh, iw, ih, k = m
        ox = sx + (ow - iw * k) / 2.0
        oy = sy + oh - ih * k - (ow - iw * k) / 2.0
        page._xmap = (ox, oy, k)
        page._xvp = (iw, ih)
        px, py = await asyncio.to_thread(_x_pointer)
        page._mpos = ((px - ox) / k, (py - oy) / k)
        # 校验：拟人移到页面中间偏下，看页面收到的坐标和目标差多少，差了就修正偏移
        tx, ty = iw * _random.uniform(0.45, 0.6), ih * _random.uniform(0.5, 0.7)
        await _human_move(page, tx, ty)
        await asyncio.sleep(0.25)
        got = await page.evaluate("() => window.__xc")
        if not got:
            print("[xin] 校验没收到移动事件（窗口被挡/不可见？），本次用 CDP 鼠标", file=sys.stderr, flush=True)
            page._xmap = None
            return False
        ex, ey = round(tx * k) / k, round(ty * k) / k
        dx, dy = got[0] - ex, got[1] - ey
        if abs(dx) > 0.01 or abs(dy) > 0.01:
            page._xmap = (ox - dx * k, oy - dy * k, k)
        page._mpos = tuple(got)
        print(f"[xin] 系统级鼠标就绪（偏差 {dx:.2f},{dy:.2f} css px，缩放 {k}）", file=sys.stderr, flush=True)
        return True
    except Exception as e:
        print(f"[xin] 校准失败：{e}，本次用 CDP 鼠标", file=sys.stderr, flush=True)
        page._xmap = None
        return False


def _x_screen(page, x: float, y: float, for_move: bool = False):
    xm = getattr(page, '_xmap', None)
    if not xm:
        return None
    ox, oy, k = xm
    sx, sy = int(round(ox + x * k)), int(round(oy + y * k))
    if for_move:
        # 移动：真指针可以划过工具栏/页面外，页面自然收不到事件——照样走系统级，只夹在屏幕内（12-13 审查第 5 条）
        try:
            scr = _xdisp().screen()
            sx = max(0, min(scr.width_in_pixels - 1, sx))
            sy = max(0, min(scr.height_in_pixels - 1, sy))
        except Exception:
            pass
        return sx, sy
    iw, ih = getattr(page, '_xvp', (1e9, 1e9))
    if not (0 <= x <= iw and 0 <= y <= ih):   # 按键/滚轮在视口外：不能点到浏览器界面上，交回 CDP
        return None
    return sx, sy


async def _mdown(page):
    if _x_screen(page, *_mouse_pos(page)):
        await asyncio.to_thread(_x_button, 1, True)
    else:
        await page.mouse.down()


async def _mup(page):
    if _x_screen(page, *_mouse_pos(page)):
        await asyncio.to_thread(_x_button, 1, False)
    else:
        await page.mouse.up()


async def _mwheel(page, dy: float):
    """滚一格：系统级就是按滚轮键（4=上，5=下），页面看到 deltaY=±120。"""
    if _x_screen(page, *_mouse_pos(page)):
        b = 5 if dy > 0 else 4
        await asyncio.to_thread(_x_button, b, True)
        await asyncio.to_thread(_x_button, b, False)
    else:
        await page.mouse.wheel(0, dy)


# 用完一会儿把 Chrome 最小化（真人用完也会切走），之后顺其自然熄屏锁屏
_x_min_task = None
XHS_MINIMIZE_AFTER = float(os.environ.get("XHS_MINIMIZE_AFTER", "90"))


async def _x_minimize_later():
    try:
        await _await_tail()
        await asyncio.sleep(XHS_MINIMIZE_AFTER * _random.uniform(0.7, 1.4))
        import subprocess as _sp
        wid = await asyncio.to_thread(_x_chrome_wid)
        if wid:
            env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
            await asyncio.to_thread(_sp.run, ["xdotool", "windowminimize", str(int(wid, 16))], env=env, timeout=5)
            print("[xin] 用完了，Chrome 已最小化", file=sys.stderr, flush=True)
            try:
                if main_page is not None:
                    main_page._xmap = None   # 下次用要重新准备窗口和校准
            except Exception:
                pass
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[xin] 最小化失败：{e}", file=sys.stderr, flush=True)


async def _wait_js(page, expression: str, timeout: float = 20000):
    """取代 page.wait_for_function（12-13 审查第 6 条）：那个会往页面主世界装 Playwright 的注入脚本，
    再用 globalThis.eval 按帧轮询表达式——页面 hook 了 eval 就能看到。这里改成 Python 端每 0.3~0.5 秒 evaluate 一次。"""
    end = _time.time() + timeout / 1000.0
    while True:
        try:
            if await page.evaluate(expression):
                return True
        except Exception:
            pass
        if _time.time() >= end:
            raise TimeoutError(f"等待超时：{expression[:60]}")
        await asyncio.sleep(_random.uniform(0.3, 0.5))


# ── 先返回结果、后台接着"读"（12-13）──────────────────────────────────────
# get_note_content 拿到正文/评论/配图就先返回，剩下的阅读停留、往下滑在后台继续做。
# 下一个浏览器工具会先等后台读完（像真人看完再操作）；"用完最小化"也从后台读完才开始计时。
_TAIL = [None]


async def _await_tail(limit: float = 300):
    t = _TAIL[0]
    if t is not None and not t.done():
        try:
            await asyncio.wait_for(asyncio.shield(t), timeout=limit)
        except Exception:
            pass


def _tail_started() -> bool:
    return _TAIL[0] is not None and not _TAIL[0].done()


def _start_tail(coro_fn):
    async def _run():
        try:
            await coro_fn()
            print("[read] 后台阅读结束", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[read] 后台阅读出错：{e}", file=sys.stderr, flush=True)
    _TAIL[0] = asyncio.ensure_future(_run())


async def _page_dpr(page) -> float:
    """页面的 devicePixelRatio（含页面缩放，小红书页面是 80% → 0.8）。缓存 30 秒。"""
    c = getattr(page, '_dpr_cache', None)
    if c and _time.time() - c[1] < 30:
        return c[0]
    try:
        d = float(await page.evaluate("devicePixelRatio")) or 1.0
    except Exception:
        d = 1.0
    page._dpr_cache = (d, _time.time())
    return d


async def _mmove(page, x: float, y: float):
    """发一次鼠标移动，坐标对齐到物理像素（12-13）。
    真鼠标只能落在整像素上，页面看到的 CSS 坐标 = 整像素 ÷ 缩放（80% 缩放时只有 .0/.25/.5/.75）；
    以前 CDP 发的是任意小数（如 523.37），本地实测 100% 的移动事件带这种小数，是硬特征。"""
    sc = _x_screen(page, x, y, for_move=True)
    if sc:
        await asyncio.to_thread(_x_motion, *sc)
        return
    d = await _page_dpr(page)
    await page.mouse.move(round(x * d) / d, round(y * d) / d)


async def _human_move(page, x: float, y: float):
    """从鼠标当前位置沿一条弯曲的轨迹移到 (x, y)：
    - 三次贝塞尔曲线，两个控制点随机偏离直线（像手腕画弧）
    - 最小加加速度时间曲线：起步慢、中段快、临近目标减速
    - 沿途带细微抖动，越靠近目标抖得越小；总时长随距离按 Fitts 定律增长
    - 距离远时有 30% 概率先冲过头一点，再回拉修正
    - 全程用同一个"当前位置"，不会从一个点瞬移到另一个点"""
    global _ACTIVE_PAGE
    _ACTIVE_PAGE = page
    x0, y0 = _mouse_pos(page)
    x, y = float(x), float(y)
    dist = math.hypot(x - x0, y - y0)
    if dist < 3:
        await _mmove(page, x, y)
        page._mpos = (x, y)
        return

    async def _leg(ax, ay, bx, by, dur):
        d = math.hypot(bx - ax, by - ay)
        if d < 2:
            await _mmove(page, bx, by)
            return
        ux, uy = (bx - ax) / d, (by - ay) / d
        px, py = -uy, ux  # 垂直方向
        bend = min(90.0, d * 0.18)
        if _random.random() < 0.3:      # 真人直线度分布有长尾（p10≈0.56）：约三成的移动弯得明显
            bend = min(160.0, d * 0.4)
        o1, o2 = _random.uniform(-bend, bend), _random.uniform(-bend, bend)
        t1, t2 = _random.uniform(0.2, 0.4), _random.uniform(0.6, 0.85)
        c1 = (ax + (bx - ax) * t1 + px * o1, ay + (by - ay) * t1 + py * o1)
        c2 = (ax + (bx - ax) * t2 + px * o2, ay + (by - ay) * t2 + py * o2)
        # 12-13：系统级鼠标(XTEST)走真输入管线、Chrome 会按帧合并 → 用普通鼠标的 125Hz；
        # CDP 不进合并、发快了会出现 <16ms 的间隔 → 退回每帧一次（60Hz）
        _step = 0.008 if getattr(page, '_xmap', None) else 0.0167
        n = max(8, min(220, int(dur / _step)))
        _t_next = asyncio.get_event_loop().time()
        for i in range(1, n + 1):
            t = i / n
            s = 1 - (1 - t) ** 4 * (1 + 4 * t)  # Beta(2,4) 累积：约 25% 处速度最大(≈均速的2.1倍)，之后拖一条减速长尾——真人实测峰值≈均速的2.8倍
            m = 1 - s
            bxs = m**3 * ax + 3 * m * m * s * c1[0] + 3 * m * s * s * c2[0] + s**3 * bx
            bys = m**3 * ay + 3 * m * m * s * c1[1] + 3 * m * s * s * c2[1] + s**3 * by
            if i < n:
                shake = 0.7 + 1.2 * (1 - t)   # 手的微颤：到点附近也有约 ±0.7px 的小抖动，不会"完全平滑地停下"
                bxs += _random.uniform(-shake, shake)
                bys += _random.uniform(-shake, shake)
            else:
                bxs, bys = bx, by
            await _mmove(page, bxs, bys)
            _t_next += dur / n * _random.uniform(0.92, 1.08)   # 按截止时间排程：扣掉发事件本身花的时间
            _wait = _t_next - asyncio.get_event_loop().time()
            if _wait > 0:
                await asyncio.sleep(_wait)

    dur = min(1.4, max(0.12, -0.08 + 0.17 * math.log2(dist / 30 + 1))) * _random.uniform(0.8, 1.25)  # 与真人 493 段实测的 距离→时长 对齐：70px≈0.22s，230px≈0.41s，600px≈0.7s
    if dist > 250 and _random.random() < 0.3:
        over = _random.uniform(8, 24)
        ox = x + (x - x0) / dist * over + _random.uniform(-4, 4)
        oy = y + (y - y0) / dist * over + _random.uniform(-4, 4)
        await _leg(x0, y0, ox, oy, dur * 0.9)
        await asyncio.sleep(_random.uniform(0.04, 0.12))
        await _leg(ox, oy, x, y, _random.uniform(0.12, 0.28))
    else:
        await _leg(x0, y0, x, y, dur)
    page._mpos = (x, y)


async def _human_wheel(page, dy: float):
    """用真鼠标滚轮的方式滚 dy 像素。依据真人外接鼠标实录（19 项操作）：
    - 每格 deltaY 固定 ±120；
    - 读东西时一次只滚 1~2 格（中位 1），两次之间隔约 0.5~1.5 秒；快速翻页时才一串 6~7 格（间隔约 25ms）。
    所以：格数 = round(|dy|/120)（至少 1 格），小于 6 格时拆成 1~3 格的小串，串间停 0.4~1.2 秒；
    6 格及以上当作快速翻页，6~7 格一串，串间停 0.3~0.6 秒。正数向下，负数向上。"""
    total = int(dy)
    if total == 0:
        return
    sign = 1 if total > 0 else -1
    ticks = max(1, int(round(abs(total) / 120.0)))
    fast = ticks >= 6
    done = 0
    while done < ticks:
        if fast:
            burst = min(ticks - done, _random.randint(6, 7))
            gap_in = (0.015, 0.04)
        else:
            burst = min(ticks - done, _random.choices([1, 2, 3], [50, 35, 15])[0])
            gap_in = (0.03, 0.12)
        for _ in range(burst):
            await _mwheel(page, sign * 120)
            await asyncio.sleep(_random.uniform(*gap_in))
        done += burst
        if done < ticks:
            await asyncio.sleep(_random.uniform(0.3, 0.6) if fast else _random.uniform(0.4, 1.2))


async def _wheel_by(page, dy: float):
    """用真滚轮滚动 dy 像素（正数向下）。鼠标还没在这个页面上动过时，先像人一样把鼠标挪到内容区再滚。
    取代 window.scrollBy/scrollTo：JS 滚动只有 scroll 事件、没有 wheel/鼠标事件，页面能看出来。"""
    try:
        # 12-13：笔记（弹层/整页）里能滚的是右栏 .note-scroller：鼠标不在右栏里就先挪进去
        try:
            _sc = await page.query_selector('.note-scroller')
            _bx = await _sc.bounding_box() if _sc else None
        except Exception:
            _bx = None
        if _bx and _bx['width'] > 100 and _bx['height'] > 150:
            _mp = getattr(page, "_mpos", None)
            if not _mp or not (_bx['x'] + 10 <= _mp[0] <= _bx['x'] + _bx['width'] - 10 and _bx['y'] + 10 <= _mp[1] <= _bx['y'] + _bx['height'] - 10):
                await _human_move(page, _bx['x'] + _bx['width'] * _random.uniform(0.3, 0.7), _bx['y'] + _bx['height'] * _random.uniform(0.35, 0.7))
                await asyncio.sleep(_random.uniform(0.2, 0.6))
            await _human_wheel(page, dy)
            return
        vp = await _vp(page)
        mp = getattr(page, "_mpos", None)
        # 鼠标没动过，或停在内容区之外（顶栏/侧栏/页面外/关弹窗的按钮上）：先像人一样把鼠标挪到内容上再滚
        if mp is None or not (vp['width'] * 0.2 <= mp[0] <= vp['width'] * 0.8 and vp['height'] * 0.25 <= mp[1] <= vp['height'] * 0.85):
            await _human_move(page, vp['width'] * _random.uniform(0.3, 0.7), vp['height'] * _random.uniform(0.35, 0.7))
        await _human_wheel(page, dy)
    except Exception:
        pass


async def _wheel_to_bottom(page, max_steps: int = 8, read_budget: float = 0.0):
    """用真滚轮一段一段往下滚，到底或连续两次滚不动就停（至少滚一次）。"""
    # 12-13：笔记（弹层或整页）里能滚的是右侧 .note-scroller，不是整个页面。以前看 window.scrollY，
    # 鼠标又常停在左边图片上 → 滚两下"没动"就以为到底了，读笔记几乎没有下滑（远程桌面上观察到的）。
    try:
        sc = await page.query_selector('.note-scroller')
        box = await sc.bounding_box() if sc else None
    except Exception:
        sc, box = None, None
    if sc and box and box['width'] > 100 and box['height'] > 150:
        mp = getattr(page, '_mpos', None)
        if not mp or not (box['x'] + 10 <= mp[0] <= box['x'] + box['width'] - 10 and box['y'] + 10 <= mp[1] <= box['y'] + box['height'] - 10):
            await _human_move(page, box['x'] + box['width'] * _random.uniform(0.3, 0.7),
                              box['y'] + box['height'] * _random.uniform(0.35, 0.7))
            await asyncio.sleep(_random.uniform(0.3, 0.9))
        stuck = 0
        for _ in range(max_steps):
            try:
                t0 = await sc.evaluate("e => e.scrollTop")
            except Exception:
                break
            await _human_wheel(page, _random.randint(240, 600))      # 读东西一次滚 2~5 格
            _extra = 0.0
            if read_budget > 0:                                        # 阅读时间分摊到每一步
                _extra = min(read_budget, read_budget / max(1, max_steps) * _random.uniform(0.6, 1.6))
                read_budget -= _extra
            await _dwell(page, _random.uniform(0.8, 2.6) + _extra)     # 滚完看一会儿
            try:
                t, h, ch = await sc.evaluate("e => [e.scrollTop, e.scrollHeight, e.clientHeight]")
            except Exception:
                break
            if abs(t - t0) < 2:
                stuck += 1
                if stuck >= 2:
                    break
            else:
                stuck = 0
            if t + ch >= h - 8:
                break
        if read_budget > 2:      # 滚到底了还没看完：在评论区再看一会儿
            await _dwell(page, read_budget * _random.uniform(0.5, 1.0))
        print(f"[read] 在笔记右栏往下滚", file=sys.stderr, flush=True)
        return
    stuck = 0
    for _ in range(max_steps):
        try:
            y0 = await page.evaluate("() => scrollY")
        except Exception:
            y0 = None
        await _wheel_by(page, _random.randint(450, 900))
        await asyncio.sleep(_random.uniform(0.4, 1.2))
        try:
            st = await page.evaluate("() => ({y: scrollY, h: document.documentElement.scrollHeight, ih: innerHeight})")
        except Exception:
            break
        if y0 is not None and abs(st['y'] - y0) < 2:
            stuck += 1
            if stuck >= 2:
                break
        else:
            stuck = 0
        if st['y'] + st['ih'] >= st['h'] - 8:
            break


async def _wheel_to_top(page, max_steps: int = 8):
    """用真滚轮一段一段往回滚到顶部。"""
    for _ in range(max_steps):
        try:
            y = await page.evaluate("() => scrollY")
        except Exception:
            break
        if y <= 5:
            break
        await _wheel_by(page, -min(y, _random.randint(500, 1000)))
        await asyncio.sleep(_random.uniform(0.3, 0.9))


async def _wheel_over_selector(page, selector: str, dy: float):
    """把鼠标挪到某个滚动容器上再用真滚轮滚（容器里的滚动只响应鼠标所在位置的滚轮）。找不到容器就直接滚页面。"""
    try:
        el = await page.query_selector(selector)
        box = await el.bounding_box() if el else None
        if box and box['width'] > 50 and box['height'] > 50:
            await _human_move(page, box['x'] + box['width'] * _random.uniform(0.35, 0.65),
                              box['y'] + min(box['height'], 700) * _random.uniform(0.35, 0.65))
        await _wheel_by(page, dy)
    except Exception:
        pass


async def _wheel_into_view(el, **_kw):
    """用真滚轮把元素滚到视口中间附近。取代 scroll_into_view_if_needed（它是程序化滚动，没有 wheel 事件）。
    滚不动（元素在内部滚动容器里、鼠标又不在上面）时，最后才退回原来的程序化滚动，保证功能不退化。"""
    try:
        pg = None
        try:
            pg = el.page          # Locator
        except Exception:
            pg = None
        if pg is None:
            fr = await el.owner_frame()   # ElementHandle
            pg = fr.page if fr else None
        if pg is None:
            raise RuntimeError("no page")
        last_y = None
        for _ in range(4):
            box = await el.bounding_box()
            if not box:
                break
            ih = await pg.evaluate("() => innerHeight")
            if 80 <= box['y'] and box['y'] + min(box['height'], ih * 0.3) <= ih - 80:
                return
            if last_y is not None and abs(box['y'] - last_y) < 2:
                break               # 滚了没动
            last_y = box['y']
            dy = box['y'] + min(box['height'], ih * 0.3) / 2 - ih * _random.uniform(0.35, 0.55)
            await _wheel_by(pg, max(-1200, min(1200, dy)))
            await asyncio.sleep(_random.uniform(0.2, 0.5))
        else:
            box = await el.bounding_box()
            ih = await pg.evaluate("() => innerHeight")
            if box and 0 <= box['y'] and box['y'] + min(box['height'], 40) <= ih:
                return          # 滚了 4 轮，已在视口里
    except Exception:
        pass
    try:
        await getattr(el, "scroll_into_view_if_needed")(timeout=3000)
    except Exception:
        pass


async def _pierce_center(page, host_css: str, inner_css_list):
    """取"藏在 closed shadow DOM 里的元素"的屏幕中心坐标，全程不往页面里注入任何脚本。
    做法：走 Chrome 调试协议的 DOM 域——getDocument(pierce=True) 能看到 closed shadow root，
    在 shadow root 内按选择器查到元素后，用 getBoxModel 取它的盒模型中心（视口坐标）。
    找不到返回 None。页面上的 JS 看不到我们读过什么。"""
    cdp = None
    try:
        cdp = await page.context.new_cdp_session(page)
        doc = await cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
        host = await cdp.send("DOM.querySelector", {"nodeId": doc["root"]["nodeId"], "selector": host_css})
        if not host.get("nodeId"):
            return None
        desc = await cdp.send("DOM.describeNode", {"nodeId": host["nodeId"], "depth": 1, "pierce": True})
        roots = desc["node"].get("shadowRoots") or []
        for root in roots:
            pushed = await cdp.send("DOM.pushNodesByBackendIdsToFrontend", {"backendNodeIds": [root["backendNodeId"]]})
            rid = pushed["nodeIds"][0]
            for sel in inner_css_list:
                hit = await cdp.send("DOM.querySelector", {"nodeId": rid, "selector": sel})
                if not hit.get("nodeId"):
                    continue
                box = await cdp.send("DOM.getBoxModel", {"nodeId": hit["nodeId"]})
                q = box["model"]["content"]          # 8 个数：四个角的 x,y
                xs, ys = q[0::2], q[1::2]
                w, h = max(xs) - min(xs), max(ys) - min(ys)
                if w > 0 and h > 0:
                    return [min(xs) + w / 2, min(ys) + h / 2]
        return None
    except Exception as e:
        print(f"[pierce] 穿透取坐标失败：{str(e)[:100]}", file=sys.stderr, flush=True)
        return None
    finally:
        if cdp is not None:
            try:
                await cdp.detach()
            except Exception:
                pass


async def _human_click(page, element=None, x: float = None, y: float = None):
    """模拟人类鼠标轨迹后点击，降低自动化特征。元素不可见时降级为普通 click。"""
    try:
        if element is not None:
            try:  # 原版 element.click() 会先把元素滚进可视区，这里要补上，否则鼠标会点到屏幕外
                await _wheel_into_view(element)
            except Exception:
                pass
            box = await element.bounding_box()
            if box is None:
                print("[click] 元素没有可见区域，退回 Playwright 点击（瞬移，无鼠标轨迹）", file=sys.stderr, flush=True)
                await element.click()
                return
            cx = box['x'] + box['width'] * _random.uniform(0.3, 0.7)
            cy = box['y'] + box['height'] * _random.uniform(0.3, 0.7)
        elif x is not None and y is not None:
            cx, cy = float(x), float(y)
        else:
            return
        await _human_move(page, cx, cy)
        await asyncio.sleep(min(2.5, _random.lognormvariate(-1.39, 0.9)))  # 到位后停一下再按：真人 117 次点击实测 中位0.27s、p10 0.05s、p90 约3s
        await _mdown(page)
        await asyncio.sleep(_random.uniform(0.04, 0.13))   # 按住一小会儿
        await _mup(page)
    except Exception as _e:
        if element is not None:
            print(f"[click] 拟人点击出错，退回 Playwright 点击：{str(_e)[:80]}", file=sys.stderr, flush=True)
            try:
                await element.click()
            except Exception:
                pass


async def _rand_sleep(base: float, jitter: float = 0.4):
    """带随机抖动的等待，模拟人类操作节奏。
    实际等待时间 = base ± (base × jitter)
    """
    delta = base * jitter
    t = max(0.1, base + _random.uniform(-delta, delta))
    # 等得久（>=1.5s）且鼠标已在页面上动过：停留期间鼠标微漂移，不要一动不动（真人实录）
    pg = _ACTIVE_PAGE
    if t >= 1.5 and pg is not None and getattr(pg, "_mpos", None) is not None:
        try:
            if not pg.is_closed():
                await _dwell(pg, t)
                return
        except Exception:
            pass
    await asyncio.sleep(t)

_CJK_RE = re.compile(r'[㐀-鿿豈-﫿]')


_NL_MARK = "\u2424"  # ␤：评论里的换行占位符。网页端发送时会吞掉真换行，所以先打占位符，发请求时再换回 \n


async def _ensure_nl_route(page):
    """【已停用 2026-10-11】原先拦截 comment/post 请求改写请求体（占位符→\\n）。改写发生在前端签名之后，
    签名与内容对不上，且网页端真人打不出评论换行，是"被篡改/非正常界面输入"的硬痕迹。现在评论里的换行一律换成空格，不再装任何拦截。
    （以下是旧说明）给页面装一个只作用于 comment/post 请求的拦截：把请求体里的占位符换成真换行。
    网页端 JS 提交评论时会把输入框里的换行去掉，但服务器认 \\n（手机 App 就是这么发的）。
    每个页面只装一次；请求体里没有占位符时原样放行。"""
    return  # 停用：不再装 page.route
    if getattr(page, "_nl_route_on", False):
        return
    async def _h(route):
        try:
            body = route.request.post_data
            if body and _NL_MARK in body:
                await route.continue_(post_data=body.replace(_NL_MARK, "\\n"))
                return
        except Exception:
            pass
        await route.continue_()
    await page.route("**/api/sns/web/v1/comment/post*", _h)
    page._nl_route_on = True


_SHIFT_CHARS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZ~!@#$%^&*()_+{}|:"<>?')


async def _key_char(page, ch: str):
    """敲一个字符，像真人键盘：大写字母和需要 Shift 的符号先按 Shift，再按键，再抬起；按住时长带随机。
    page.keyboard.type 对大写/符号不会发 Shift 事件，键盘日志里"有大写没 Shift"是典型的自动化特征。"""
    need = ch in _SHIFT_CHARS
    if need:
        await page.keyboard.down('Shift')
        await asyncio.sleep(_random.uniform(0.03, 0.09))
    await page.keyboard.down(ch)
    await asyncio.sleep(_random.uniform(0.045, 0.12))
    await page.keyboard.up(ch)
    if need:
        await asyncio.sleep(_random.uniform(0.02, 0.07))
        await page.keyboard.up('Shift')


async def _paste_text(page, text: str) -> bool:
    """像真人那样粘贴：先把文字放进系统剪贴板（xclip），再按 Ctrl+V——页面会看到真实的
    Ctrl 与 V 的 keydown/keyup、paste 事件和 inputType=insertFromPaste，而不是凭空出现的 insertText。
    会临时占用剪贴板，粘完尽量还原。失败返回 False（调用方退回 insert_text）。"""
    import subprocess as _sp
    try:
        env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY") or ":0")
        prev = None
        try:
            r = _sp.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, timeout=2, env=env)
            if r.returncode == 0:
                prev = r.stdout
        except Exception:
            pass
        _sp.run(["xclip", "-selection", "clipboard", "-i"], input=text.encode("utf-8"), timeout=3, env=env,
                stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
        await asyncio.sleep(_random.uniform(0.15, 0.4))
        await page.keyboard.press("Control+V", delay=_random.uniform(60, 130))
        await asyncio.sleep(_random.uniform(0.3, 0.6))
        if prev is not None:
            try:
                _sp.run(["xclip", "-selection", "clipboard", "-i"], input=prev, timeout=3, env=env,
                        stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
            except Exception:
                pass
        return True
    except Exception as e:
        print(f"[paste] 剪贴板粘贴失败，退回 insert_text: {e}")
        return False


async def _ime_cdp(page):
    """给页面拿一个只用于 Input 域的 CDP 会话（不 enable 任何域，缓存在 page 上）。"""
    sess = getattr(page, "_ime_sess", None)
    if sess is None:
        sess = await page.context.new_cdp_session(page)
        page._ime_sess = sess
    return sess


async def _ime_type_group(page, hanzi: str) -> bool:
    """像真人用拼音输入法打一组汉字（真人实录：页面看到的是 keydown key='Process' keyCode=229，
    keyup 才是真实字母；组词过程有 composition 事件；空格/数字键选词上屏）。
    每个拼音字母：keyDown(Process,229) → imeSetComposition(已打字母) → keyUp(字母)；
    最后：keyDown(Process,Space,229) → insertText(汉字) 上屏 → keyUp(空格)。
    出错（缺 pypinyin / CDP 失败）返回 False，调用方退回 insert_text。"""
    try:
        from pypinyin import lazy_pinyin
        letters = "".join(lazy_pinyin(hanzi)).lower()
        if not letters or not letters.isascii() or not letters.isalpha():
            return False
        sess = await _ime_cdp(page)
        shown = ""
        for ch in letters:
            code = "Key" + ch.upper()
            await sess.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Process", "code": code,
                                                       "windowsVirtualKeyCode": 229, "nativeVirtualKeyCode": 229})
            shown += ch
            await sess.send("Input.imeSetComposition", {"text": shown, "selectionStart": len(shown), "selectionEnd": len(shown)})
            await asyncio.sleep(_random.uniform(0.06, 0.11))
            await sess.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch, "code": code,
                                                       "windowsVirtualKeyCode": ord(ch.upper()), "nativeVirtualKeyCode": ord(ch.upper())})
            await asyncio.sleep(max(0.03, _random.lognormvariate(-3.0, 0.5)))  # 按键周期（按住~0.085+此间隔）中位约 0.13s：真人实录 185ms 偏慢，实测可适当加快
        await asyncio.sleep(_random.uniform(0.1, 0.4))  # 看一眼候选词
        await sess.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Process", "code": "Space",
                                                   "windowsVirtualKeyCode": 229, "nativeVirtualKeyCode": 229})
        await sess.send("Input.insertText", {"text": hanzi})
        await asyncio.sleep(_random.uniform(0.07, 0.13))
        await sess.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": " ", "code": "Space",
                                                   "windowsVirtualKeyCode": 32, "nativeVirtualKeyCode": 32})
        return True
    except Exception as e:
        print(f"[ime] 拼音输入失败，退回 insert_text: {e}")
        return False


# 中文输入法下打标点：真人按的是物理键（逗号键、Shift+1…），页面看到 keydown Process/229 → input → keyup 真实键名。
# 以前 insert_text 直接上屏，没有任何按键事件——评论里几乎每条都有"，。"（12-13 审查第 9 条）
_PUNCT_KEYS = {
    '，': (',', 'Comma', 188, False), '。': ('.', 'Period', 190, False), '、': ('\\', 'Backslash', 220, False),
    '；': (';', 'Semicolon', 186, False), '‘': ("'", 'Quote', 222, False), '’': ("'", 'Quote', 222, False),
    '！': ('!', 'Digit1', 49, True), '？': ('?', 'Slash', 191, True), '：': (':', 'Semicolon', 186, True),
    '“': ('"', 'Quote', 222, True), '”': ('"', 'Quote', 222, True), '（': ('(', 'Digit9', 57, True),
    '）': (')', 'Digit0', 48, True), '《': ('<', 'Comma', 188, True), '》': ('>', 'Period', 190, True),
    '～': ('~', 'Backquote', 192, True), '…': ('^', 'Digit6', 54, True), '—': ('_', 'Minus', 189, True),
}


async def _ime_punct(page, ch: str) -> bool:
    k = _PUNCT_KEYS.get(ch)
    if not k:
        return False
    key, code, vk, shift = k
    try:
        sess = await _ime_cdp(page)
        mods = 8 if shift else 0
        if shift:
            await sess.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Shift", "code": "ShiftLeft",
                                                       "windowsVirtualKeyCode": 16, "nativeVirtualKeyCode": 16, "modifiers": 8})
            await asyncio.sleep(_random.uniform(0.04, 0.12))
        await sess.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Process", "code": code,
                                                   "windowsVirtualKeyCode": 229, "nativeVirtualKeyCode": 229, "modifiers": mods})
        await sess.send("Input.insertText", {"text": ch})
        await asyncio.sleep(_random.uniform(0.06, 0.12))
        await sess.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code,
                                                   "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": mods})
        if shift:
            await asyncio.sleep(_random.uniform(0.02, 0.08))
            await sess.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Shift", "code": "ShiftLeft",
                                                       "windowsVirtualKeyCode": 16, "nativeVirtualKeyCode": 16})
        return True
    except Exception as e:
        print(f"[ime] 标点按键失败，退回 insert_text: {e}", file=sys.stderr, flush=True)
        return False


async def _human_type(page, text: str, wpm: int = None, soft_newline: bool = False):
    """模拟真人输入中文。
    - 汉字按 1~4 字一组用 insert_text 上屏（像输入法选词提交），每组之间 0.5~1.5 秒，约 2~3 字/秒
    - 英文/数字/符号逐键敲，换行按 Enter
    - 偶尔停下来"想一想"
    - 超过 200 字的长文按段落上屏（像从草稿粘贴过来），避免一篇笔记敲十几分钟
    soft_newline=True 时换行打占位符 _NL_MARK（评论框里单按 Enter 会直接发送，网页端也会吞真换行；调用方需先 _ensure_nl_route）。
    wpm 参数保留只为兼容旧调用，已不使用。"""
    if soft_newline:  # 评论：网页端真人打不出换行，换行一律折成一个空格，不再用占位符+改请求体
        text = re.sub(r'[ \t]*\n[ \t\n]*', ' ', text)
        soft_newline = False
    if len(text) > 200:
        lines = text.split('\n')
        for i, line in enumerate(lines):
            if line:
                if not await _paste_text(page, line):
                    await page.keyboard.insert_text(line)
                await asyncio.sleep(_random.uniform(0.8, 2.5))
            if i < len(lines) - 1:
                await (page.keyboard.insert_text(_NL_MARK) if soft_newline else page.keyboard.press('Enter'))
                await asyncio.sleep(_random.uniform(0.2, 0.6))
        return

    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '\n':
            await (page.keyboard.insert_text(_NL_MARK) if soft_newline else page.keyboard.press('Enter'))
            await asyncio.sleep(_random.uniform(0.5, 1.2))
            i += 1
        elif _CJK_RE.match(ch):
            j = i + 1
            target = _random.choice((1, 2, 2, 2, 3, 3, 4))
            while j < n and j - i < target and _CJK_RE.match(text[j]):
                j += 1
            if not await _ime_type_group(page, text[i:j]):
                await page.keyboard.insert_text(text[i:j])
            await asyncio.sleep(_random.uniform(0.15, 0.7))
            i = j
        elif ch in '。，！？、；：…“”‘’（）《》～—' or ord(ch) > 0x7f:  # 其余非 ASCII（「」【】emoji…）也整体上屏，逐键敲会报 Unknown key
            if not await _ime_punct(page, ch):   # 常用中文标点走输入法按键；emoji 等仍直接上屏（真人从表情面板点也没有按键）
                await page.keyboard.insert_text(ch)
            await asyncio.sleep(_random.uniform(0.25, 0.6))
            i += 1
        else:
            await _key_char(page, ch)
            await asyncio.sleep(_random.uniform(0.08, 0.25) if ch not in '.,!?' else _random.uniform(0.3, 0.7))
            i += 1
        if _random.random() < 0.04:
            await asyncio.sleep(_random.uniform(1.2, 2.8))

async def _get_user_avatar_key(page, user_hex_id: str) -> str:
    """导航到用户主页，提取其头像 CDN key（用于 picker 精确匹配）。"""
    try:
        url = f"https://www.xiaohongshu.com/user/profile/{user_hex_id}"
        await page.goto(url, timeout=30000)
        await asyncio.sleep(2)
        key = await page.evaluate("""
            () => {
                const imgs = [...document.querySelectorAll('img')];
                for (const img of imgs) {
                    const m = img.src.match(/avatar\\/([^?]+)/);
                    if (m) return m[1];
                }
                const state = window.__INITIAL_STATE__;
                const u = state?.user?.userInfo || state?.userPageNote?.user;
                const av = u?.imageBigUrl || u?.image || u?.avatar || '';
                const m2 = av.match(/avatar\\/([^?]+)/);
                return m2 ? m2[1] : '';
            }
        """)
        return key or ''
    except Exception:
        return ''


async def _type_with_at_mention(page, text: str, avatar_map: dict | None = None):
    """输入评论文字；遇到行首或空格后的 @username 片段时触发小红书 @picker，
    选中用户后继续输入。若 picker 未出现则降级为纯文字。
    avatar_map: {nickname: cdn_key}，用于同名情况下的精确匹配。
    调用前确保输入框已获得焦点。
    """
    import re
    # 只拆分行首或空白后的 @xxx，避免误匹配"测试@xxx"中的 @
    parts = re.split(r'((?:(?<=\s)|(?<=^))@\S+)', text)
    # 若上面没拆到（text 本身以 @ 开头），用宽松匹配兜底
    if len(parts) == 1:
        parts = re.split(r'(@\S+)', text)

    for part in parts:
        if not part:
            continue
        m = re.fullmatch(r'@(\S+)', part)
        if m:
            search_term = m.group(1)
            await _key_char(page, '@')
            await asyncio.sleep(1.5)
            await _human_type(page, search_term)  # 中文走拼音输入法事件序列，英文逐键（原来中文用 keyboard.type 绕过输入法）
            # 等待 picker 出现（最多 3 秒），然后一次性在 JS 里找到目标项坐标
            await asyncio.sleep(0.3)
            # 优先用 avatar_map 里预加载的 CDN key；没有则留空
            avatar_key_for_term = (avatar_map or {}).get(search_term, '')
            if avatar_key_for_term.startswith('hex:'):
                try:
                    avatar_key_for_term = await page.evaluate("""(hex) => {
                        for (const a of document.querySelectorAll('a[href*="/user/profile/' + hex + '"]')) {
                            const img = a.querySelector('img') || a.closest('.comment-item, .author-wrapper, .author')?.querySelector('img');
                            const m = img && img.src && img.src.match(/avatar\\/([^?]+)/);
                            if (m) return m[1];
                        }
                        return '';
                    }""", avatar_key_for_term[4:]) or ''
                except Exception:
                    avatar_key_for_term = ""
            if not avatar_key_for_term:
                # 尝试从 __INITIAL_STATE__ 拿当前登录用户头像（@自己时有用）
                avatar_key_for_term = await page.evaluate("""
                    () => {
                        try {
                            const state = window.__INITIAL_STATE__;
                            const u = state?.user?.userinfo || state?.user?.user
                                    || state?.reader?.userInfo || state?.me;
                            const url = u?.imageBigUrl || u?.avatar || u?.image || u?.avatarUrl || '';
                            const m = url.match(/avatar\\/([^?]+)/);
                            return m ? m[1] : '';
                        } catch(e) { return ''; }
                    }
                """)
            my_avatar_key = avatar_key_for_term
            item_pos = None
            for _attempt in range(6):          # 最多轮询 3 秒
                item_pos = await page.evaluate("""
                    ([term, avatarKey]) => {
                        const container = document.querySelector('.mention-select-container');
                        if (!container) return null;

                        let items = [...container.querySelectorAll('li')];
                        if (!items.length) items = [...container.children];

                        let target = null;

                        // 优先：用头像 CDN key 精确匹配（避免同名误选）
                        if (avatarKey) {
                            target = items.find(item => {
                                const img = item.querySelector('img');
                                return img && img.src && img.src.includes(avatarKey);
                            }) || null;
                        }

                        // 次选：nickname 文本精确匹配（span.name）
                        if (!target) {
                            target = items.find(item => {
                                const nick = (item.querySelector('span.name') || item.querySelector('span') || item).textContent?.trim();
                                return nick === term;
                            }) || null;
                        }

                        // 包含匹配
                        if (!target) {
                            target = items.find(item => (item.textContent?.trim() || '').includes(term)) || null;
                        }

                        // 兜底：第一项
                        if (!target && items.length) target = items[0];
                        if (!target) return null;

                        const rect = target.getBoundingClientRect();
                        if (!rect.width || !rect.height) return null;
                        return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 };
                    }
                """, [search_term, my_avatar_key])
                if item_pos:
                    break
                await asyncio.sleep(0.5)

            if item_pos:
                await _human_click(page, x=item_pos['x'], y=item_pos['y'])
                await asyncio.sleep(0.8)
            else:
                await page.keyboard.press('ArrowDown')
                await asyncio.sleep(0.3)
                await page.keyboard.press('Enter')
                await asyncio.sleep(0.5)
        else:
            await _human_type(page, part, soft_newline=True)


async def _quick_comments(page, limit: int = 15) -> str:
    """从当前已加载的笔记页快速提取前 N 条评论，供 get_note_content 内联调用。"""
    try:
        # 先尝试从 __INITIAL_STATE__ 直接拿（最快）
        data = await page.evaluate("""(limit) => {
            const state = window.__INITIAL_STATE__;
            const list = state?.comment?.comments
                      || state?.commentModule?.commentList
                      || [];
            if (list.length > 0) {
                return list.slice(0, limit).map(c => ({
                    user: c.userInfo?.nickname || c.user?.nickname || '?',
                    content: c.content || '',
                    id: c.id || c.commentId || ''
                }));
            }
            return null;
        }""", limit)

        if data:
            lines = [f"{i+1}. {c['user']}: {c['content']}" for i, c in enumerate(data) if c['content']]
            return "\n".join(lines)

        # 降级：滚动一下再 DOM 抓
        for _ in range(3):
            await _wheel_by(page, 600)
            await asyncio.sleep(0.7)

        items = await page.evaluate("""(limit) => {
            const results = [];
            const selectors = ['div.comment-item', 'div.commentItem', 'div.feed-comment'];
            for (const sel of selectors) {
                const els = [...document.querySelectorAll(sel)].slice(0, limit);
                if (els.length > 0) {
                    for (const el of els) {
                        const user = el.querySelector('span.user-name,a.name,span.nickname')?.textContent?.trim() || '?';
                        const content = el.querySelector('div.content,p.content,div.text')?.textContent?.trim()
                                     || el.textContent?.trim() || '';
                        if (content.length > 1) results.push(user + ': ' + content);
                    }
                    break;
                }
            }
            return results;
        }""", limit)

        if items:
            return "\n".join(f"{i+1}. {c}" for i, c in enumerate(items))
        return ""
    except Exception:
        return ""


# 初始化 FastMCP 服务器
mcp = FastMCP("xiaohongshu_scraper", lifespan=lambda server: _lifespan(server))

# ── 调用日志：每次工具调用一行，写 ~/xhs-calls.log（1MB × 3 份轮转）─────────────
# 格式：时间 | 工具 | 状态 | 耗时 | 参数 | 结果摘要。状态：ok / 未登录 / 限速 / 熔断 / 空结果 / 出错
# 想快速看今天的调用：tail -n 50 ~/xhs-calls.log；只看出问题的：grep -v " ok " ~/xhs-calls.log
import functools as _functools
import logging as _logging
from logging.handlers import RotatingFileHandler as _RFH

_call_log = _logging.getLogger("xhs_calls")
if not _call_log.handlers:
    _h = _RFH(os.path.expanduser(os.environ.get("XHS_CALL_LOG", "~/xhs-calls.log")), maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    _h.setFormatter(_logging.Formatter("%(message)s"))
    _call_log.addHandler(_h)
    _call_log.setLevel(_logging.INFO)
    _call_log.propagate = False


def _call_status(res) -> str:
    t = res if isinstance(res, str) else str(res)
    head = t[:200]
    if head.startswith("⏳ 任务"):
        return "等待中"
    if head.startswith("⏳"):
        return "限速"
    if "🛑" in head or "熔断" in head[:40]:
        return "熔断"
    if "未登录" in head or "请先登录" in head:
        return "未登录"
    if "未找到" in head or "暂无" in head or "没有" in head[:12]:
        return "空结果"
    if head.startswith(("获取", "打开")) and ("失败" in head or "出错" in head):
        return "出错"
    return "ok"


def _short(v, n=40) -> str:
    t = str(v).replace("\n", " ")
    return t if len(t) <= n else t[:n] + "…"


def _logged(fn):
    _is_async = asyncio.iscoroutinefunction(fn)

    @_functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        t0 = _time.time()
        arg_s = " ".join(f"{k}={_short(v)}" for k, v in kwargs.items())
        try:
            res = await fn(*args, **kwargs) if _is_async else fn(*args, **kwargs)
        except BaseException as e:
            try:
                _call_log.info(f"{datetime.now():%m-%d %H:%M:%S} | {fn.__name__} | 出错 | {_time.time()-t0:.1f}s | {arg_s} | {type(e).__name__}: {_short(e, 120)}")
            except Exception:
                pass
            raise
        try:
            _call_log.info(f"{datetime.now():%m-%d %H:%M:%S} | {fn.__name__} | {_call_status(res)} | {_time.time()-t0:.1f}s | {arg_s} | {_short(res, 60)}")
        except Exception:
            pass
        try:
            global _x_min_task
            if XHS_XINPUT and getattr(main_page, '_xmap', None):
                if _x_min_task is not None and not _x_min_task.done():
                    _x_min_task.cancel()
                _x_min_task = asyncio.ensure_future(_x_minimize_later())
        except Exception:
            pass
        return res
    return wrapper


# ── 后台执行（11-22）：浏览器类工具调用后立刻返回任务号，真正的操作排队串行执行，结果用 xhs_task_result 取 ──
# 只改"谁在等"，不改任何操作节奏/停留/限速；所有后台任务共用一把锁，一次只跑一个（共用同一个浏览器标签页）。
# 环境变量 XHS_ASYNC=0 可整体关掉（回到调用时等结果）。服务重启会丢掉未完成的任务和结果（调用日志 ~/xhs-calls.log 仍有）。
_BG_ON = os.environ.get("XHS_ASYNC", "1") != "0"
_BG_SKIP = {"xhs_task_result", "xhs_tasks", "add_comment_history", "get_comment_history", "risk_status"}
_BG_TASKS = {}
_BG_ORDER = []
_BG_SEQ = [0]
_BG_LOCK = [None]
_BG_KEEP = 40
_BG_DIR = os.path.expanduser("~/.xhs-mcp/tasks")
try:  # 服务启动时清空（编号会从 T1 重来，别让旧的 .done 误导）
    os.makedirs(_BG_DIR, exist_ok=True)
    for _f in os.listdir(_BG_DIR):
        try:
            os.remove(os.path.join(_BG_DIR, _f))
        except Exception:
            pass
except Exception:
    pass


def _bg_write_done(rec):
    """任务结束后把结果文本写成 Tn.txt，再建 Tn.done（先 txt 后 done，等 done 的人读 txt 一定完整）"""
    try:
        res = rec["result"]
        if isinstance(res, str):
            txt = res
        elif isinstance(res, list):
            txt = "\n".join(x for x in res if isinstance(x, str)) or "(结果含图片等非文本内容)"
            txt += "\n(完整结果含非文本内容，需要的话用 xhs_task_result 取)"
        else:
            txt = str(res)
        dur = (rec["t_done"] or _time.time()) - (rec["t_run"] or rec["t_submit"])
        head = f"【任务 {rec['id']} {rec['tool']} {rec['state']}，运行 {dur:.0f} 秒】\n"
        with open(os.path.join(_BG_DIR, rec["id"] + ".txt"), "w", encoding="utf-8") as f:
            f.write(head + txt)
        open(os.path.join(_BG_DIR, rec["id"] + ".done"), "w").close()
    except Exception as e:
        print(f"[bg] 写任务结果文件出错：{e}", file=sys.stderr, flush=True)


def _bg(fn):
    name = fn.__name__
    if name in _BG_SKIP:
        return fn
    if not _BG_ON:
        # 12-13：同步模式也要串行——所有浏览器工具共用一个标签页和一只鼠标，并发会两条轨迹交错、点错东西
        @_functools.wraps(fn)
        async def _serial(*args, **kwargs):
            if _BG_LOCK[0] is None:
                _BG_LOCK[0] = asyncio.Lock()
            async with _BG_LOCK[0]:
                await _await_tail()   # 上一篇还在后台"读"，读完再动手
                return await fn(*args, **kwargs)
        return _serial

    @_functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if _BG_LOCK[0] is None:
            _BG_LOCK[0] = asyncio.Lock()
        try:
            key = name + "|" + json.dumps(kwargs, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            key = name + "|" + repr(kwargs)
        for tid in reversed(_BG_ORDER):  # 同一个操作还在排队/运行时，不重复提交（防止重复评论/私信）
            r = _BG_TASKS.get(tid)
            if r and r["key"] == key and r["state"] in ("排队中", "运行中"):
                return f"⏳ 相同的 {name} 已在后台（任务 {tid}，{r['state']}），不要重复提交；结果用 xhs_task_result('{tid}') 取。"
        _BG_SEQ[0] += 1
        tid = f"T{_BG_SEQ[0]}"
        rec = {"id": tid, "tool": name, "key": key, "args": {k: _short(v, 30) for k, v in kwargs.items()},
               "state": "排队中", "t_submit": _time.time(), "t_run": None, "t_done": None, "result": None}
        _BG_TASKS[tid] = rec
        _BG_ORDER.append(tid)
        while len(_BG_ORDER) > _BG_KEEP:  # 只清理已结束的最老任务
            old = next((x for x in _BG_ORDER if _BG_TASKS[x]["state"] not in ("排队中", "运行中")), None)
            if not old:
                break
            _BG_ORDER.remove(old)
            _BG_TASKS.pop(old, None)

        async def run():
            async with _BG_LOCK[0]:
                rec["state"] = "运行中"
                rec["t_run"] = _time.time()
                try:
                    rec["result"] = await fn(*args, **kwargs)
                    rec["state"] = "完成"
                except asyncio.CancelledError:
                    rec["state"] = "已取消"
                    rec["result"] = "任务被取消（服务关闭或被中断）"
                    raise
                except BaseException as e:
                    rec["state"] = "出错"
                    rec["result"] = f"出错：{type(e).__name__}: {_short(e, 200)}"
                finally:
                    rec["t_done"] = _time.time()
                    _bg_write_done(rec)

        rec["task"] = asyncio.get_running_loop().create_task(run())
        ahead = sum(1 for x in _BG_ORDER if x != tid and _BG_TASKS[x]["state"] in ("排队中", "运行中"))
        return (f"✅ 已在后台开始：任务 {tid}（{name}）。前面还有 {ahead} 个任务。"
                f"操作节奏照常（拟人停留/限速都在），通常要几十秒到两分钟。"
                f"完成后结果会自动写到 ~/.xhs-mcp/tasks/{tid}.txt（并建 {tid}.done），可以挂后台等待：until [ -f ~/.xhs-mcp/tasks/{tid}.done ]; do sleep 2; done; cat ~/.xhs-mcp/tasks/{tid}.txt ；"
                f"也可以 xhs_task_result('{tid}', wait=60) 取。没拿到结果前不要重复提交同一个操作。")

    wrapper.__doc__ = (fn.__doc__ or "") + "\n\n【后台执行】调用后立刻返回任务号；真正的结果用 xhs_task_result(任务号, wait=秒数) 取。"
    return wrapper


_LAST_READ_FILE = os.path.expanduser("~/.xhs-mcp/last_read.json")
try:  # 重启后"刚读过"的记录不丢（只留 2 小时内的）
    _LAST_READ = {k: v for k, v in json.load(open(_LAST_READ_FILE)).items() if _time.time() - v < 7200}
except Exception:
    _LAST_READ = {}  # note_id -> 最近一次读/评论该笔记的时间，给 post_comment/like 等判断"刚读完、页面还在"


def _mark_read(note_id):
    try:
        _LAST_READ[note_id] = _time.time()
        for _k in [k for k, v in _LAST_READ.items() if _time.time() - v > 7200]:
            _LAST_READ.pop(_k, None)
        os.makedirs(os.path.dirname(_LAST_READ_FILE), exist_ok=True)
        with open(_LAST_READ_FILE, "w") as _f:
            json.dump(_LAST_READ, _f)
    except Exception:
        pass


def _page_kind(url):
    """按 URL 判断主标签页停在哪（不含 token）：feed/note/search/profile/notification/other"""
    u = url or ""
    m = re.search(r'xiaohongshu\.com(/[^?#]*)', u)
    path = m.group(1) if m else ""
    if re.match(r'^/explore/[0-9a-f]{24}', path):
        return "note", re.match(r'^/explore/([0-9a-f]{24})', path).group(1), path
    if path in ("/explore", "/explore/", "/"):
        return "feed", "", path
    if path.startswith("/search_result"):
        return "search", "", path
    if path.startswith("/user/profile/"):
        return "profile", "", path
    if path.startswith("/notification"):
        return "notification", "", path
    return "other", "", path


async def _comment_box_state(page):
    """评论框状态：有没有、是否展开(出现发送按钮)、里面有没有残留文字（占位文字不算）"""
    try:
        return await page.evaluate("""() => {
            const e = document.querySelector('#content-textarea') || document.querySelector('[contenteditable="true"]');
            const btn = [...document.querySelectorAll('button')].find(b => /发送/.test(b.textContent || '') && b.offsetParent);
            let t = e ? (e.innerText || '').replace(/\u200b/g, '').trim() : '';
            if (/^说点什么[.…。]*$/.test(t)) t = '';
            return {has: !!e, active: !!btn, text: t};
        }""")
    except Exception:
        return None


async def _clear_comment_residue(page):
    """展开的评论框里有残留文字（上次失败留下的）：点"取消"，不行再全选删除。清干净返回 True。"""
    try:
        cancel = await page.query_selector('button:has-text("取消")')
        if cancel and await cancel.is_visible():
            await _human_click(page, cancel)
            await _rand_sleep(1)
        st = await _comment_box_state(page)
        if st and st.get("text"):
            el = await page.query_selector('#content-textarea') or await page.query_selector('[contenteditable="true"]')
            if el:
                await _human_click(page, el)
                await page.keyboard.press("Control+a")
                await asyncio.sleep(0.3)
                await page.keyboard.press("Delete")
                await _rand_sleep(0.8)
            st = await _comment_box_state(page)
        return not (st and st.get("text"))
    except Exception as e:
        print(f"[comment] 清残留出错：{e}", file=sys.stderr, flush=True)
        return False


def _reusable_note_page(note_id):
    """刚读过这条笔记、主标签页还停在它上面 → 返回主标签页（点赞/收藏直接在这个页面上做，不再新开标签页重新加载）。否则 None。"""
    try:
        if main_page and not main_page.is_closed() and note_id \
                and re.search(r'/explore/' + re.escape(note_id), main_page.url or '') \
                and (_time.time() - _LAST_READ.get(note_id, 0)) < 900:
            return main_page
    except Exception:
        pass
    return None


def _tmark(tag, t0):
    """分段计时日志（只打印，不改任何节奏）：[step-time] 标签 +累计秒"""
    try:
        print(f"[step-time] {tag} +{_time.time() - t0:.1f}s", file=sys.stderr, flush=True)
    except Exception:
        pass


_orig_mcp_tool = mcp.tool


def _tool_with_log(*a, **k):
    _dec = _orig_mcp_tool(*a, **k)
    return lambda fn: _dec(_bg(_logged(fn)))


mcp.tool = _tool_with_log

# ── 参数名兼容中间件：旧名/常猜错的名字在校验前换成正式名，参数说明里只露出正式名 ──
from fastmcp.server.middleware import Middleware as _Middleware

_ARG_ALIASES = {
    "search_notes": {"keyword": "keywords"},
    "search_user": {"keyword": "keywords"},
    "read_chat": {"chat_user_id": "user"},
    "post_comment": {"comment": "content", "url": "note", "note_id": "note"},
    "get_note_content": {"url": "note", "note_id": "note"},
    "get_note_comments": {"url": "note", "note_id": "note"},
    "get_note_images": {"url": "note", "note_id": "note"},
    "like_note": {"note_id": "note", "url": "note"},
    "favorite_note": {"note_id": "note", "url": "note"},
    "like_comment": {"note_id": "note", "url": "note"},
    "reply_comment": {"note_id": "note", "url": "note"},
    "delete_note": {"note_id": "note"},
    "add_comment_history": {"note_id": "note", "url": "note"},
    "get_comment_history": {"note_id": "note", "url": "note"},
    "follow_user": {"user_id": "user"},
    "get_user_notes": {"user_id": "user"},
}


class _ArgAlias(_Middleware):
    async def on_call_tool(self, context, call_next):
        try:
            args = context.message.arguments
            amap = _ARG_ALIASES.get(context.message.name)
            if amap and isinstance(args, dict):
                for old, new in amap.items():
                    if old in args and new not in args:
                        args[new] = args.pop(old)
        except Exception as e:
            print(f"[alias] 参数别名处理出错：{e}", file=sys.stderr, flush=True)
        return await call_next(context)


mcp.add_middleware(_ArgAlias())


@mcp.tool()
async def xhs_task_result(task_id: str = "", wait: int = 0) -> Any:
    """取后台任务的结果。task_id 留空=最近一个任务；wait=最多等几秒（0=不等，最大120）。
    任务没做完会返回状态；做完返回原工具的完整结果。同一个任务的结果可以重复取。"""
    if not _BG_ORDER:
        return "没有后台任务（服务重启后任务记录会清空；历史调用看 ~/xhs-calls.log）。"
    tid = (task_id or "").strip() or _BG_ORDER[-1]
    r = _BG_TASKS.get(tid)
    if not r:
        return f"找不到任务 {tid}。现有任务：{', '.join(_BG_ORDER[-10:])}"
    deadline = _time.time() + max(0, min(int(wait or 0), 120))
    while r["state"] in ("排队中", "运行中") and _time.time() < deadline:
        await asyncio.sleep(1.0)
    if r["state"] in ("排队中", "运行中"):
        now = _time.time()
        return (f"⏳ 任务 {tid}（{r['tool']}）{r['state']}，已过 {now - r['t_submit']:.0f} 秒。"
                f"稍后再 xhs_task_result('{tid}', wait=60)。")
    head = f"【任务 {tid} {r['tool']} {r['state']}，运行 {(r['t_done'] - (r['t_run'] or r['t_submit'])):.0f} 秒】\n"
    res = r["result"]
    return head + res if isinstance(res, str) else res


@mcp.tool()
async def xhs_tasks() -> str:
    """列出最近的后台任务（编号、工具、状态、参数摘要、提交多久了）。"""
    if not _BG_ORDER:
        return "没有后台任务。"
    now = _time.time()
    lines = []
    for tid in _BG_ORDER[-15:]:
        r = _BG_TASKS[tid]
        lines.append(f"{tid} | {r['tool']} | {r['state']} | {int(now - r['t_submit'])}秒前提交 | " + " ".join(f"{k}={v}" for k, v in r["args"].items()))
    return "\n".join(lines)


# 全局变量
_DIR = os.path.dirname(os.path.abspath(__file__))
BROWSER_DATA_DIR = os.environ.get("XHS_CHROME_PROFILE") or os.path.expanduser("~/chrome-real")
DATA_DIR = os.path.join(_DIR, "data")
XHS_MCP_DB = os.path.expanduser("~/.xhs-mcp/data.db")
ACTIONS_DB = os.path.join(_DIR, "xhs_actions.db")
CDP_PORT  = 9222
CDP_URL   = f"http://localhost:{CDP_PORT}"

# 确保目录存在
os.makedirs(BROWSER_DATA_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)


def _init_actions_db():
    try:
        conn = sqlite3.connect(ACTIONS_DB)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS comment_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action_type TEXT NOT NULL,
                note_id TEXT NOT NULL,
                comment_id TEXT DEFAULT '',
                content TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_comment_note ON comment_history(note_id, action_type)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_comment_reply ON comment_history(comment_id, action_type)")
        conn.commit()
        conn.close()
    except Exception:
        pass

_init_actions_db()


def _record_comment(action_type: str, note_id: str, comment_id: str = '', content: str = ''):
    try:
        conn = sqlite3.connect(ACTIONS_DB)
        conn.execute(
            "INSERT INTO comment_history (action_type, note_id, comment_id, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (action_type, note_id, comment_id, content, datetime.now().isoformat(timespec='seconds'))
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[comment_history] 写入失败 {action_type} note={note_id} cid={comment_id}: {e}", file=sys.stderr, flush=True)


def _get_comment_history(note_id: str = '', action_type: str = None, comment_id: str = None) -> list:
    try:
        conn = sqlite3.connect(ACTIONS_DB)
        conn.row_factory = sqlite3.Row
        query = "SELECT action_type, note_id, comment_id, content, created_at FROM comment_history WHERE 1=1"
        params = []
        if note_id:
            query += " AND note_id = ?"
            params.append(note_id)
        if action_type:
            query += " AND action_type = ?"
            params.append(action_type)
        if comment_id:
            query += " AND comment_id = ?"
            params.append(comment_id)
        query += " ORDER BY created_at DESC"
        rows = conn.execute(query, params).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


# 用于存储浏览器上下文，以便在不同方法之间共享
browser_instance = None   # playwright 实例
browser_obj = None        # chromium browser 对象
browser_context = None
main_page = None
notifications_page = None  # 通知标签页，常驻不关闭
is_logged_in = False
_user_token_cache: dict = {}  # {hex_id: xsec_token}，search_user 自动填充
class _PersistentTokenCache(dict):
    """{note_id: xsec_token}，内存 + xhs_actions.db 双份，服务重启不丢。"""
    def _db(self):
        conn = sqlite3.connect(ACTIONS_DB, timeout=10)
        conn.execute("CREATE TABLE IF NOT EXISTS note_tokens (note_id TEXT PRIMARY KEY, token TEXT, updated_at REAL)")
        return conn

    def _load(self, key):
        try:
            with self._db() as c:
                r = c.execute("SELECT token FROM note_tokens WHERE note_id=?", (key,)).fetchone()
            if r and r[0]:
                dict.__setitem__(self, key, r[0])
                return r[0]
        except Exception as e:
            print(f"[token_cache] 读失败: {e}", file=sys.stderr, flush=True)
        return None

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        try:
            with self._db() as c:
                c.execute("INSERT OR REPLACE INTO note_tokens (note_id, token, updated_at) VALUES (?, ?, ?)",
                          (key, value, _time.time()))
        except Exception as e:
            print(f"[token_cache] 写失败: {e}", file=sys.stderr, flush=True)

    def __contains__(self, key):
        return dict.__contains__(self, key) or self._load(key) is not None

    def __getitem__(self, key):
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        v = self._load(key)
        if v is None:
            raise KeyError(key)
        return v

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default


_note_token_cache = _PersistentTokenCache()  # 通知/搜索/feed/打开笔记时自动填充


# 12-13：token 是在什么场景拿到的（xsec_source），和 token 一起记。以前补 token 时来源一律写 pc_feed，
# 搜索/私信/通知拿到的 token 配上 pc_feed，来源和 token 对不上。
_TOKEN_SRC_FILE = os.path.expanduser("~/.xhs-mcp/token_src.json")
try:
    _token_src = json.load(open(_TOKEN_SRC_FILE, encoding="utf-8"))
except Exception:
    _token_src = {}


def _remember_note_token(note_id: str, token: str, src: str = ""):
    if note_id and token and dict.get(_note_token_cache, note_id) != token:
        _note_token_cache[note_id] = token
        if not src and note_id in _token_src:   # token 换了却不知道新来源：旧来源不能配新 token
            _token_src.pop(note_id, None)
    if note_id and token and src and _token_src.get(note_id) != src:
        _token_src[note_id] = src
        try:
            if len(_token_src) > 3000:
                for k in list(_token_src)[:1000]:
                    _token_src.pop(k, None)
            os.makedirs(os.path.dirname(_TOKEN_SRC_FILE), exist_ok=True)
            json.dump(_token_src, open(_TOKEN_SRC_FILE, "w", encoding="utf-8"))
        except Exception:
            pass


def _remember_token_from_url(url: str):
    """从 URL 里解析 note_id、xsec_token、xsec_source 并缓存。"""
    import re as _re
    m = _re.search(r'/(?:explore|discovery/item)/([0-9a-f]{24})', url or '')
    t = _re.search(r'xsec_token=([^&#]+)', url or '')
    so = _re.search(r'xsec_source=([^&#]+)', url or '')
    if m and t:
        _remember_note_token(m.group(1), t.group(1), so.group(1) if so else "")


def _add_cached_token(url: str) -> str:
    """explore 链接没带 xsec_token 时，用缓存补上（缓存里没有就原样返回）。"""
    import re as _re
    if 'xsec_token=' in url:
        return url
    m = _re.search(r'xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-f]{24})', url)
    if m and m.group(1) in _note_token_cache:
        sep = '&' if '?' in url else '?'
        _src = _token_src.get(m.group(1)) or "pc_feed"
        return f"{url}{sep}xsec_token={_note_token_cache[m.group(1)]}&xsec_source={_src}"
    return url


_HEX24_RE = re.compile(r'^[0-9a-f]{24}$')
_MY_ID_FILE = os.path.expanduser("~/.xhs_my_user_id")


def _note_id_token(note: str, xsec_token: str = ""):
    """工具入口统一的 note 参数 → (note_id, xsec_token)。note 可以是完整链接或 24 位 id；
    链接里的 token 会被取出并缓存，只给 id 时 token 由调用方继续走缓存。"""
    note = (note or "").strip()
    m = re.search(r'/(?:explore|discovery/item|item)/([0-9a-f]{24})', note) or re.search(r'/user/profile/[0-9a-f]{24}/([0-9a-f]{24})', note)
    nid = m.group(1) if m else note
    t = re.search(r'xsec_token=([^&#]+)', note)
    tok = xsec_token or (t.group(1) if t else "")
    if _HEX24_RE.match(nid) and tok:
        _so = re.search(r'xsec_source=([^&#\s]+)', note)
        _remember_note_token(nid, tok, _so.group(1) if _so else "")
    return nid, tok


# ── 私信分享笔记：记住它在哪个会话里，打开时去私信里点卡片（12-13）──
_DM_SHARED_FILE = os.path.expanduser("~/.xhs-mcp/dm_shared.json")
_DM_CURRENT_CHAT = ""   # read_chat 正在格式化哪个会话

def _dm_shared_load() -> dict:
    try:
        return json.load(open(_DM_SHARED_FILE, encoding="utf-8"))
    except Exception:
        return {}

def _dm_shared_remember(nid: str, title) -> None:
    if not (_DM_CURRENT_CHAT and nid and title):
        return
    d = _dm_shared_load()
    d[nid] = {"chat": _DM_CURRENT_CHAT, "title": str(title)}
    try:
        os.makedirs(os.path.dirname(_DM_SHARED_FILE), exist_ok=True)
        json.dump(d, open(_DM_SHARED_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass

async def _dm_find_card(page, key: str, max_rounds: int = 18):
    """12-13：在私信里像真人一样往上翻聊天记录找那张分享卡片。
    鼠标放在消息列表上往上滚几格、停一下看看；卡片出现且在屏幕里就返回它；
    卡片在 DOM 里但不在屏幕里就朝它滚；滚到顶也不再加载更早消息就放弃（返回 None）。"""
    js_box = """() => {
        const item = document.querySelector('.chat-item');
        let e = item && item.parentElement;
        while (e && e !== document.body) {
            const s = getComputedStyle(e);
            if (/(auto|scroll)/.test(s.overflowY) && e.scrollHeight > e.clientHeight + 20) {
                const r = e.getBoundingClientRect();
                return {x: r.x, y: r.y, w: r.width, h: r.height, top: e.scrollTop, n: document.querySelectorAll('.chat-item').length};
            }
            e = e.parentElement;
        }
        return null;
    }"""
    stuck = 0
    for _ in range(max_rounds):
        cards = page.locator('.xhs-im-bubble-card-note', has_text=key)
        box = await page.evaluate(js_box)
        if await cards.count():
            cb = await cards.last.bounding_box()
            if cb and box and box['y'] + 10 <= cb['y'] and cb['y'] + min(cb['height'], 60) <= box['y'] + box['h'] - 10:
                print(f"[open] 私信里找到卡片「{key}」（翻了 {_} 次）", file=sys.stderr, flush=True)
                return cards.last
        if not box:
            return cards.last if await cards.count() else None
        mp = getattr(page, '_mpos', None)
        if not mp or not (box['x'] + 10 <= mp[0] <= box['x'] + box['w'] - 10 and box['y'] + 10 <= mp[1] <= box['y'] + box['h'] - 10):
            await _human_move(page, box['x'] + box['w'] * _random.uniform(0.3, 0.7), box['y'] + box['h'] * _random.uniform(0.35, 0.65))
            await asyncio.sleep(_random.uniform(0.2, 0.6))
        if await cards.count() and cb:   # 卡片已加载但不在屏幕里：朝它滚
            dy = cb['y'] + cb['height'] / 2 - (box['y'] + box['h'] / 2)
            await _human_wheel(page, max(-900, min(900, dy)))
        else:                             # 还没加载：往上翻（顶部会自动加载更早的消息）
            await _human_wheel(page, -_random.randint(360, 720))
        await _dwell(page, _random.uniform(0.8, 2.4))   # 翻的时候扫一眼聊天内容
        box2 = await page.evaluate(js_box)
        if box2 and abs(box2['top'] - box['top']) < 2 and box2['n'] == box['n'] and not await cards.count():
            stuck += 1
            if stuck >= 2:
                print(f"[open] 私信翻到顶也没找到卡片「{key}」", file=sys.stderr, flush=True)
                return None
            await asyncio.sleep(_random.uniform(1.0, 2.0))   # 可能在加载更早的消息，等一等
        else:
            stuck = 0
    return None


async def _open_note_from_dm(page, nid: str):
    """进私信 → 点开那条分享卡片 → 网页会新开标签页显示笔记。成功返回新标签页，失败返回 None。"""
    info = _dm_shared_load().get(nid)
    if not info:
        return None
    try:
        async with _notif_page_lock:
            key = info["title"][:12]
            # 12-14：刚 read_chat 完、页面还停在这个会话里（卡片就在页面上）：直接点，不再退出去重新进私信
            _here = False
            try:
                _here = '/chat' in (page.url or '') and await page.locator('.xhs-im-bubble-card-note', has_text=key).count() > 0
            except Exception:
                _here = False
            if _here:
                print("[open] 已在这个私信会话里，直接找卡片", file=sys.stderr, flush=True)
                await asyncio.sleep(_random.uniform(0.8, 2.0))
            else:
                await _enter_chat(page)
                await asyncio.sleep(_random.uniform(0.8, 2))
                if not await _dm_open_conversation(page, info["chat"]):
                    return None
                await asyncio.sleep(_random.uniform(2, 4))
            card_found = await _dm_find_card(page, key)   # 不在屏幕里就往上翻着找
            if card_found is None:
                print(f"[open] 私信里没找到卡片「{key}」", file=sys.stderr, flush=True)
                return None
            cards = page.locator('.xhs-im-bubble-card-note', has_text=key)
            card = cards.last
            for _try in range(2):   # 12-13：新标签页偶尔会被跳回首页，关掉再点一次
                _t = card.locator('.xhs-im-bubble-card-note-title')
                el = await (_t.first if await _t.count() else card).element_handle()   # 点标题文字（真人多点这里），不点封面图
                await _wheel_into_view(el)
                await asyncio.sleep(_random.uniform(0.6, 1.6))
                async with page.context.expect_page(timeout=20000) as pinfo:
                    await _human_click(page, element=el)
                newp = await pinfo.value
                try:
                    await newp.wait_for_load_state("domcontentloaded", timeout=30000)
                except Exception:
                    pass
                # 正常流程：先开 App 分享链接（/explore/<id>?app_platform=…），页面自己再换成网页链接（?xsec_token=…）并显示笔记。
                # 只看 URL 里有没有 id 不够（App 链接里也有）——要等到笔记内容真的出来；跳回首页（URL 没了 id）就算失败。
                ok = False
                for _ in range(30):
                    await asyncio.sleep(0.5)
                    if nid not in (newp.url or ""):
                        break
                    try:
                        if await newp.query_selector('#detail-desc, #detail-title'):
                            ok = True
                            break
                    except Exception:
                        pass
                if ok:
                    return newp
                print(f"[open] 私信卡片开出的页面没显示笔记（{(newp.url or '')[:60]}），关掉" + ("再点一次" if _try == 0 else ""), file=sys.stderr, flush=True)
                try:
                    await newp.close()
                except Exception:
                    pass
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
                await asyncio.sleep(_random.uniform(1.5, 3.0))
            return None
    except Exception as e:
        print(f"[open] 从私信点卡片失败：{e}", file=sys.stderr, flush=True)
        return None


async def _go_home(page):
    """回首页推荐流（12-13）：已经在站内就像真人一样——笔记弹层先 Esc，再点左边栏"首页"；点不到或不在站内才直接打开网址。"""
    cur = page.url or ''
    if 'www.xiaohongshu.com' in cur:
        try:
            if re.search(r'/explore/[0-9a-f]{24}', cur):
                await page.keyboard.press('Escape')
                await asyncio.sleep(_random.uniform(1.0, 2.0))
            loc = page.locator('a.link-wrapper[href^="/explore"]').first
            if await loc.count() and await loc.is_visible():
                await _human_click(page, await loc.element_handle())
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    u = page.url or ''
                    if '/explore' in u and not re.search(r'/explore/[0-9a-f]{24}', u):
                        # 已经回到首页了（12-13 bug g：以前要等到卡片出现才算，慢一点就会再 goto 一次）
                        for _ in range(30):
                            if await page.query_selector('section.note-item'):
                                break
                            await asyncio.sleep(0.5)
                        print("[nav] 点左边栏回首页", file=sys.stderr, flush=True)
                        await asyncio.sleep(_random.uniform(1.5, 3.5))
                        return
        except Exception as e:
            print(f"[nav] 点首页失败：{e}", file=sys.stderr, flush=True)
    await page.goto("https://www.xiaohongshu.com/explore", timeout=30000)
    print("[nav] 直接打开首页", file=sys.stderr, flush=True)
    await asyncio.sleep(_random.uniform(3, 6))


_OPEN_NOTE_HOST = 'xiaohongshu.com'  # 测试时可改成本地假页面的地址

async def _open_note(page, url: str) -> str:
    """2026-12-12：打开笔记尽量像真人。
    1) 页面已经停在这篇笔记上 → 不重新加载（'reuse'）
    2) 当前页的列表（搜索结果/推荐流/主页）里有这张卡片 → 真滚轮滚过去、拟人点开，站内弹层（'card'）
    3) 都不行才整页跳转，等同粘贴链接打开（'goto'）
    以前一律 goto：请求是 Sec-Fetch-Site: none（像手打网址）却带着搜索给的 xsec_token，真人不会这样。"""
    m = re.search(r'/(?:explore|discovery/item|search_result)/([0-9a-f]{24})', url or '')
    nid = m.group(1) if m else ''
    cur = page.url or ''
    if nid and nid in cur:
        try:
            if await page.query_selector('#noteContainer, .note-container, #detail-desc'):
                print(f"[open] {nid} 已在页面上，复用", file=sys.stderr, flush=True)
                return 'reuse'
        except Exception:
            pass
    # 12-14：正停在通知页、通知里就有这篇（@我/评论我）——直接点这条通知进笔记，别绕去私信或拼网址
    if nid and '/notification' in cur and _time.time() - _LAST_MENTIONS["t"] < 600:
        try:
            _ids = [((m.get('item_info') or {}).get('id') or '') for m in _LAST_MENTIONS["msgs"]]
            if nid in _ids:
                _it = page.locator('.tabs-content-container > .container').nth(_ids.index(nid))
                _el = await _it.locator('.interaction-content, .extra, img').first.element_handle(timeout=4000)
                await _wheel_into_view(_el)
                await _dwell(page, _random.uniform(0.8, 2.0))
                await _human_click(page, element=_el)
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    if nid in (page.url or '') and await page.query_selector('#detail-desc, #detail-title'):
                        print(f"[open] {nid} 点通知进笔记", file=sys.stderr, flush=True)
                        return 'card'
                print(f"[open] {nid} 点通知没进到笔记，改走其他路径", file=sys.stderr, flush=True)
                cur = page.url or ''
        except Exception as e:
            print(f"[open] 点通知失败：{e}", file=sys.stderr, flush=True)
    # 私信里分享来的：去私信点卡片（新标签页打开），这个新标签页接替 main_page，私信标签页关掉——像真人看完就留在笔记页
    if nid and nid in _dm_shared_load():
        newp = await _open_note_from_dm(page, nid)
        if newp is not None:
            global main_page
            old = main_page
            main_page = newp
            main_page.set_default_timeout(60000)
            _arm_page(main_page)
            try:
                if old is not None and old is not newp and not old.is_closed():
                    await old.close()
            except Exception:
                pass
            print(f"[open] {nid} 从私信点卡片打开（新标签页）", file=sys.stderr, flush=True)
            if XHS_XINPUT:
                await _x_prepare(main_page)   # 新标签页要重新校准系统级鼠标
            return 'dm'
        cur = page.url or ''   # 走过私信页了，按当前页面重新判断
    if nid and _OPEN_NOTE_HOST in cur:
        try:
            # 如果正开着别的笔记弹层，先 Esc 关掉回到列表
            if re.search(r'/explore/[0-9a-f]{24}', cur) and await page.query_selector('section.note-item'):
                await page.keyboard.press('Escape')
                await asyncio.sleep(_random.uniform(1.0, 2.2))
            idx = await page.evaluate("""(nid) => [...document.querySelectorAll('section.note-item')]
                .findIndex(s => s.querySelector('a[href*="' + nid + '"]'))""", nid)
            if (idx is None or idx < 0) and '/explore' not in cur:
                # 12-14：不是列表页（通知页、主页里的提及等）：找页面上指向这篇笔记、看得见的链接，点它
                _lk = page.locator(f'a[href*="{nid}"]')
                try:
                    for _i in range(min(await _lk.count(), 8)):
                        _a = _lk.nth(_i)
                        if await _a.is_visible():
                            _eh = await _a.element_handle()
                            await _wheel_into_view(_eh)
                            await asyncio.sleep(_random.uniform(0.5, 1.4))
                            _pages_before = set(page.context.pages)
                            await _human_click(page, element=_eh)
                            for _ in range(24):
                                await asyncio.sleep(0.5)
                                _new = [pg for pg in page.context.pages if pg not in _pages_before]
                                if nid in (page.url or '') and await page.query_selector('#detail-desc, #detail-title'):
                                    print(f"[open] {nid} 点页面上的链接打开", file=sys.stderr, flush=True)
                                    return 'card'
                                if _new and nid in (_new[0].url or ''):
                                    await _new[0].close()   # 开成新标签页了：关掉，退回整页打开（主标签页要停在笔记上）
                                    break
                            break
                except Exception as e:
                    print(f"[open] 点页面链接失败：{e}", file=sys.stderr, flush=True)
            if idx is not None and idx >= 0:
                sec = page.locator('section.note-item').nth(idx)
                el = await sec.locator('a.cover').first.element_handle(timeout=3000) if await sec.locator('a.cover').count() else await sec.element_handle()
                await _wheel_into_view(el)
                await asyncio.sleep(_random.uniform(0.6, 1.8))
                await _human_click(page, element=el)
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    if nid in (page.url or '') and await page.query_selector('#noteContainer, .note-container, #detail-desc'):
                        print(f"[open] {nid} 从列表点卡片打开", file=sys.stderr, flush=True)
                        return 'card'
                print(f"[open] {nid} 点了卡片但没打开，改用整页跳转", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[open] 点卡片失败：{e}，改用整页跳转", file=sys.stderr, flush=True)
    await page.goto(url, timeout=60000)
    print(f"[open] {nid or url[:60]} 整页跳转", file=sys.stderr, flush=True)
    if nid:
        await asyncio.sleep(_random.uniform(2.0, 3.5))
        if nid not in (page.url or ""):
            print(f"[open] {nid} 被重定向到 {(page.url or '')[:60]}，网页上打不开", file=sys.stderr, flush=True)
            return 'missing'
    return 'goto'


def _note_url(note: str) -> str:
    """note 参数 → 可访问的笔记链接：给 24 位 id 就拼 explore 链接，并用缓存补 token。"""
    note = (note or "").strip()
    # 文字分享（"标题… https://xhslink.com/o/xxx 复制后直接打开【小红书】…"）：只取里面的链接。
    # 短链直接交给浏览器打开（等同真人把链接粘到地址栏），不在 Python 里预先解析——那会多一次非浏览器的请求。
    if not note.startswith("http") or " " in note:
        m = re.search(r'https?://(?:www\.)?(?:xhslink\.com|xiaohongshu\.com)/[^\s，。！？、]+', note)
        if m:
            note = m.group(0)
    if _HEX24_RE.match(note):
        return _add_cached_token(f"https://www.xiaohongshu.com/explore/{note}")
    return note


async def _my_user_id() -> str:
    """当前登录账号自己的 hex user id：优先读缓存文件，没有就从侧栏"我"的链接里读一次并存下。"""
    try:
        v = open(_MY_ID_FILE).read().strip()
        if _HEX24_RE.match(v):
            return v
    except Exception:
        pass
    page = main_page
    if page is None or page.is_closed():
        return ""
    if "www.xiaohongshu.com" not in (page.url or ""):
        await page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=30000)
        await _rand_sleep(2.5)
    uid = await page.evaluate("""() => {
        const pick = a => { const m = (a.getAttribute('href') || '').match(/\/user\/profile\/([0-9a-f]{24})/); return m ? m[1] : ''; };
        for (const a of document.querySelectorAll('a[href*="/user/profile/"]'))
            if (a.closest('.side-bar, .sidebar, .channel-list, nav') && pick(a)) return pick(a);
        for (const a of document.querySelectorAll('a'))
            if ((a.innerText || '').trim() === '我' && pick(a)) return pick(a);
        return '';
    }""")
    if uid:
        try:
            open(_MY_ID_FILE, "w").write(uid)
        except Exception:
            pass
    return uid or ""


async def _resolve_user(user: str) -> str:
    """user 参数：'me'/'自己'/'我' → 自己的 hex id；其余原样（数字号或 hex id）。"""
    u = (user or "").strip()
    if u.lower() in ("me", "self", "自己", "我"):
        return await _my_user_id() or u
    return u


_EXPAND_REPLY_RE = "text=/展开\\s*\\d*\\s*条回复|展开更多回复|查看更多回复/"


async def _expand_replies(page, rounds: int = 3, max_clicks: int = None) -> int:
    """点开折叠的楼中楼（"展开 N 条回复"），最多点 max_clicks 个（真人不会把几百条回复全点开，
    而且每点一次都要走拟人滚动+拟人点击，全点会非常慢）。返回点击次数。"""
    clicked = 0
    if max_clicks is None:
        max_clicks = _random.randint(3, 8)   # 12-13：不是每次都正好点 8 个
    for _ in range(rounds):
        if clicked >= max_clicks:
            break
        btns = page.locator(_EXPAND_REPLY_RE)
        try:
            n = await btns.count()
        except Exception:
            break
        if n == 0:
            break
        progressed = False
        for i in range(n):
            if clicked >= max_clicks:
                break
            try:
                if _random.random() < 0.25:   # 真人不会每个"展开回复"都点
                    continue
                b = btns.nth(i)
                eh = await b.element_handle(timeout=2000)
                await _human_click(page, element=eh)  # 内含拟人滚动入视口 + 拟人鼠标轨迹（原来是 Playwright 瞬移点击）
                clicked += 1
                progressed = True
                await _dwell(page, _random.uniform(1.5, 5.0))   # 点开后读一读回复（原来 0.8~1.6 秒就点下一个）
            except Exception:
                continue
        if not progressed:
            break
    return clicked


_EXTRACT_COMMENTS_JS = """() => {
    const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
    const read = (el) => {
        const id = (el.id || '').replace(/^comment-/, '');
        const name = clean(el.querySelector('.author .name, .author-wrapper .name, .name')?.innerText
                         || el.querySelector('a[href*="/user/profile/"]')?.innerText);
        const isAuthor = !!el.querySelector('.tag, .author-tag') && /作者/.test(el.innerText.slice(0, 80));
        const content = clean(el.querySelector('.content, .note-text')?.innerText);
        const time = clean(el.querySelector('.date, .time')?.innerText);
        return { id, user: name, content, time, is_author: isAuthor };
    };
    const out = [];
    document.querySelectorAll('.parent-comment').forEach(pc => {
        const top = pc.querySelector(':scope > .comment-item, .comment-item:not(.comment-item-sub)');
        if (!top) return;
        const item = read(top);
        item.replies = [...pc.querySelectorAll('.comment-item-sub')].map(read);
        out.push(item);
    });
    return out;
}"""


def process_url(url: str) -> str:
    """处理URL，确保格式正确并保留所有参数
    
    Args:
        url: 原始URL
    
    Returns:
        str: 处理后的URL
    """
    processed_url = url.strip()
    
    # 移除可能的@符号前缀
    if processed_url.startswith('@'):
        processed_url = processed_url[1:]
    
    # 确保URL使用https协议
    if processed_url.startswith('http://'):
        processed_url = 'https://' + processed_url[7:]
    elif not processed_url.startswith('https://'):
        processed_url = 'https://' + processed_url
        
    # 主站 URL 补 www，但子域名（creator. 等）不动
    if 'xiaohongshu.com' in processed_url and 'www.xiaohongshu.com' not in processed_url:
        from urllib.parse import urlparse
        _host = urlparse(processed_url).hostname or ''
        if _host == 'xiaohongshu.com':
            processed_url = processed_url.replace('xiaohongshu.com', 'www.xiaohongshu.com', 1)
    
    # 笔记链接没带 xsec_token 时，用缓存补上（缓存没有就原样返回）
    processed_url = _add_cached_token(processed_url)
    return processed_url

def _cdp_alive() -> bool:
    """检查 Chrome 是否已在监听 CDP 端口。"""
    import urllib.request
    try:
        urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=2)
        return True
    except Exception:
        return False


async def _ensure_chrome_running():
    """确保 Chrome 以远程调试模式运行；若未运行则自动启动。"""
    import subprocess
    if _cdp_alive():
        return
    env = os.environ.copy()
    # 桌面会话的 DISPLAY/XAUTHORITY 会变（重启后 GDM 登录界面占 :0，用户会话成了 :1），
    # 服务环境里写死的 :0 会让 Chrome 开不出窗口 → "启动超时"。从 gnome-shell 进程读真实值。
    try:
        import subprocess as _sp
        _pid = _sp.run(["pgrep", "-u", str(os.getuid()), "-x", "gnome-shell"], capture_output=True, text=True, timeout=3).stdout.split()
        if _pid:
            with open(f"/proc/{_pid[0]}/environ", "rb") as _f:
                _se = dict(kv.split("=", 1) for kv in _f.read().decode(errors="ignore").split("\0") if "=" in kv)
            # XDG_CURRENT_DESKTOP/DESKTOP_SESSION 必须带上：Chrome 靠它选 cookie 加密的密钥环后端，缺了就读不出桌面写的 v11 cookie，登录态被清空
            for _k in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "DESKTOP_SESSION", "GNOME_DESKTOP_SESSION_ID"):
                if _se.get(_k):
                    env[_k] = _se[_k]
    except Exception as _e:
        print(f"[chrome] 读桌面环境失败，沿用服务环境：{_e}", file=sys.stderr, flush=True)
    env.setdefault("DISPLAY", ":0")
    print(f"[chrome] 启动 DISPLAY={env.get('DISPLAY')}", file=sys.stderr, flush=True)
    # 这台机器的核显(Intel Ironlake)只有 OpenGL 2.1，Chrome 用不了 → WebGL 整个没有，是很可疑的环境特征。
    # 让 Chrome 走独显(NVIDIA GT 415M / nouveau，OpenGL 4.3)，WebGL/GPU 合成就都有了（2026-10-11 本机实测）。
    env.setdefault("DRI_PRIME", "1")
    _proc = subprocess.Popen(
        [
            "/usr/bin/google-chrome",
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={BROWSER_DATA_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            "--start-maximized",   # 真人几乎都是最大化用；窗口小（可视区只有 ~1000x500）本身就是个不像人的地方
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import threading as _th
    _th.Thread(target=_proc.wait, daemon=True).start()  # 回收子进程，Chrome 退出后不留 <defunct>
    for _ in range(80):  # 冷启动（80 个域名的 profile + 扩展，老 CPU）可能超过 10 秒，等到 40 秒
        await asyncio.sleep(0.5)
        if _cdp_alive():
            return
    raise RuntimeError(
        f"Chrome 启动超时（profile: {BROWSER_DATA_DIR}）。"
        "常见原因：该 profile 已被普通方式启动的 Chrome 占用（SingletonLock）。"
        f"请先完全退出 Chrome，再用带 --remote-debugging-port={CDP_PORT} 的启动脚本打开。"
    )


def _ensure_window_shown():
    """2026-12-12：patchright 去掉焦点仿真后，页面能看到真实的 visibility。
    Chrome 窗口若被最小化，页面是 hidden，此时再发鼠标事件 = '看不见的页面在被操作'，而且操作会卡住。
    所以动手前把 Chrome 窗口从最小化里恢复出来（只取消最小化，不抢焦点）。失败就算了。"""
    import subprocess as _sp
    env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
    try:
        out = _sp.run(["wmctrl", "-lx"], env=env, capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split(None, 4)
            if len(parts) < 3 or "google-chrome" not in parts[2].lower():
                continue
            wid = parts[0]
            st = _sp.run(["xprop", "-id", wid, "_NET_WM_STATE"], env=env, capture_output=True, text=True, timeout=5).stdout
            if "_NET_WM_STATE_HIDDEN" in st:
                _sp.run(["wmctrl", "-i", "-a", wid], env=env, timeout=5)
                print(f"[window] Chrome 窗口 {wid} 处于最小化，已恢复", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[window] 检查窗口失败：{e}", file=sys.stderr, flush=True)

# ── 接口异常旁听（12-13）：页面偶尔"加载完却一片空白"，怀疑是接口层被风控临时拦了（返回 461 / 错误码，单页应用拿不到数据就空白）。
# 只旁听浏览器已经收到的响应，不发任何请求；MCP 连着 Chrome 时，手动打开的小红书标签页也会被记录。
XHS_API_LOG = os.path.expanduser(os.environ.get("XHS_API_LOG", "~/xhs-api-anomaly.log"))


async def _api_anomaly_on_response(resp):
    try:
        url = resp.url or ""
        if "xiaohongshu.com" not in url or "/api/" not in url:
            return
        path = url.split("xiaohongshu.com", 1)[1].split("?", 1)[0]
        st = resp.status
        code, msg = None, ""
        if st == 200 and "json" in (resp.headers.get("content-type") or ""):
            try:
                d = await resp.json()
                if isinstance(d, dict) and (d.get("success") is False or d.get("code") not in (None, 0, 1000)):
                    code, msg = d.get("code"), str(d.get("msg") or "")[:80]
                else:
                    return
            except Exception:
                return
        elif st < 400:
            return
        line = f"{datetime.now():%m-%d %H:%M:%S} HTTP {st} code={code} {path} {msg}"
        with open(XHS_API_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        print("[api] " + line, file=sys.stderr, flush=True)
    except Exception:
        pass


def _api_failed_on_request(req):
    """请求根本没拿到回应（断网/超时/被拦/被取消）也记下来——"薯队长遇到了点小麻烦"这类提示可能就是它。"""
    try:
        url = req.url or ""
        if "xiaohongshu.com" not in url and "xhscdn.com" not in url:
            return
        if "ERR_ABORTED" in str(req.failure) and req.resource_type in ("image", "media", "font"):
            return   # 快速滑动/切页时浏览器主动取消没加载完的图片，正常现象
        line = f"{datetime.now():%m-%d %H:%M:%S} 请求失败 {req.failure} {req.resource_type} {url.split('?', 1)[0][:120]}"
        with open(XHS_API_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


_webgl_restarted = False

async def ensure_browser(_from_idle: bool = False, require_login: bool = True):
    """确保浏览器已连接（CDP 模式连接真实 Chrome）。
    若连接已断开则自动重连，无需手动重启 MCP。"""
    global browser_instance, browser_obj, browser_context, main_page, is_logged_in
    global _last_tool_ts, _idle_abort
    if not _from_idle:
        _last_tool_ts = _time.time()
        _idle_abort = True  # 有正经操作进来，正在闲逛的话马上收手

    global notifications_page
    # 健康检查：Chrome 被手动关掉 / CDP 断开时自动重置
    # 注意：browser_context.pages 是本地缓存，Chrome 关了也不报错，必须看 is_connected() 和 CDP 端口
    if browser_context is not None:
        _dead = False
        try:
            if browser_obj is not None and not browser_obj.is_connected():
                _dead = True
            elif not _cdp_alive():
                _dead = True
        except Exception:
            _dead = True
        if _dead:
            try:
                if browser_instance is not None:
                    await browser_instance.stop()
            except Exception:
                pass
            browser_instance = None
            browser_obj = None
            browser_context = None
            main_page = None
            notifications_page = None
            is_logged_in = False

    # main_page 标签页被单独关掉：换一个可用页面
    if browser_context is not None and (main_page is None or main_page.is_closed()):
        _open = [pg for pg in browser_context.pages if not pg.is_closed()]
        main_page = _open[0] if _open else await browser_context.new_page()
        main_page.set_default_timeout(60000)
        is_logged_in = False

    if notifications_page is not None and notifications_page.is_closed():
        notifications_page = None

    if browser_context is None:
        _t0 = _time.time()
        await _ensure_chrome_running()
        print(f"[cold] Chrome 就绪 {_time.time()-_t0:.1f}s", file=sys.stderr, flush=True)

        browser_instance = await async_playwright().start()
        # 连接到真实 Chrome（使用其现有 profile，无需 storage_state）
        browser_obj = await browser_instance.chromium.connect_over_cdp(CDP_URL)

        # 取第一个已有 context（真实 Chrome 始终有一个 default context）
        if browser_obj.contexts:
            browser_context = browser_obj.contexts[0]
        else:
            browser_context = await browser_obj.new_context()

        # 风控守卫：之后新开的每个标签页都自动装上
        browser_context.on("page", _arm_page)
        browser_context.on("response", _watch_on_response)
        browser_context.on("response", _api_anomaly_on_response)
        browser_context.on("requestfailed", _api_failed_on_request)

        # 注入 attachShadow 拦截器，使 closed shadow root 也可被访问
        # （不再往任何页面注入脚本：发布按钮在 closed shadow 里，改由 _pierce_center 走调试协议穿透读取）

        if browser_context.pages:
            main_page = browser_context.pages[0]
        else:
            main_page = await browser_context.new_page()

        main_page.set_default_timeout(60000)

        # WebGL 自检（12-13）：独显驱动出错时 Chrome 的 GPU 进程会崩，崩多了 Chrome 自己关掉硬件加速 → WebGL 变 null（显眼的指纹）。
        # 发现没有就重启一次 Chrome（GPU 黑名单只在本次进程里有效）。只在隔离世界里建个不挂到页面上的 canvas，页面看不到。
        global _webgl_restarted
        try:
            _gl = await main_page.evaluate("() => { try { return !!document.createElement('canvas').getContext('webgl'); } catch (e) { return false; } }")
        except Exception:
            _gl = None
        if _gl is False:
            if not _webgl_restarted:
                _webgl_restarted = True
                print("[webgl] ⚠️ Chrome 没有 WebGL（多半是 GPU 进程崩过），重启 Chrome 一次", file=sys.stderr, flush=True)
                try:
                    _s = await browser_obj.new_browser_cdp_session()
                    await _s.send("Browser.close")
                except Exception:
                    pass
                try:
                    await browser_instance.stop()
                except Exception:
                    pass
                browser_instance = browser_obj = browser_context = main_page = None
                notifications_page = None
                is_logged_in = False
                for _ in range(20):
                    if not _cdp_alive():
                        break
                    await asyncio.sleep(0.5)
                return await ensure_browser(_from_idle=_from_idle, require_login=require_login)
            print("[webgl] ⚠️ 重启后仍没有 WebGL，先这样跑（检查独显/nouveau）", file=sys.stderr, flush=True)
        elif _gl:
            _webgl_restarted = False

    # 窗口别是最小化状态（页面 hidden 时被操作是硬破绽）
    await asyncio.to_thread(_ensure_window_shown)
    global _x_min_task
    if _x_min_task is not None and not _x_min_task.done():
        _x_min_task.cancel()
    if XHS_XINPUT and main_page is not None and not main_page.is_closed() and not getattr(main_page, '_xmap', None) \
            and 'xiaohongshu.com' in (main_page.url or ''):
        await _x_prepare(main_page)
    # 去掉焦点仿真后，后台标签页是真的 hidden（不出帧），滚动/点击会卡死；真人也只操作前台标签页
    if main_page is not None and not main_page.is_closed():
        try:
            if await main_page.evaluate("document.visibilityState") != "visible":
                await main_page.bring_to_front()
                await asyncio.sleep(_random.uniform(0.4, 1.0))
                print("[window] MCP 标签页在后台，已切到前台", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[window] 切前台失败：{e}", file=sys.stderr, flush=True)

    # 已有标签页补装风控守卫（幂等）
    if browser_context is not None:
        for _pg in browser_context.pages:
            _arm_page(_pg)
    _b = _RateLimit.breaker_message()
    if _b:
        raise _RiskBlocked(_b)

    # 检查登录状态
    if not is_logged_in:
        if main_page:
            try:
                _t1 = _time.time()
                if 'www.xiaohongshu.com' in (main_page.url or ''):
                    # 12-13：页面本来就停在站内（比如上次看完的笔记），不再为了查登录跳一次首页网址
                    print("[cold] 已在站内，不跳首页，直接看登录状态", file=sys.stderr, flush=True)
                    await _rand_sleep(1)
                else:
                    await main_page.goto("https://www.xiaohongshu.com", timeout=60000)
                    print(f"[cold] 首页 goto {_time.time()-_t1:.1f}s", file=sys.stderr, flush=True)
                    await _rand_sleep(3)
                    if XHS_XINPUT and not getattr(main_page, '_xmap', None):
                        await _x_prepare(main_page)   # 刚打开首页时还没校准过
                login_elements = await main_page.query_selector_all('text="登录"')
                if login_elements:
                    # 浏览类工具不要求登录：关掉弹窗直接放行；发帖/点赞等仍需登录
                    await _dismiss_login_modal(main_page)
                    return not require_login
                else:
                    is_logged_in = True
                    return True
            except _RiskBlocked:
                raise
            except Exception:
                return False
        return False

    return True

# ── 通知看门狗 ────────────────────────────────────────────────────────────
# 小红书页面自己每 ~30 秒轮询一次 unread_count，这里只被动监听，不额外请求。
# 发现新的评论/@/关注 → 打开通知页取详情 → 新内容写进唤醒日志（JSON 一行一条，格式同花园唤醒桥）。
#   普通通知：攒着，每 30~60 分钟（只在 XHS_WATCH_HOURS 时段内）合并写一次
#   关联号（XHS_PRIORITY_USERS）的评论/@：立刻写，顺带把攒着的一起写出
# 环境变量：XHS_WATCH=0 关闭；XHS_WAKE_LOG 日志路径；XHS_PRIORITY_USERS 关联号 user_id 或昵称，逗号分隔；
#           XHS_WATCH_HOURS 普通通知的叫醒时段，默认 8-23
XHS_WATCH_ON = os.environ.get("XHS_WATCH", "1") != "0"
XHS_WAKE_LOG = os.path.expanduser(os.environ.get("XHS_WAKE_LOG", "~/xhs-wake-events.log"))
XHS_PRIORITY = {x.strip() for x in os.environ.get("XHS_PRIORITY_USERS", "").split(",") if x.strip()}
try:
    _wh = os.environ.get("XHS_WATCH_HOURS", "8-23").split("-")
    XHS_WATCH_HOURS = (int(_wh[0]), int(_wh[1]))
except Exception:
    XHS_WATCH_HOURS = (8, 23)
_WATCH_FETCH_GAP_DAY = 10 * 60     # 白天两次打开通知页至少隔 10 分钟
_WATCH_FETCH_GAP_NIGHT = 30 * 60   # 夜里至少隔 30 分钟
_watch_pending: list = []
_watch_last_fetch = 0.0
_watch_fetch_scheduled = False
_watch_started = False


def _watch_in_hours() -> bool:
    return XHS_WATCH_HOURS[0] <= datetime.now().hour < XHS_WATCH_HOURS[1]


def _watch_db():
    conn = sqlite3.connect(ACTIONS_DB, timeout=10)
    conn.execute("CREATE TABLE IF NOT EXISTS notif_seen (msg_id TEXT PRIMARY KEY, seen_at REAL)")
    return conn


def _wake_write(tag: str, message: str, reason: str):
    try:
        with open(XHS_WAKE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"tag": tag, "message": message, "reason": reason,
                                "ts": datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%S.000Z')}, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[watch] 写唤醒日志失败: {e}", file=sys.stderr, flush=True)


def _watch_flush(priority_lines=None):
    """把攒着的普通通知（和关联号通知）一次写出去。"""
    global _watch_pending
    lines = list(priority_lines or []) + _watch_pending
    if not lines:
        return
    _watch_pending = []
    tag = "📕 小红书·关联号" if priority_lines else "📕 小红书通知"
    reason = "xhs_priority_mention" if priority_lines else "xhs_notifications"
    _wake_write(tag, f"小红书有 {len(lines)} 条新通知：\n" + "\n".join(lines) +
                "\n（回复用 reply_comment(note_id, comment_id, content)，token 自动补；关注用 follow_user）", reason)
    print(f"[watch] 已写唤醒日志：{len(lines)} 条", file=sys.stderr, flush=True)


def _watch_process(kind: str, msgs: list):
    """处理通知接口返回的 message_list。kind: mentions / connections。任何地方打开通知页都会经过这里，
    所以我自己用 get_notifications 看过的，也会被记为已见、不再叫醒。"""
    if not XHS_WATCH_ON or not msgs:
        return
    try:
        with _watch_db() as conn:
            # 每种通知各自做首次基线（id 加 kind 前缀），避免先看到关注、后看到评论时把旧评论全当新的
            first_run = conn.execute("SELECT COUNT(*) FROM notif_seen WHERE msg_id LIKE ?", (f"{kind}:%",)).fetchone()[0] == 0
            keys = [f"{kind}:{m.get('id', '')}" for m in msgs]
            seen = {r[0] for r in conn.execute(
                f"SELECT msg_id FROM notif_seen WHERE msg_id IN ({','.join('?' * len(keys))})", keys)}
            new = [m for m in msgs if m.get('id') and f"{kind}:{m['id']}" not in seen]
            conn.executemany("INSERT OR IGNORE INTO notif_seen (msg_id, seen_at) VALUES (?, ?)",
                             [(f"{kind}:{m['id']}", _time.time()) for m in new])
            replied = {r[0] for r in conn.execute(
                "SELECT comment_id FROM comment_history WHERE action_type='replied' AND comment_id IS NOT NULL")}
    except Exception as e:
        print(f"[watch] 读写已见记录失败: {e}", file=sys.stderr, flush=True)
        return
    if first_run:
        print(f"[watch] 首次运行，{len(new)} 条旧通知记为已见，不叫醒", file=sys.stderr, flush=True)
        return
    prio, normal = [], []
    for m in reversed(new):  # 旧的在前
        u = m.get('user_info') or m.get('user') or {}
        uid, nick = u.get('userid', '') or u.get('user_id', ''), u.get('nickname', '?')
        is_prio = uid in XHS_PRIORITY or nick in XHS_PRIORITY
        if kind == 'connections':
            line = f"➕ {nick} 关注了你（user_id: {uid}）"
            normal.append(line)
            continue
        ci = m.get('comment_info') or {}
        cid = ci.get('id', '')
        if cid and cid in replied:
            continue
        note = m.get('item_info') or {}
        nid = note.get('id', '')
        _remember_note_token(nid, note.get('xsec_token', ''), 'pc_notice')
        ntitle = (note.get('content') or note.get('display_title') or '')[:20]
        text = (ci.get('content') or '').replace('\n', ' ')
        line = f"💬 {nick} {m.get('title', '')}《{ntitle}》：{text}"
        tgt = ((ci.get('target_comment') or {}).get('content') or '').replace('\n', ' ')
        if tgt:
            line += f"\n   ↪ 回的是：{tgt[:60]}{'…' if len(tgt) > 60 else ''}"
        line += f"\n   note_id: {nid}  comment_id: {cid}"
        (prio if is_prio else normal).append(("⚡" + line) if is_prio else line)
    _watch_pending.extend(normal)
    if prio:
        _watch_flush(prio)


async def _watch_open_notifications(page) -> bool:
    """像真人一样：在站内页面上点侧栏的"通知"入口进去（单页内跳转，带来源页）。
    点不到入口就退回直接 goto。返回是否成功进入通知页。"""
    for sel in ('a[href*="/notification"]', 'text="通知"'):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                await _human_click(page, await loc.element_handle())
                await page.wait_for_url("**/notification**", timeout=8000)
                return True
        except Exception:
            continue
    await page.goto("https://www.xiaohongshu.com/notification", timeout=30000)
    return True


_notif_page_lock = asyncio.Lock()  # 常驻通知页同一时间只给一个人用（看门狗 / 回复）


async def _enter_notifications(page):
    """先让页面停在站内普通页面，再点侧栏通知入口进通知页（看门狗、回复、get_notifications 共用，都在同一个主标签页里）。"""
    if re.search(r'/explore/[0-9a-f]{20,}', page.url or ''):  # 停在笔记弹窗上：先像真人一样按 Esc 关掉
        try:
            await page.keyboard.press('Escape')
            await asyncio.sleep(_random.uniform(1.0, 2.0))
        except Exception:
            pass
    if 'xiaohongshu.com' not in page.url or '/notification' in page.url or re.search(r'/explore/[0-9a-f]{20,}', page.url or ''):
        await _go_home(page)
    else:
        await asyncio.sleep(_random.uniform(1, 3))
    await _watch_open_notifications(page)


async def _watch_leave_notifications(page):
    """看完回到发现页（点侧栏入口，点不到就 goto），让常驻页面停在站内普通页面，下次再点通知入口进来。"""
    try:
        loc = page.locator('a.link-wrapper[href^="/explore"]').first  # 侧栏"首页"入口，别匹配到笔记卡片
        if await loc.count() and await loc.is_visible():
            await _human_click(page, await loc.element_handle())
            await asyncio.sleep(_random.uniform(1.5, 3))
            if '/notification' not in page.url:
                return
        await page.goto("https://www.xiaohongshu.com/explore", timeout=30000)
    except Exception:
        pass


async def _watch_fetch(delay: float = 0, include_follows: bool = True):
    """用常驻通知标签页看通知（评论@ + 新增关注），由 response 监听器负责处理数据。
    和 get_notifications 共用 notifications_page：先停在站内普通页面，再点侧栏通知入口进去。"""
    global _watch_last_fetch, _watch_fetch_scheduled, notifications_page
    if not XHS_WATCH_ON:
        _watch_fetch_scheduled = False
        return
    try:
        if delay:
            await asyncio.sleep(delay)
        if _RateLimit.breaker_message() or not browser_context:
            return
        if _time.time() - _last_tool_ts < 240:  # 刚有工具在用浏览器，别抢常驻页面，下次再看
            return
        if _notif_page_lock.locked():  # 回复正在用常驻页面，这轮不抢
            return
        async with _notif_page_lock:
            _watch_last_fetch = _time.time()
            if not main_page or main_page.is_closed():
                return  # 主标签页不在，这轮不做
            page = main_page
            await _enter_notifications(page)
            await asyncio.sleep(_random.uniform(2, 4))
            await _idle_hover(page)  # 看通知时鼠标随手动一动
            if include_follows:
                tab = page.locator('text="新增关注"').first
                if await tab.count():
                    await _human_click(page, await tab.element_handle())
                    await asyncio.sleep(_random.uniform(2, 4))
                    if _random.random() < 0.5:
                        await _idle_hover(page)
            await asyncio.sleep(_random.uniform(0.5, 1.5))
            await _watch_leave_notifications(page)
    except _RiskBlocked:
        pass
    except Exception as e:
        print(f"[watch] 看通知出错：{e}", file=sys.stderr, flush=True)
    finally:
        _watch_fetch_scheduled = False


async def _watch_on_response(resp):
    if not XHS_WATCH_ON:   # 12-13：看门狗关着时，页面自己的未读轮询不应触发后台去点通知页
        return
    """挂在 browser_context 上的 response 监听器。"""
    global _watch_fetch_scheduled
    url = resp.url
    if 'xiaohongshu.com' not in url:
        return
    try:
        if '/api/sns/web/unread_count' in url:
            d = ((await resp.json()) or {}).get('data') or {}
            if not (d.get('mentions') or d.get('connections')) or _watch_fetch_scheduled:
                return
            gap = _WATCH_FETCH_GAP_DAY if _watch_in_hours() else _WATCH_FETCH_GAP_NIGHT
            if _time.time() - _watch_last_fetch < gap:
                return
            _watch_fetch_scheduled = True
            # 像人一样：看到小红点过一会儿才点开
            asyncio.get_running_loop().create_task(
                _watch_fetch(delay=_random.uniform(40, 180), include_follows=bool(d.get('connections'))))
        elif '/you/mentions' in url:
            _watch_process('mentions', (((await resp.json()) or {}).get('data') or {}).get('message_list') or [])
        elif '/you/connections' in url:
            _watch_process('connections', (((await resp.json()) or {}).get('data') or {}).get('message_list') or [])
    except Exception:
        pass


# ── 私信看门狗 ─────────────────────────────────────────────
# 触发：页面常驻的推送 WebSocket（wss://apppush-rws.xiaohongshu.com）收到非心跳帧（t=0 是心跳，新私信是 t=4）
# 确认：重新加载 /explore，读页面自己请求的 chat/get_unread（每个会话的未读数）和 v3/chats（最后一条消息）
# 不点开会话，所以不会标已读。兜底：_watch_loop 每轮也查一次（WebSocket 可能没挂上）。
_dm_check_scheduled = False
_dm_check_lock = asyncio.Lock()


def _watch_on_ws(ws):
    try:
        if 'apppush' not in ws.url:
            return
        opened = _time.time()

        def _on_frame(payload):
            try:
                if _time.time() - opened < 25:  # 刚连上时会推一批初始数据，忽略
                    return
                txt = payload if isinstance(payload, str) else payload.decode('utf-8', 'ignore')
                if json.loads(txt).get('t') in (0, None):  # t=0 是心跳；实测新私信推送是 t=4，初始数据是 t=2，其余非心跳帧都当触发信号（有去重和未读数二次确认）
                    return
            except Exception:
                return
            _dm_schedule()

        ws.on("framereceived", _on_frame)
    except Exception:
        pass


def _dm_schedule():
    global _dm_check_scheduled
    if not XHS_WATCH_ON or _dm_check_scheduled:
        return
    _dm_check_scheduled = True
    asyncio.get_running_loop().create_task(_watch_dm_check(delay=_random.uniform(15, 60), retries=3))


def _watch_dm_process(unread: dict, chats: list):
    """unread: {chat_user_id: 未读数}；chats: v3/chats 的会话列表。有新的未读私信就写唤醒日志。"""
    try:
        by_id = {c.get('chat_user_id'): c for c in chats}
        with _watch_db() as conn:
            first_run = conn.execute("SELECT COUNT(*) FROM notif_seen WHERE msg_id LIKE 'dm:%'").fetchone()[0] == 0
            new = []
            for uid, n in unread.items():
                if not n:
                    continue
                c = by_id.get(uid) or {}
                key = f"dm:{uid}:{c.get('last_msg_time', '')}:{n}"
                if conn.execute("SELECT 1 FROM notif_seen WHERE msg_id=?", (key,)).fetchone():
                    continue
                conn.execute("INSERT OR IGNORE INTO notif_seen (msg_id, seen_at) VALUES (?, ?)", (key, _time.time()))
                new.append((uid, n, c))
            if first_run:  # 留个标记，否则首次没有未读时基线永远"未完成"，之后第一条真私信会被吞掉
                conn.execute("INSERT OR IGNORE INTO notif_seen (msg_id, seen_at) VALUES ('dm:init', ?)", (_time.time(),))
    except Exception as e:
        print(f"[watch] 读写私信已见记录失败: {e}", file=sys.stderr, flush=True)
        return
    if first_run:
        print(f"[watch] 私信首次运行，{len(new)} 个未读会话记为已见，不叫醒", file=sys.stderr, flush=True)
        return
    if not new:
        return
    lines, prio = [], False
    for uid, n, c in new:
        info = c.get('info') or {}
        nick = info.get('user_name') or info.get('nickname') or '?'
        is_prio = uid in XHS_PRIORITY or nick in XHS_PRIORITY
        prio = prio or is_prio
        last = (c.get('last_msg_content') or '').replace('\n', ' ')[:80]
        lines.append(("⚡" if is_prio else "") + f"💌 {nick} 给你发了私信（未读 {n} 条）：{last}\n   chat_user_id: {uid}")
    _wake_write("📕 小红书·关联号私信" if prio else "📕 小红书私信",
                f"小红书有 {len(lines)} 个会话有新私信：\n" + "\n".join(lines) +
                "\n（看对话用 read_chat(昵称)，会标已读；回复用 send_chat(昵称, 内容)）",
                "xhs_priority_dm" if prio else "xhs_dm")
    print(f"[watch] 已写私信唤醒日志：{len(lines)} 个会话", file=sys.stderr, flush=True)


async def _watch_dm_check(delay: float = 0, retries: int = 0):
    """重新加载 /explore，抓 get_unread 和 v3/chats，判断有没有新私信。和其他用常驻页面的操作共用 _notif_page_lock。"""
    global _dm_check_scheduled, notifications_page
    try:
        if delay:
            await asyncio.sleep(delay)
        for attempt in range(retries + 1):
            if _RateLimit.breaker_message() or not browser_context:
                return
            if _time.time() - _last_tool_ts < 240 or _notif_page_lock.locked():  # 工具/回复在用页面，等一会儿再来
                if attempt < retries:
                    await asyncio.sleep(_random.uniform(60, 120))
                    continue
                return
            break
        async with _notif_page_lock:
            if not main_page or main_page.is_closed():
                return  # 主标签页不在，这轮不做
            page = main_page
            cap = {'unread': None, 'chats': []}

            async def on_resp(r):
                try:
                    if '/api/im/web/chat/get_unread' in r.url:
                        cap['unread'] = ((await r.json()).get('data') or {}).get('user_chat_unread_counts') or {}
                    elif '/api/im/web/v3/chats?' in r.url:
                        cap['chats'].extend(((await r.json()).get('data') or {}).get('chats') or [])
                except Exception:
                    pass

            page.on('response', on_resp)
            try:
                await page.goto("https://www.xiaohongshu.com/explore", timeout=30000)
                for _ in range(30):
                    if cap['unread'] is not None and cap['chats']:
                        break
                    await asyncio.sleep(0.5)
                await asyncio.sleep(_random.uniform(1, 2))
            finally:
                page.remove_listener('response', on_resp)
            if cap['unread'] is not None:
                _watch_dm_process(cap['unread'], cap['chats'])
    except _RiskBlocked:
        pass
    except Exception as e:
        print(f"[watch] 查私信出错：{e}", file=sys.stderr, flush=True)
    finally:
        _dm_check_scheduled = False


async def _watch_loop():
    """兜底巡查：每 30~60 分钟看一次通知并把攒着的写出去（只在 XHS_WATCH_HOURS 时段内）。
    顺带保证浏览器开着，这样页面自己的 unread_count 轮询才能跑起来。"""
    await asyncio.sleep(_random.uniform(2, 6) * 60)
    while True:
        try:
            if _watch_in_hours() and not _RateLimit.breaker_message():
                if await ensure_browser(_from_idle=True):
                    if _time.time() - _watch_last_fetch > _WATCH_FETCH_GAP_DAY:
                        await _watch_fetch()
                    _watch_flush()
                    await _watch_dm_check()
        except _RiskBlocked:
            pass
        except Exception as e:
            print(f"[watch] 巡查出错：{e}", file=sys.stderr, flush=True)
        await asyncio.sleep(_random.uniform(30, 60) * 60)


# ── 闲逛（养号）：后台定时随机刷首页、点开几篇看看，不经过 LLM，不点赞不评论 ──────
IDLE_HOURS = (9, 23)            # 只在 9:00~23:00 之间闲逛
IDLE_GAP_HOURS = (1.5, 5.0)     # 两次闲逛之间隔 1.5~5 小时（随机），一天大约 3~5 次
IDLE_QUIET_AFTER_TOOL = 15 * 60 # 工具刚用过 15 分钟内不闲逛
_last_tool_ts = 0.0
_idle_abort = False
_idle_started = False


def _idle_should_stop() -> bool:
    return _idle_abort or bool(_RateLimit.breaker_message())


async def _idle_session():
    global _idle_abort
    _idle_abort = False
    ok = await ensure_browser(_from_idle=True)
    if not ok or not browser_context:
        print("[idle] 浏览器未就绪或未登录，跳过本次闲逛", file=sys.stderr, flush=True)
        return
    page = await browser_context.new_page()
    page.set_default_timeout(30000)
    opened = 0
    target_open = _random.randint(1, 3)
    try:
        await page.goto("https://www.xiaohongshu.com/explore", timeout=30000)
        await _rand_sleep(_random.uniform(3, 6))
        for _ in range(_random.randint(4, 9)):
            if _idle_should_stop():
                break
            vp = await _vp(page)
            await _human_move(page, vp['width'] * _random.uniform(0.2, 0.8), vp['height'] * _random.uniform(0.3, 0.7))
            await _human_wheel(page, _random.randint(300, 900))
            await asyncio.sleep(_random.uniform(2, 7))
            if opened >= target_open or _random.random() > 0.45:
                continue
            # 在当前视口里随便挑一张卡片点开
            idxs = await page.evaluate("""() => [...document.querySelectorAll('section.note-item a.cover')]
                .map((a, i) => { const r = a.getBoundingClientRect(); return (r.top > 60 && r.bottom < innerHeight - 20) ? i : -1; })
                .filter(i => i >= 0)""")
            if not idxs:
                continue
            card = await page.locator('section.note-item a.cover').nth(_random.choice(idxs)).element_handle()
            await _human_click(page, card)
            await asyncio.sleep(_random.uniform(3, 6))
            for _ in range(_random.randint(1, 4)):  # 在笔记里看看图文和评论
                if _idle_should_stop():
                    break
                await _human_wheel(page, _random.randint(150, 500))
                await asyncio.sleep(_random.uniform(2, 6))
            await asyncio.sleep(_random.uniform(4, 20))
            await page.keyboard.press('Escape')
            await asyncio.sleep(_random.uniform(1.5, 3.5))
            if '/explore/' in page.url:  # 万一不是弹窗而是整页跳转
                await page.go_back()
                await asyncio.sleep(_random.uniform(2, 4))
            opened += 1
        print(f"[idle] 闲逛结束：点开 {opened} 篇{'（被打断）' if _idle_abort else ''}", file=sys.stderr, flush=True)
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def _idle_loop():
    await asyncio.sleep(_random.uniform(10, 30) * 60)  # 服务启动后先等一阵
    while True:
        try:
            hour = datetime.now().hour
            quiet = _time.time() - _last_tool_ts < IDLE_QUIET_AFTER_TOOL
            if IDLE_HOURS[0] <= hour < IDLE_HOURS[1] and not quiet and not _RateLimit.breaker_message():
                await _idle_session()
            else:
                print(f"[idle] 跳过（{'时段外' if not (IDLE_HOURS[0] <= hour < IDLE_HOURS[1]) else '刚用过工具' if quiet else '熔断中'}）",
                      file=sys.stderr, flush=True)
        except _RiskBlocked:
            pass
        except Exception as e:
            print(f"[idle] 闲逛出错：{e}", file=sys.stderr, flush=True)
        await asyncio.sleep(_random.uniform(*IDLE_GAP_HOURS) * 3600)


# ── 空闲自动关 Chrome ────────────────────────────────────────────────────
# 看门狗和闲逛都关着时，MCP 一小时没被用过就把 Chrome 关掉（省内存，这台 CPU 老）；下次调用工具会自动重新拉起。
# 环境变量 XHS_AUTOCLOSE_MIN 可改分钟数，0 = 不自动关。
# 桌面日常 Chrome 和 MCP 共用同一个进程：若有非小红书标签页（说明有人在用），不关。
XHS_AUTOCLOSE_MIN = int(os.environ.get("XHS_AUTOCLOSE_MIN", "60"))
_autoclose_started = False
_proc_start_ts = _time.time()


def _cdp_foreign_tabs() -> list:
    """返回非小红书/非空白的标签页 URL（说明有人在用 Chrome 做别的事）。查询失败时保守地当作有。"""
    import urllib.request
    try:
        tabs = json.loads(urllib.request.urlopen(f"{CDP_URL}/json", timeout=3).read())
    except Exception:
        return ["<查询失败>"]
    out = []
    for t in tabs:
        if t.get("type") != "page":
            continue
        u = t.get("url", "")
        if "xiaohongshu.com" in u or u.startswith("about:blank") or u.startswith("chrome://newtab") or u.startswith("chrome-search://"):
            continue
        out.append(u)
    return out


async def _autoclose_chrome():
    """优雅关闭 Chrome（CDP Browser.close，cookie 会落盘），并重置连接状态。"""
    global browser_instance, browser_obj, browser_context, main_page, notifications_page, is_logged_in
    try:
        sess = await browser_obj.new_browser_cdp_session()
        await sess.send("Browser.close")
    except Exception as e:
        print(f"[autoclose] Browser.close 出错（可能已关）：{e}", file=sys.stderr, flush=True)
    try:
        if browser_instance is not None:
            await browser_instance.stop()
    except Exception:
        pass
    browser_instance = None
    browser_obj = None
    browser_context = None
    main_page = None
    notifications_page = None
    is_logged_in = False


async def _autoclose_loop():
    while True:
        await asyncio.sleep(300)
        try:
            if XHS_AUTOCLOSE_MIN <= 0 or browser_context is None or not _cdp_alive():
                continue
            idle = _time.time() - max(_last_tool_ts, _proc_start_ts)
            if idle < XHS_AUTOCLOSE_MIN * 60:
                continue
            foreign = _cdp_foreign_tabs()
            if foreign:
                print(f"[autoclose] 空闲 {int(idle/60)} 分钟，但有非小红书标签页，不关：{foreign[:2]}", file=sys.stderr, flush=True)
                continue
            print(f"[autoclose] 空闲 {int(idle/60)} 分钟，关闭 Chrome", file=sys.stderr, flush=True)
            await _autoclose_chrome()
        except Exception as e:
            print(f"[autoclose] 出错：{e}", file=sys.stderr, flush=True)


@_asynccontextmanager
async def _lifespan(server):
    global _idle_started
    if not _idle_started and os.environ.get("XHS_IDLE", "1") != "0":
        _idle_started = True
        asyncio.get_running_loop().create_task(_idle_loop())
        print("[idle] 闲逛任务已启动", file=sys.stderr, flush=True)
    global _watch_started
    if not _watch_started and XHS_WATCH_ON:
        _watch_started = True
        asyncio.get_running_loop().create_task(_watch_loop())
        print(f"[watch] 通知看门狗已启动，日志 {XHS_WAKE_LOG}，关联号 {len(XHS_PRIORITY)} 个", file=sys.stderr, flush=True)
    global _autoclose_started
    if not _autoclose_started and not XHS_WATCH_ON and os.environ.get("XHS_IDLE", "1") == "0" and XHS_AUTOCLOSE_MIN > 0:
        _autoclose_started = True
        asyncio.get_running_loop().create_task(_autoclose_loop())
        print(f"[autoclose] 空闲 {XHS_AUTOCLOSE_MIN} 分钟自动关 Chrome 已启动", file=sys.stderr, flush=True)
    yield


@mcp.tool()
async def follow_user(user: str, xsec_token: str = "") -> str:
    """关注一个用户。会先在对方主页看一会儿笔记再点关注，已关注的不会重复点。

    示例: follow_user(user="hex id")

    Args:
        user: 小红书号（纯数字）或 hex id
        xsec_token: 用户主页的 xsec_token，可留空（search_user 查过的会自动用缓存）
    """
    user_id = user
    _rl = _RateLimit.check('follow')
    if _rl:
        return _rl
    if not await ensure_browser():
        return "请先登录小红书账号"
    token = xsec_token or _user_token_cache.get(user_id, '')
    page = None
    opened_new = False
    try:
        # 像真人：在搜索结果里点作者（新标签页打开主页）；找不到链接才直接打开
        page, opened_new = await _open_profile_human(main_page, user_id, token)
        await _dwell(page, _random.uniform(3, 5))
        nick = await page.evaluate("() => (document.querySelector('.user-nickname, [class*=\"user-name\"]')||{}).innerText || ''")
        # 先看看对方的笔记，再回到顶部点关注
        for _ in range(_random.randint(1, 3)):
            await _human_wheel(page, _random.randint(300, 700))
            await asyncio.sleep(_random.uniform(2, 5))
        await _human_wheel(page, -3000)
        await asyncio.sleep(_random.uniform(1.5, 3))

        btn = page.locator('button.follow-button').first
        if not await btn.count():
            return f"找不到关注按钮（{nick or user_id}），可能是自己的主页或页面没加载出来"
        state = (await btn.inner_text()).strip()
        if '已关注' in state or '互相关注' in state:
            return f"已经关注过 {nick or user_id} 了（{state}）"
        await _human_click(page, await btn.element_handle())
        await _rand_sleep(2)
        risk = await _detect_risk(page)
        if risk:
            _RateLimit.trip(risk)
            return f"🛑 点关注后检测到风控（{risk}），已熔断。请到浏览器确认是否关注成功。"
        after = (await btn.inner_text()).strip()
        if '已关注' in after or '互相关注' in after:
            _RateLimit.record('follow')
            _record_comment('followed', user_id, content=nick)
            return f"✅ 已关注 {nick or user_id}（{after}）"
        return f"⚠️ 点了关注，但按钮还是「{after}」，请到浏览器确认"
    finally:
        await asyncio.sleep(_random.uniform(0.5, 1.5))
        if opened_new and page is not None:
            try:
                await page.close()
                await main_page.bring_to_front()
            except Exception:
                pass


@mcp.tool()
def risk_status(clear: bool = False) -> str:
    """查看小红书风控熔断状态。clear=True 时解除熔断（仅在已于浏览器里手动通过验证后使用）。"""
    if clear:
        _RateLimit.clear()
        return "✅ 已解除风控熔断。建议先慢一点，过一阵再评论/点赞。"
    msg = _RateLimit.breaker_message()
    if msg:
        return msg
    try:
        with _rl_db() as conn:
            row = conn.execute("SELECT reason, tripped_at, trip_count FROM risk_state WHERE id=1").fetchone()
    except Exception:
        row = None
    if row and row[1]:
        return f"🟢 当前未熔断。上次触发：{datetime.fromtimestamp(row[1]).strftime('%m-%d %H:%M')}（{row[0]}），累计 {row[2]} 次。"
    return "🟢 当前未熔断，从未触发过。"


@mcp.tool()
async def login() -> str:
    """登录小红书账号。首次使用或 session 过期时调用，其他工具会自动检测登录状态，无需每次手动调用。"""
    global is_logged_in

    await ensure_browser()

    if not main_page:
        return "浏览器初始化失败，请重试"

    # 始终导航到首页验证实际登录状态（不信任内存里的 is_logged_in，cookie 可能已过期）
    await main_page.goto("https://www.xiaohongshu.com", timeout=60000)
    await _rand_sleep(3)

    # 查找登录按钮，不存在说明 cookie 有效、已经登录
    login_elements = await main_page.query_selector_all('text="登录"')
    if not login_elements:
        is_logged_in = True
        return "已登录小红书账号"

    # 需要登录，等待用户在浏览器里扫码完成
    max_wait_time = 180  # 最多等 3 分钟
    wait_interval = 5
    waited_time = 0

    while waited_time < max_wait_time:
        still_login = await main_page.query_selector_all('text="登录"')
        if not still_login:
            is_logged_in = True
            await _rand_sleep(2)
            return "登录成功！"
        await asyncio.sleep(wait_interval)
        waited_time += wait_interval

    return "登录等待超时，请重试。"

async def _search_via_ui(page, keywords: str) -> bool:
    """像真人一样搜索：停在（或先打开）小红书站内页，点搜索框、输入关键词、回车，等结果出来。
    成功返回 True；任何一步失败返回 False，调用方退回直接打开搜索链接。"""
    try:
        cur = page.url or ""
        if "xiaohongshu.com" not in cur or "/login" in cur or "website-login" in cur or "/404" in cur:
            await page.goto("https://www.xiaohongshu.com/explore", timeout=60000)
            await _rand_sleep(_random.uniform(2.5, 4.5))
        if re.search(r'/explore/[0-9a-f]{24}', page.url or ''):   # 12-13：笔记弹层开着先 Esc，不然点搜索框会点到遮罩上
            await page.keyboard.press('Escape')
            await asyncio.sleep(_random.uniform(0.8, 1.8))
        try:   # 12-14：已经停在同一个词的搜索结果页，不再重新输入
            from urllib.parse import urlparse as _up, parse_qs as _pq
            _u = _up(page.url or '')
            if '/search_result' in _u.path and (_pq(_u.query).get('keyword') or [''])[0] == keywords \
                    and await page.query_selector('section.note-item'):
                print("[search] 已在同一个词的结果页，不重搜", file=sys.stderr, flush=True)
                await asyncio.sleep(_random.uniform(0.8, 2.0))
                return True
        except Exception:
            pass
        box = None
        for sel in ('#search-input', 'input.search-input', 'input[placeholder*="搜索"]'):
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                box = el
                break
        if not box:
            return False
        await _human_click(page, element=box)
        await _rand_sleep(_random.uniform(0.4, 1.0))
        await page.keyboard.press("Control+A")
        await asyncio.sleep(_random.uniform(0.05, 0.15))
        await page.keyboard.press("Backspace")
        await _human_type(page, keywords)
        await _rand_sleep(_random.uniform(0.5, 1.3))
        await page.keyboard.press("Enter")
        await page.wait_for_url(re.compile(r"search_result"), timeout=15000)
        await _wait_js(page, 
            "() => { const f = window.__INITIAL_STATE__?.search?.feeds; const v = f && (f.value !== undefined ? f.value : f._value); return !!(v && v.length); }",
            timeout=20000)
        return True
    except Exception as e:
        print(f"[search] 搜索框路径失败，改用直接链接：{str(e)[:100]}", file=sys.stderr, flush=True)
        return False


@mcp.tool()
async def search_notes(keywords: str, limit: int = 20, verbose: bool = False) -> str:
    """根据关键词搜索笔记。没有直链、只有关键词时使用。已有笔记链接时直接用 get_note_content，不要用搜索代替。

    示例: search_notes(keywords="人机恋", limit=5)

    Args:
        keywords: 搜索关键词
        limit: 返回结果数量限制（默认20，最多100）
        verbose: False（默认）只返回标题、作者、点赞、链接；
                 True 额外返回笔记ID和xsecToken（需要对该笔记点赞/收藏/查看作者时用）
    """
    _rl = _RateLimit.check('search')
    if _rl:
        return _rl

    login_status = await ensure_browser(require_login=False)
    if not login_status:
        return "请先登录小红书账号"
    if not is_logged_in:
        return "⚠️ 小红书当前是未登录（游客）状态，搜索会返回空结果。请先在 Chrome 里扫码登录后再试。"

    if not main_page:
        return "浏览器初始化失败，请重试"

    target_count = min(limit, 100)
    search_url = f"https://www.xiaohongshu.com/search_result?keyword={quote(keywords)}&source=web_explore_feed"

    try:
        if not await _search_via_ui(main_page, keywords):
            await main_page.goto(search_url, timeout=60000)

        # 等待 __INITIAL_STATE__ 加载
        await _wait_js(main_page, 
            "() => window.__INITIAL_STATE__ !== undefined",
            timeout=30000
        )
        await _rand_sleep(2)

        def extract_feeds_js():
            return """
            () => {
                const state = window.__INITIAL_STATE__;
                if (!state?.search?.feeds) return '[]';
                const feeds = state.search.feeds;
                const feedsData = feeds.value !== undefined ? feeds.value : feeds._value;
                return feedsData ? JSON.stringify(feedsData) : '[]';
            }
            """

        unique_items = {}

        async def collect_feeds():
            raw = await main_page.evaluate(extract_feeds_js())
            feeds = json.loads(raw) if raw else []
            for item in feeds:
                item_id = item.get('id')
                if item_id and item_id not in unique_items:
                    note_card = item.get('noteCard') or item.get('note_card') or {}
                    user = note_card.get('user') or {}
                    interact = note_card.get('interactInfo') or note_card.get('interact_info') or {}
                    cover = note_card.get('cover') or {}
                    _remember_note_token(item_id, item.get('xsec_token') or item.get('xsecToken') or '', 'pc_search')
                    unique_items[item_id] = {
                        'id': item_id,
                        'xsecToken': item.get('xsec_token') or item.get('xsecToken') or '',
                        'title': note_card.get('displayTitle') or note_card.get('display_title') or note_card.get('title') or '',
                        'type': note_card.get('type') or 'normal',
                        'author': user.get('nickname') or '',
                        'likes': interact.get('likedCount') or interact.get('liked_count') or '0',
                    }

        # 首屏
        await collect_feeds()

        # 滚动加载更多
        no_new = 0
        while len(unique_items) < target_count and no_new < 3:
            prev = len(unique_items)
            await _wheel_by(main_page, 800)
            await _rand_sleep(1.5)
            await collect_feeds()
            if len(unique_items) == prev:
                no_new += 1
            else:
                no_new = 0

        items = list(unique_items.values())[:target_count]

        if not items:
            return f"未找到与\"{keywords}\"相关的笔记"

        result = f"搜索「{keywords}」，共找到 {len(items)} 条笔记：\n\n"
        for i, item in enumerate(items, 1):
            url = f"https://www.xiaohongshu.com/explore/{item['id']}?xsec_token={item['xsecToken']}&xsec_source=pc_search"
            if verbose:
                result += (
                    f"{i}. 【{item['title'] or '无标题'}】  {item['type']}\n"
                    f"   作者: {item['author']}  ❤️{item['likes']}\n"
                    f"   笔记ID: {item['id']}\n"
                    f"   xsecToken: {item['xsecToken']}\n"
                    f"   链接: {url}\n\n"
                )
            else:
                result += (
                    f"{i}. 【{item['title'] or '无标题'}】  {item['author']}  ❤️{item['likes']}\n"
                    f"   {url}\n\n"
                )
        _RateLimit.record('search')
        return result

    except Exception as e:
        return f"搜索笔记时出错: {str(e)}"

# ── 视频笔记：note.type 分流 → 千问 Omni（链接直传）→ Gemini 兜底 → 只给关键帧 ──────
_VIDEO_MAX_SECS = 1800       # 超过 30 分钟不自动分析，只给元信息
_VIDEO_MAX_BYTES = 300 * 1024 * 1024
_QWEN_BASE = "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1"
_QWEN_MODEL = os.environ.get("XHS_QWEN_MODEL", "qwen3.8-omni-flash")
# 千问"思考模式"：默认关（实测 16~33s、约 3 分钱）；XHS_VIDEO_THINKING=1 打开（实测 106~261s、约 5~9 分钱，思考占输出 90% 以上；单条视频对照里台词准确度无差别）
_VIDEO_THINKING = os.environ.get("XHS_VIDEO_THINKING", "0").strip().lower() in ("1", "true", "yes", "on")
_QWEN_READ_TIMEOUT = 420 if _VIDEO_THINKING else 240
_GEMINI_VIDEO_MODELS = ["gemini-3.6-flash", "gemini-3.8-flash"]
_VIDEO_PROMPT = (
    "请用中文分析这个视频：\n"
    "1) 先仔细听音轨，说明里面有什么声音（人声 / 背景音乐 / 环境音）。\n"
    "2) 有人说话就逐句转写，带大致时间戳；说话人用自然的称呼区分（如“男子”“画外音”“女声”），不要用 A/B。"
    "画面上有字幕/屏幕文字也逐条抄出来。只有确实全程没有人声时，才写“无人声”，并说明听到的是什么。\n"
    "3) 用一小段话概括画面内容和整体想表达的意思。\n"
    "只写你确实看到/听到的，听不清的标注“听不清”，不要编造。"
)

def _load_dashscope_key() -> str:
    """读 DASHSCOPE_API_KEY（环境变量，或同目录 .env 里的 KEY=VALUE；不进代码、不进日志）"""
    return os.environ.get("DASHSCOPE_API_KEY", "").strip()

async def _get_video_info(page):
    """从 __INITIAL_STATE__ 读笔记类型；视频笔记返回 {type, duration, streams}，图文返回 {type:'normal'}。"""
    return await page.evaluate("""() => {
        try {
            const st = window.__INITIAL_STATE__;
            const map = (st && st.note && st.note.noteDetailMap) || {};
            const cur = st && st.note && st.note.currentNoteId;
            const cur_id = (cur && (cur.value !== undefined ? cur.value : cur)) || "";
            const item = map[cur_id] || Object.values(map)[0];
            const n = item && (item.note || item);
            if (!n) return {type: ""};
            const out = {type: n.type || "normal", duration: 0, streams: []};
            const v = n.video;
            if (out.type === "video" && v) {
                out.duration = (v.capa && v.capa.duration) || 0;
                const s = (v.media && v.media.stream) || {};
                for (const k of Object.keys(s))
                    for (const x of (s[k] || []))
                        out.streams.push({url: x.masterUrl || "", backup: x.backupUrls || [], size: x.size || 0,
                                          w: x.width || 0, h: x.height || 0, codec: x.videoCodec || "", dur: x.duration || 0});
            }
            return out;
        } catch (e) { return {type: "", err: String(e)}; }
    }""")

def _sorted_streams(info):
    st = [x for x in info.get("streams", []) if x.get("url")]
    st.sort(key=lambda x: x.get("size") or 1 << 60)   # 最小的先（只为理解内容，不要高清）
    return st

def _qwen_video_sync(url, timeout=None):
    """千问 Omni：把视频链接直接交给它（它自己去拉），关掉思考模式（否则慢 4 倍、贵 2 倍）。返回 (文字, 用量dict)。"""
    key = _load_dashscope_key()
    if not key:
        raise RuntimeError("未配置 DASHSCOPE_API_KEY（环境变量或同目录 .env）")
    body = {
        "model": _QWEN_MODEL, "modalities": ["text"], "stream": True,
        "stream_options": {"include_usage": True}, "enable_thinking": _VIDEO_THINKING,
        "messages": [{"role": "user", "content": [
            {"type": "video_url", "video_url": {"url": url}},
            {"type": "text", "text": _VIDEO_PROMPT}]}],
    }
    out, usage = [], {}
    with requests.post(_QWEN_BASE + "/chat/completions", json=body, stream=True, timeout=(15, timeout or _QWEN_READ_TIMEOUT),
                       headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}) as r:
        if r.status_code != 200:
            raise RuntimeError(f"千问 HTTP {r.status_code}: {r.text[:300]}")
        for raw in r.iter_lines(decode_unicode=True):
            if not raw or not raw.startswith("data:"):
                continue
            d = raw[5:].strip()
            if d == "[DONE]":
                break
            try:
                j = json.loads(d)
            except Exception:
                continue
            if j.get("error"):
                raise RuntimeError(f"千问报错: {str(j['error'])[:300]}")
            for ch in j.get("choices") or []:
                t = (ch.get("delta") or {}).get("content")
                if t:
                    out.append(t)
            if j.get("usage"):
                usage = j["usage"]
    text = "".join(out).strip()
    if not text:
        raise RuntimeError("千问返回为空")
    return text, usage

async def _download_video_browser(page, info, save_dir):
    """12-13（审查第 14 条）：先让浏览器自己下视频（隔离世界里 fetch，同一个浏览器、同一套网络栈和指纹，页面脚本看不到），
    失败（跨域不让读、太大）再退回 Python requests。只取 40MB 以内的流。返回 (path, err)。"""
    for st in _sorted_streams(info):
        if st.get("size", 0) and st["size"] > 40 * 1024 * 1024:
            continue
        for u in [st["url"]] + list(st.get("backup") or []):
            try:
                b64 = await page.evaluate("""async (u) => {
                    const r = await fetch(u, {credentials: 'omit'});
                    if (!r.ok) return null;
                    const blob = await r.blob();
                    if (blob.size > 40 * 1024 * 1024) return null;
                    return await new Promise(res => { const fr = new FileReader(); fr.onload = () => res(String(fr.result).split(',')[1] || null); fr.onerror = () => res(null); fr.readAsDataURL(blob); });
                }""", u)
                if b64:
                    import base64 as _b64
                    path = os.path.join(save_dir, "video.mp4")
                    with open(path, "wb") as f:
                        f.write(_b64.b64decode(b64))
                    print(f"[video] 浏览器内下载 {os.path.getsize(path)//1024}KB", file=sys.stderr, flush=True)
                    return path, ""
            except Exception as e:
                print(f"[video] 浏览器内下载失败：{str(e)[:80]}", file=sys.stderr, flush=True)
    return None, "浏览器内下载失败"


def _download_video_sync(info, save_dir):
    """下载最小的流到本地（Gemini 兜底、抽帧用）。签名链接不需要登录态；主链失败换备用链接。"""
    last_err = "页面里没找到视频地址"
    for st in _sorted_streams(info):
        if st.get("size", 0) > _VIDEO_MAX_BYTES:
            last_err = "视频文件过大"
            continue
        for u in [st["url"]] + list(st.get("backup") or []):
            try:
                path = os.path.join(save_dir, "video.mp4")
                with requests.get(u, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.xiaohongshu.com/"},
                                  stream=True, timeout=30) as r:
                    if r.status_code != 200:
                        last_err = f"HTTP {r.status_code}"
                        continue
                    n = 0
                    with open(path, "wb") as f:
                        for chunk in r.iter_content(1 << 16):
                            n += len(chunk)
                            if n > _VIDEO_MAX_BYTES:
                                raise RuntimeError("视频超过大小上限")
                            f.write(chunk)
                if n > 0:
                    return path, ""
            except Exception as e:
                last_err = str(e)
    return None, last_err

def _gemini_video_sync(path):
    """Gemini 兜底：转 480p H.264 再上传（小、快、稳）；遇到 503 等瞬时错误重试。返回 (文字, 模型名)。"""
    import subprocess, time as _t
    from google import genai
    key = _load_gemini_key()
    if not key:
        raise RuntimeError("未配置 GEMINI_API_KEY")
    small = os.path.join(os.path.dirname(path), "small.mp4")
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", path, "-vf", "scale=-2:480", "-c:v", "libx264",
                        "-preset", "veryfast", "-crf", "28", "-c:a", "aac", "-b:a", "64k", small],
                       check=True, timeout=300)
        up_path = small
    except Exception:
        up_path = path
    c = genai.Client(api_key=key)
    f = c.files.upload(file=up_path)
    t0 = _t.time()
    while str(f.state).endswith("PROCESSING") and _t.time() - t0 < 120:
        _t.sleep(3)
        f = c.files.get(name=f.name)
    last = ""
    for model in _GEMINI_VIDEO_MODELS:
        for attempt in range(3):
            try:
                r = c.models.generate_content(model=model, contents=[f, _VIDEO_PROMPT])
                if r.text:
                    return r.text.strip(), model
            except Exception as e:
                last = f"{model}: {str(e)[:160]}"
                _t.sleep(4 * (attempt + 1))
    raise RuntimeError("Gemini 全部失败：" + last)

def _gemini_video_url_sync(url):
    """Gemini 兜底第一步：直接把视频链接当文件交给 Gemini（它自己去拉，不下载不转码）。遇 503 等瞬时错误重试。
    返回 (文字, 模型名)；http 链接不行时换 https 再试一次。"""
    import time as _t
    from google import genai
    from google.genai import types
    key = _load_gemini_key()
    if not key:
        raise RuntimeError("未配置 GEMINI_API_KEY")
    c = genai.Client(api_key=key)
    urls = [url] + ([url.replace("http://", "https://", 1)] if url.startswith("http://") else [])
    last = ""
    for u in urls:
        url_dead = False
        for model in _GEMINI_VIDEO_MODELS:
            for attempt in range(3):
                try:
                    r = c.models.generate_content(model=model, contents=[
                        types.Part(file_data=types.FileData(file_uri=u, mime_type="video/mp4")), _VIDEO_PROMPT])
                    if r.text:
                        return r.text.strip(), model
                except Exception as e:
                    last = f"{model}: {str(e)[:160]}"
                    if "models/" in last and ("no longer available" in last or "not found for API" in last):
                        break   # 模型名下线：换下一个模型
                    # 链接本身拉不到/不被接受（跟模型忙不忙无关）：别重试、别换模型，直接换下一种链接或交给下一级兜底
                    if any(k in last for k in ("Cannot fetch", "NOT_FOUND", "INVALID_ARGUMENT", "PERMISSION_DENIED", " 400", " 403", " 404")):
                        url_dead = True
                        break
                    _t.sleep(3 * (attempt + 1))   # 503/429 等瞬时错误：退避重试
            if url_dead:
                break
    raise RuntimeError("Gemini 直传链接失败：" + last)

def _extract_frames_sync(path, duration, n=5):
    """ffmpeg 均匀抽 n 张关键帧（640 宽），返回路径列表。"""
    import subprocess
    fdir = tempfile.mkdtemp(prefix="xhs_vframes_")
    dur = float(duration or 0) or 30.0
    out = []
    for i in range(n):
        ts = dur * (i + 0.5) / n
        fp = os.path.join(fdir, f"frame_{i+1:02d}.jpg")
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{ts:.2f}", "-i", path, "-frames:v", "1",
                            "-vf", "scale=640:-2", fp], check=True, timeout=60)
            if os.path.exists(fp):
                out.append(fp)
        except Exception:
            pass
    return out

async def _process_video_note(page, info, title="", include_frames=False):
    """视频笔记：千问链接直传 → Gemini 兜底 → 只给关键帧。返回 (文字块, 帧路径列表)。"""
    dur = info.get("duration") or 0
    if dur and dur > _VIDEO_MAX_SECS:
        return (f"\n\n🎬 这是视频笔记，时长 {dur} 秒（超过 {_VIDEO_MAX_SECS} 秒上限，未自动分析）。"), []
    streams = _sorted_streams(info)
    if not streams:
        return "\n\n🎬 这是视频笔记，但页面里没找到视频地址。", []
    loop = asyncio.get_running_loop()
    errs, analysis, who = [], "", ""
    # 1) 千问：直接给链接（不下载、不转码）
    try:
        analysis, usage = await asyncio.wait_for(
            loop.run_in_executor(None, _qwen_video_sync, streams[0]["url"]), timeout=_QWEN_READ_TIMEOUT + 30)
        who = f"千问 {_QWEN_MODEL}（输入 {usage.get('prompt_tokens', '?')} / 输出 {usage.get('completion_tokens', '?')} tokens）"
    except Exception as e:
        errs.append(f"千问失败：{str(e)[:200]}")
    # 2) Gemini：同样直接给链接（不下载、不转码）
    if not analysis:
        try:
            analysis, model = await asyncio.wait_for(
                loop.run_in_executor(None, _gemini_video_url_sync, streams[0]["url"]), timeout=240)
            who = f"Gemini {model}（千问不可用时的兜底，直传链接）"
        except Exception as e:
            errs.append(f"Gemini 直传链接失败：{str(e)[:200]}")
    # 3)（需要时）下载到本地：Gemini 上传兜底 / 抽帧
    path = ""
    vdir = ""
    if (not analysis) or include_frames:
        vdir = tempfile.mkdtemp(prefix="xhs_video_")
        path, derr = await _download_video_browser(page, info, vdir)
        if not path:
            print("[video] 退回 Python 直接下载", file=sys.stderr, flush=True)
            path, derr = await loop.run_in_executor(None, _download_video_sync, info, vdir)
        if not path:
            errs.append(f"视频下载失败：{derr}")
    if not analysis and path:   # 4) Gemini 上传兜底（转 480p 再上传）
        try:
            analysis, model = await asyncio.wait_for(
                loop.run_in_executor(None, _gemini_video_sync, path), timeout=420)
            who = f"Gemini {model}（千问不可用时的兜底）"
        except Exception as e:
            errs.append(f"Gemini 失败：{str(e)[:200]}")
    frames = []
    if path and (include_frames or not analysis):
        try:
            frames = await loop.run_in_executor(None, _extract_frames_sync, path, dur, 5 if analysis else 6)
        except Exception as e:
            errs.append(f"抽帧失败：{e}")
    head = f"\n\n🎬 视频笔记（{dur} 秒）"
    if analysis:
        out = f"{head}，内容如下（听写+画面，可能有错字、说话人对不上，仅供理解大意）：\n{analysis}"
    else:
        out = f"{head}，自动分析失败：" + "；".join(errs) + (
            "。已附关键帧，只能靠画面理解。" if frames else "。")
    if analysis and errs:
        out += "\n（备注：" + "；".join(errs) + "）"
    if frames:
        out += f"\n🖼 关键帧 {len(frames)} 张已随结果以图片附上。"
    return out, frames

@mcp.tool()
async def get_note_content(note: str, include_images: bool = True, include_comments: bool = True, include_video_frames: bool = False) -> Any:
    """获取笔记正文、配图和前15条评论，一次调用返回完整内容。有笔记链接时首选此工具，不要用 search_notes 代替。
    支持完整链接（xiaohongshu.com/explore/...）和短链（xhslink.cn/...）。
    如需获取更多评论，再单独调用 get_note_comments。

    示例: get_note_content(note="笔记链接或 24 位 id", include_comments=False)  # 私信分享的笔记，用 read_chat 给的"链接:"那行

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        include_images: 是否处理配图（默认 True）。
            ≤4张：下载到本地，返回路径供 AI 直接读取图片内容；
            >4张：调用 Gemini 3.6 Flash 分析图片，返回文字描述。
        include_comments: 是否顺带返回前15条评论（默认 True）。只想看正文、不需要评论时传 False。
        include_video_frames: 视频笔记是否额外抽 5 张关键帧附上（默认 False，会多下载一次视频、多花十几秒）。
            视频笔记会自动识别（note.type=video）：千问 Omni 直接读链接，转写口播+概括画面；失败退回 Gemini；再失败只给关键帧。
    """
    url = _note_url(note)
    _rg = _read_gate()
    if _rg:
        return _rg
    _attach_paths = []
    login_status = await ensure_browser(require_login=False)
    if not login_status:
        return "请先登录小红书账号"
    
    if not main_page:  # 添加空检查
        return "浏览器初始化失败，请重试"
        
    try:
        # 使用通用URL处理函数
        processed_url = _add_cached_token(process_url(url))  # 链接没带 xsec_token 时用缓存补
        print(f"处理后的URL: {processed_url}")
        
        # 访问帖子链接，保留完整参数
        _cap, _cap_stop = _start_img_capture(main_page, ttl=180.0)
        _how = await _open_note(main_page, processed_url)
        if _how == 'missing':
            try:
                _cap_stop()
            except Exception:
                pass
            return ("这篇笔记在网页版上打不开：打开后被重定向回首页。常见原因是刚发布还在审核、只在 App 里可见、"
                    "或已删除/设为私密。过一阵再试，或请对方确认笔记状态。")
        if _how == 'dm':   # 私信卡片开在新标签页：抓图监听要挂到新页面上（12-13 审查 bug b）
            try:
                _cap_stop()
            except Exception:
                pass
            _cap2, _cap_stop = _start_img_capture(main_page, ttl=180.0)
            _cap = _cap2
        try:
            _mm = re.search(r'/explore/([0-9a-f]{24})', main_page.url or '')
            if _mm:
                _mark_read(_mm.group(1))
        except Exception:
            pass
        # 12-13（审查第 8 条）：阅读时间不再"先在开头停满、再一口气滚到底"——开头看 30~50%，其余分摊到往下滚的每一步之间。
        # 视频笔记按视频时长看（时长 × 0.4~1.0），看的时候手基本离开鼠标。
        _read_rest = 0.0
        try:
            _vi = await _get_video_info(main_page)
        except Exception:
            _vi = {}
        _glance = _random.uniform(1.5, 3.5)   # 12-13：前台只"扫一眼"、拿内容，剩下的阅读放到返回之后在后台做
        _watch = 0.0
        if (_vi or {}).get("type") == "video" and float(_vi.get("duration") or 0) > 0:
            _watch = max(6.0, min(180.0, float(_vi["duration"]) * _random.uniform(0.4, 1.0)))
            _read_rest = _random.uniform(3, 10)
            print(f"[read] 视频 {_vi['duration']}s，看 {_watch:.1f}s（后台）", file=sys.stderr, flush=True)
        else:
            _rs = await _read_secs(main_page)
            _read_rest = max(0.0, _rs - _glance)
            print(f"[read] 阅读 {_rs:.1f}s（先扫 {_glance:.1f}s 拿内容，其余返回后在后台边滚边看）", file=sys.stderr, flush=True)
        await _dwell(main_page, _glance)
        _tail_page = main_page
        _tail_kicked = [False]

        def _kick_tail():
            if not _tail_kicked[0]:
                _tail_kicked[0] = True
                _start_tail(_tail_read)

        async def _tail_read():
            if _watch:
                await _dwell(_tail_page, _watch, still=0.35)
            await _wheel_to_bottom(_tail_page, 6, read_budget=_read_rest)
        
        # 检查是否加载了错误页面
        if not main_page:  # 添加空检查
            return "浏览器初始化失败，请重试"
            
        error_page = await main_page.evaluate('''
            () => {
                // 检查常见的错误信息
                const errorTexts = [
                    "当前笔记暂时无法浏览",
                    "内容不存在",
                    "页面不存在",
                    "内容已被删除"
                ];
                
                for (const text of errorTexts) {
                    if (document.body.innerText.includes(text)) {
                        return {
                            isError: true,
                            errorText: text
                        };
                    }
                }
                
                return { isError: false };
            }
        ''')
        
        if error_page.get("isError", False):
            return f"无法获取笔记内容: {error_page.get('errorText', '未知错误')}\n请检查链接是否有效或尝试使用带有有效token的完整URL。"
        
        # 增强滚动操作以确保所有内容加载
        if not main_page:  # 添加空检查
            return "浏览器初始化失败，请重试"
            
        await asyncio.sleep(_random.uniform(0.5, 1.2))   # 往下滑/阅读停留挪到返回之后（_tail_read）
        
        # 打印页面结构片段用于分析
        try:
            print("打印页面结构片段用于分析")
            if not main_page:  # 添加空检查
                return "浏览器初始化失败，请重试"
                
            page_structure = await main_page.evaluate('''
                () => {
                    // 获取笔记内容区域
                    const noteContent = document.querySelector('.note-content');
                    const detailDesc = document.querySelector('#detail-desc');
                    const commentArea = document.querySelector('.comments-container, .comment-list');
                    
                    return {
                        hasNoteContent: !!noteContent,
                        hasDetailDesc: !!detailDesc,
                        hasCommentArea: !!commentArea,
                        noteContentHtml: noteContent ? noteContent.outerHTML.slice(0, 500) : null,
                        detailDescHtml: detailDesc ? detailDesc.outerHTML.slice(0, 500) : null,
                        commentAreaFirstChild: commentArea ? 
                            (commentArea.firstElementChild ? commentArea.firstElementChild.outerHTML.slice(0, 500) : null) : null,
                        pageTitle: document.title,
                        bodyText: document.body.innerText.slice(0, 500)
                    };
                }
            ''')
            print(f"页面结构分析: {json.dumps(page_structure, ensure_ascii=False, indent=2)}")
            
            # 再次检查内容是否可见
            if "当前笔记暂时无法浏览" in page_structure.get("bodyText", ""):
                return "无法获取笔记内容: 当前笔记暂时无法浏览\n请检查链接是否有效或尝试使用带有有效token的完整URL。"
        except Exception as e:
            print(f"打印页面结构时出错: {str(e)}")
        
        # 获取帖子内容
        post_content = {}
        
        # 获取帖子标题 - 方法1：使用id选择器
        try:
            print("尝试获取标题 - 方法1：使用id选择器")
            if not main_page:  # 添加空检查
                return "浏览器初始化失败，请重试"
                
            title_element = await main_page.query_selector('#detail-title')
            if title_element:
                title = await title_element.text_content()
                post_content["标题"] = title.strip() if title else "未知标题"
                print(f"方法1获取到标题: {post_content['标题']}")
            else:
                print("方法1未找到标题元素")
                post_content["标题"] = "未知标题"
        except Exception as e:
            print(f"方法1获取标题出错: {str(e)}")
            post_content["标题"] = "未知标题"
        
        # 获取帖子标题 - 方法2：使用class选择器
        if post_content["标题"] == "未知标题":
            try:
                print("尝试获取标题 - 方法2：使用class选择器")
                if not main_page:  # 添加空检查
                    return "浏览器初始化失败，请重试"
                    
                title_element = await main_page.query_selector('.note-content div.title, #noteContainer div.title')
                if title_element:
                    title = await title_element.text_content()
                    post_content["标题"] = title.strip() if title and title.strip() != "温馨提示" else "未知标题"
                    print(f"方法2获取到标题: {post_content['标题']}")
                else:
                    print("方法2未找到标题元素")
            except Exception as e:
                print(f"方法2获取标题出错: {str(e)}")
        
        # 获取帖子标题 - 方法3：使用JavaScript
        if post_content["标题"] == "未知标题":
            try:
                print("尝试获取标题 - 方法3：使用JavaScript")
                if not main_page:  # 添加空检查
                    return "浏览器初始化失败，请重试"
                    
                title = await main_page.evaluate('''
                    () => {
                        // 尝试多种可能的标题选择器
                        const selectors = [
                            '#detail-title',
                            '.note-content div.title',
                            '#noteContainer div.title',
                            'h1'
                        ];
                        
                        for (const selector of selectors) {
                            const el = document.querySelector(selector);
                            if (el && el.textContent.trim()) {
                                return el.textContent.trim();
                            }
                        }
                        return null;
                    }
                ''')
                if title and title.strip() != "温馨提示":
                    post_content["标题"] = title
                    print(f"方法3获取到标题: {post_content['标题']}")
                else:
                    print("方法3未找到标题元素")
            except Exception as e:
                print(f"方法3获取标题出错: {str(e)}")
        
        # 获取作者 - 方法1：使用username类选择器
        try:
            print("尝试获取作者 - 方法1：使用username类选择器")
            author_element = await main_page.query_selector('span.username')
            if author_element:
                author = await author_element.text_content()
                post_content["作者"] = author.strip() if author else "未知作者"
                print(f"方法1获取到作者: {post_content['作者']}")
            else:
                print("方法1未找到作者元素")
                post_content["作者"] = "未知作者"
        except Exception as e:
            print(f"方法1获取作者出错: {str(e)}")
            post_content["作者"] = "未知作者"
        
        # 获取作者 - 方法2：使用链接选择器
        if post_content["作者"] == "未知作者":
            try:
                print("尝试获取作者 - 方法2：使用链接选择器")
                author_element = await main_page.query_selector('a.name')
                if author_element:
                    author = await author_element.text_content()
                    post_content["作者"] = author.strip() if author else "未知作者"
                    print(f"方法2获取到作者: {post_content['作者']}")
                else:
                    print("方法2未找到作者元素")
            except Exception as e:
                print(f"方法2获取作者出错: {str(e)}")
        
        # 获取作者 - 方法3：使用JavaScript
        if post_content["作者"] == "未知作者":
            try:
                print("尝试获取作者 - 方法3：使用JavaScript")
                author = await main_page.evaluate('''
                    () => {
                        // 尝试多种可能的作者选择器
                        const selectors = [
                            'span.username',
                            'a.name',
                            '.author-wrapper .username',
                            '.info .name'
                        ];
                        
                        for (const selector of selectors) {
                            const el = document.querySelector(selector);
                            if (el && el.textContent.trim()) {
                                return el.textContent.trim();
                            }
                        }
                        return null;
                    }
                ''')
                if author:
                    post_content["作者"] = author
                    print(f"方法3获取到作者: {post_content['作者']}")
                else:
                    print("方法3未找到作者元素")
            except Exception as e:
                print(f"方法3获取作者出错: {str(e)}")
        
        # 获取发布时间 - 方法1：使用date类选择器
        try:
            print("尝试获取发布时间 - 方法1：使用date类选择器")
            time_element = await main_page.query_selector('span.date')
            if time_element:
                time_text = await time_element.text_content()
                post_content["发布时间"] = time_text.strip() if time_text else "未知"
                print(f"方法1获取到发布时间: {post_content['发布时间']}")
            else:
                print("方法1未找到发布时间元素")
                post_content["发布时间"] = "未知"
        except Exception as e:
            print(f"方法1获取发布时间出错: {str(e)}")
            post_content["发布时间"] = "未知"
        
        # 获取发布时间 - 方法2：使用正则表达式匹配
        if post_content["发布时间"] == "未知":
            try:
                print("尝试获取发布时间 - 方法2：使用正则表达式匹配")
                time_selectors = [
                    'text=/编辑于/',
                    r'text=/\d{2}-\d{2}/',
                    r'text=/\d{4}-\d{2}-\d{2}/',
                    r'text=/\d+月\d+日/',
                    r'text=/\d+天前/',
                    r'text=/\d+小时前/',
                    'text=/今天/',
                    'text=/昨天/'
                ]
                
                for selector in time_selectors:
                    time_element = await main_page.query_selector(selector)
                    if time_element:
                        time_text = await time_element.text_content()
                        post_content["发布时间"] = time_text.strip() if time_text else "未知"
                        print(f"方法2获取到发布时间: {post_content['发布时间']}")
                        break
                    else:
                        print(f"方法2未找到发布时间元素: {selector}")
            except Exception as e:
                print(f"方法2获取发布时间出错: {str(e)}")
        
        # 获取发布时间 - 方法3：使用JavaScript
        if post_content["发布时间"] == "未知":
            try:
                print("尝试获取发布时间 - 方法3：使用JavaScript")
                time_text = await main_page.evaluate('''
                    () => {
                        // 尝试多种可能的时间选择器
                        const selectors = [
                            'span.date',
                            '.bottom-container .date',
                            '.date'
                        ];
                        
                        for (const selector of selectors) {
                            const el = document.querySelector(selector);
                            if (el && el.textContent.trim()) {
                                return el.textContent.trim();
                            }
                        }
                        
                        // 尝试查找包含日期格式的文本
                        const dateRegexes = [
                            /编辑于\\s*([\\d-]+)/,
                            /(\\d{2}-\\d{2})/,
                            /(\\d{4}-\\d{2}-\\d{2})/,
                            /(\\d+月\\d+日)/,
                            /(\\d+天前)/,
                            /(\\d+小时前)/,
                            /(今天)/,
                            /(昨天)/
                        ];
                        
                        const allText = document.body.textContent;
                        for (const regex of dateRegexes) {
                            const match = allText.match(regex);
                            if (match) {
                                return match[0];
                            }
                        }
                        
                        return null;
                    }
                ''')
                if time_text:
                    post_content["发布时间"] = time_text
                    print(f"方法3获取到发布时间: {post_content['发布时间']}")
                else:
                    print("方法3未找到发布时间元素")
            except Exception as e:
                print(f"方法3获取发布时间出错: {str(e)}")
        
        # 获取帖子正文内容 - 方法1：使用精确的ID和class选择器
        try:
            print("尝试获取正文内容 - 方法1：使用精确的ID和class选择器")
            
            # 先明确标记评论区域
            await main_page.evaluate('''
                () => {
                    const commentSelectors = [
                        '.comments-container', 
                        '.comment-list',
                        '.feed-comment',
                        'div[data-v-aed4aacc]',  // 根据您提供的评论HTML结构
                        '.content span.note-text'  // 评论中的note-text结构
                    ];
                    
                    for (const selector of commentSelectors) {
                        const elements = document.querySelectorAll(selector);
                        elements.forEach(el => {
                            if (el) {
                                el.setAttribute('data-is-comment', 'true');
                                console.log('标记评论区域:', el.tagName, el.className);
                            }
                        });
                    }
                }
            ''')
            
            # 先尝试获取detail-desc和note-text组合
            content_element = await main_page.query_selector('#detail-desc .note-text')
            if content_element:
                # 检查是否在评论区域内
                is_in_comment = await content_element.evaluate('(el) => !!el.closest("[data-is-comment=\'true\']") || false')
                if not is_in_comment:
                    content_text = await content_element.text_content()
                    if content_text and len(content_text.strip()) > 50:  # 增加长度阈值
                        post_content["内容"] = content_text.strip()
                        print(f"方法1获取到正文内容，长度: {len(post_content['内容'])}")
                    else:
                        print(f"方法1获取到的内容太短: {len(content_text.strip()) if content_text else 0}")
                        post_content["内容"] = "未能获取内容"
                else:
                    print("方法1找到的元素在评论区域内，跳过")
                    post_content["内容"] = "未能获取内容"
            else:
                print("方法1未找到正文内容元素")
                post_content["内容"] = "未能获取内容"
        except Exception as e:
            print(f"方法1获取正文内容出错: {str(e)}")
            post_content["内容"] = "未能获取内容"
        
        # 获取帖子正文内容 - 方法2：使用XPath选择器
        if post_content["内容"] == "未能获取内容":
            try:
                print("尝试获取正文内容 - 方法2：使用XPath选择器")
                # 使用XPath获取笔记内容区域
                content_text = await main_page.evaluate('''
                    () => {
                        const xpath = '//div[@id="detail-desc"]/span[@class="note-text"]';
                        const result = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null);
                        const element = result.singleNodeValue;
                        return element ? element.textContent.trim() : null;
                    }
                ''')
                
                if content_text and len(content_text) > 20:
                    post_content["内容"] = content_text
                    print(f"方法2获取到正文内容，长度: {len(post_content['内容'])}")
                else:
                    print(f"方法2获取到的内容太短或为空: {len(content_text) if content_text else 0}")
            except Exception as e:
                print(f"方法2获取正文内容出错: {str(e)}")
        
        # 获取帖子正文内容 - 方法3：使用JavaScript获取最长文本
        if post_content["内容"] == "未能获取内容":
            try:
                print("尝试获取正文内容 - 方法3：使用JavaScript获取最长文本")
                content_text = await main_page.evaluate('''
                    () => {
                        // 定义评论区域选择器
                        const commentSelectors = [
                            '.comments-container', 
                            '.comment-list',
                            '.feed-comment',
                            'div[data-v-aed4aacc]',
                            '.comment-item',
                            '[data-is-comment="true"]'
                        ];
                        
                        // 找到所有评论区域
                        let commentAreas = [];
                        for (const selector of commentSelectors) {
                            const elements = document.querySelectorAll(selector);
                            elements.forEach(el => commentAreas.push(el));
                        }
                        
                        // 查找可能的内容元素，排除评论区
                        const contentElements = Array.from(document.querySelectorAll('div#detail-desc, div.note-content, div.desc, span.note-text'))
                            .filter(el => {
                                // 检查是否在评论区域内
                                const isInComment = commentAreas.some(commentArea => 
                                    commentArea && commentArea.contains(el));
                                
                                if (isInComment) {
                                    console.log('排除评论区域内容:', el.tagName, el.className);
                                    return false;
                                }
                                
                                const text = el.textContent.trim();
                                return text.length > 100 && text.length < 10000;
                            })
                            .sort((a, b) => b.textContent.length - a.textContent.length);
                        
                        if (contentElements.length > 0) {
                            console.log('找到内容元素:', contentElements[0].tagName, contentElements[0].className);
                            return contentElements[0].textContent.trim();
                        }
                        
                        return null;
                    }
                ''')
                
                if content_text and len(content_text) > 100:  # 增加长度阈值
                    post_content["内容"] = content_text
                    print(f"方法3获取到正文内容，长度: {len(post_content['内容'])}")
                else:
                    print(f"方法3获取到的内容太短或为空: {len(content_text) if content_text else 0}")
            except Exception as e:
                print(f"方法3获取正文内容出错: {str(e)}")
        
        # 获取帖子正文内容 - 方法4：区分正文和评论内容
        if post_content["内容"] == "未能获取内容":
            try:
                print("尝试获取正文内容 - 方法4：区分正文和评论内容")
                content_text = await main_page.evaluate('''
                    () => {
                        // 首先尝试获取note-content区域
                        const noteContent = document.querySelector('.note-content');
                        if (noteContent) {
                            // 查找note-text，这通常包含主要内容
                            const noteText = noteContent.querySelector('.note-text');
                            if (noteText && noteText.textContent.trim().length > 50) {
                                return noteText.textContent.trim();
                            }
                            
                            // 如果没有找到note-text或内容太短，返回整个note-content
                            if (noteContent.textContent.trim().length > 50) {
                                return noteContent.textContent.trim();
                            }
                        }
                        
                        // 如果上面的方法都失败了，尝试获取所有段落并拼接
                        const paragraphs = Array.from(document.querySelectorAll('p'))
                            .filter(p => {
                                // 排除评论区段落
                                const isInComments = p.closest('.comments-container, .comment-list');
                                return !isInComments && p.textContent.trim().length > 10;
                            });
                            
                        if (paragraphs.length > 0) {
                            return paragraphs.map(p => p.textContent.trim()).join('\n\n');
                        }
                        
                        return null;
                    }
                ''')
                
                if content_text and len(content_text) > 50:
                    post_content["内容"] = content_text
                    print(f"方法4获取到正文内容，长度: {len(post_content['内容'])}")
                else:
                    print(f"方法4获取到的内容太短或为空: {len(content_text) if content_text else 0}")
            except Exception as e:
                print(f"方法4获取正文内容出错: {str(e)}")
        
        # 获取帖子正文内容 - 方法5：直接通过DOM结构定位
        if post_content["内容"] == "未能获取内容":
            try:
                print("尝试获取正文内容 - 方法5：直接通过DOM结构定位")
                content_text = await main_page.evaluate('''
                    () => {
                        // 根据您提供的HTML结构直接定位
                        const noteContent = document.querySelector('div.note-content');
                        if (noteContent) {
                            const detailTitle = noteContent.querySelector('#detail-title');
                            const detailDesc = noteContent.querySelector('#detail-desc');
                            
                            if (detailDesc) {
                                const noteText = detailDesc.querySelector('span.note-text');
                                if (noteText) {
                                    return noteText.textContent.trim();
                                }
                                return detailDesc.textContent.trim();
                            }
                        }
                        
                        // 尝试其他可能的结构
                        const descElements = document.querySelectorAll('div.desc');
                        for (const desc of descElements) {
                            // 检查是否在评论区
                            const isInComment = desc.closest('.comments-container, .comment-list, .feed-comment');
                            if (!isInComment && desc.textContent.trim().length > 100) {
                                return desc.textContent.trim();
                            }
                        }
                        
                        return null;
                    }
                ''')
                
                if content_text and len(content_text) > 100:
                    post_content["内容"] = content_text
                    print(f"方法5获取到正文内容，长度: {len(post_content['内容'])}")
                else:
                    print(f"方法5获取到的内容太短或为空: {len(content_text) if content_text else 0}")
            except Exception as e:
                print(f"方法5获取正文内容出错: {str(e)}")
        
        # 格式化返回结果
        result = f"标题: {post_content['标题']}\n"
        result += f"作者: {post_content['作者']}\n"
        result += f"发布时间: {post_content['发布时间']}\n"
        result += f"链接: {url}\n\n"
        result += f"内容:\n{post_content['内容']}"

        # ── 视频分流：note.type == "video" 走视频分支，图文走原流程 ──────
        _is_video = False
        try:
            _vinfo = await _get_video_info(main_page)
            _is_video = (_vinfo.get("type") == "video")
        except Exception as e:
            print(f"读取笔记类型出错: {e}")
        if _is_video:
            _kick_tail()   # 视频：一边在后台"看"，一边做视频分析；分析完就返回
        if _is_video and include_images:
            try:
                _vtext, _vframes = await _process_video_note(main_page, _vinfo, post_content.get('标题', ''), include_frames=include_video_frames)
                result += _vtext
                _attach_paths = list(_vframes)
            except Exception as e:
                result += f"\n\n（视频处理出错：{e}）"
            include_images_effective = False
        else:
            include_images_effective = include_images
        # ── 配图处理 ──────────────────────────────────────────────
        if include_images_effective:
            try:
                await _flip_carousel(main_page)   # 先翻一遍图，页面会自己把后面的图加载出来
                # 从页面抓图片 URL
                img_urls = await main_page.evaluate("""() => {
                    const imgs = [];
                    // 笔记详情页的图片通常在 swiper 或 .note-slider 里
                    // 只取轮播里的笔记图；不要 #detail-content / .note-content 下的 img（会混进"猜你想搜"的搜索图标、AI 角标等界面小图）
                    const selectors = [
                        '.swiper-slide img', '.note-slider img',
                        '.media-container img'
                    ];
                    for (const sel of selectors) {
                        for (const img of document.querySelectorAll(sel)) {
                            const src = img.src || img.dataset.src || '';
                            if (src && src.startsWith('http') && /\/\/sns-(webpic|img)[^/]*\.xhscdn\.com\//.test(src) && !imgs.includes(src))
                                imgs.push(src);
                        }
                    }
                    return imgs;
                }""")

                if img_urls:
                    img_dir = tempfile.mkdtemp(prefix="xhs_imgs_")
                    _cap_stop()
                    saved = [x for x in await _browser_download_images(img_urls, img_dir, "img", _cap) if os.path.exists(x)]
                    if not _is_video:
                        _kick_tail()   # 图已经拿到，后台开始接着读；图片分析在线程里同时进行

                    if saved:
                        if len(saved) <= 4:
                            _attach_paths = list(saved)
                            result += f"\n\n📷 配图（{len(saved)} 张，已随结果以图片形式附上；本机路径如下，仅本地 CLI 可直接读取）：\n"
                            for p in saved:
                                result += f"  {p}\n"
                        else:
                            result += f"\n\n📷 配图共 {len(saved)} 张（超过4张，已用 Gemini 分析）：\n"
                            # 12-13：同步调用会卡住整个事件循环（后台阅读、其他任务都停），放到线程里
                            analysis = await asyncio.get_running_loop().run_in_executor(None, _analyze_images_with_gemini, saved, post_content['标题'])
                            result += analysis
            except Exception as e:
                result += f"\n\n（图片处理出错：{e}）"

        # ── 前15条评论（页面已加载，顺带抓，省一次调用）────────────
        try:
            comments_text = await _quick_comments(main_page, limit=15) if include_comments else ''
            if comments_text:
                result += f"\n\n💬 前15条评论：\n{comments_text}"
        except Exception:
            pass

        if not _is_video:
            _kick_tail()   # 图文：内容拿到了，剩下的阅读在后台做
        if _attach_paths:
            _imgs = _image_blocks(_attach_paths)
            if _imgs:
                return [result, *_imgs]
        return result

    except Exception as e:
        return f"获取笔记内容时出错: {str(e)}"

@mcp.tool()
async def get_note_comments(note: str, limit: int = 0) -> str:
    """获取笔记评论列表。返回的 comment_id 可用于 reply_comment 和 like_comment。

    示例: get_note_comments(note="笔记链接或 id", limit=20)  # 头部会写"页面共 N 条，读到 M 条"

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        limit: 最多显示多少条一级评论（0=全部，默认）。只截断输出，页面浏览行为不变
    """
    url = _note_url(note)
    _rg = _read_gate()
    if _rg:
        return _rg
    login_status = await ensure_browser(require_login=False)
    if not login_status:
        return "请先登录小红书账号"
    
    if not main_page:  # 添加空检查
        return "浏览器初始化失败，请重试"
        
    try:
        # 处理URL
        processed_url = _add_cached_token(process_url(url))
        print(f"处理后的评论URL: {processed_url}")
        
        # 访问帖子链接（列表里有就点卡片；刚读过就复用）
        if await _open_note(main_page, processed_url) != 'reuse':
            await _dwell(main_page, _random.uniform(3, 7))  # 打开后先看一眼（12-13：原来固定 sleep 5 秒、鼠标不动）
        _remember_token_from_url(main_page.url)
        
        # 检查是否加载了错误页面
        if not main_page:  # 添加空检查
            return "浏览器初始化失败，请重试"
            
        error_page = await main_page.evaluate('''
            () => {
                // 检查常见的错误信息
                const errorTexts = [
                    "当前笔记暂时无法浏览",
                    "内容不存在",
                    "页面不存在",
                    "内容已被删除"
                ];
                
                for (const text of errorTexts) {
                    if (document.body.innerText.includes(text)) {
                        return {
                            isError: true,
                            errorText: text
                        };
                    }
                }
                
                return { isError: false };
            }
        ''')
        
        if error_page.get("isError", False):
            return f"无法获取笔记评论: {error_page.get('errorText', '未知错误')}\n请检查链接是否有效或尝试使用带有有效token的完整URL。"
        
        # 先滚动到评论区
        if not main_page:  # 添加空检查
            return "浏览器初始化失败，请重试"
            
        comment_section_locators = []
        try:
            comment_section_locators = [
                main_page.get_by_text("条评论", exact=False),
                main_page.get_by_text("评论", exact=False),
                main_page.locator("text=评论").first
            ]
        except Exception as e:
            print(f"创建评论区定位器时出错: {str(e)}")
            # 继续执行，不阻断程序
        
        for locator in comment_section_locators:
            try:
                if locator and await locator.count() > 0:  # 添加空检查
                    await _wheel_into_view(locator)
                    await _rand_sleep(2)
                    break
            except Exception as e:
                print(f"滚动到评论区时出错: {str(e)}")
                continue
        
        # 滚动页面以加载更多评论
        for i in range(_random.randint(5, 9)):   # 12-13：轮数、每次滚的格数、停顿都随机（原来固定 8 轮×500px×约1秒）
            try:
                if not main_page:  # 添加空检查
                    break
                    
                await _wheel_by(main_page, _random.randint(240, 720))
                await _dwell(main_page, _random.lognormvariate(0.3, 0.5))   # 中位约 1.3s，有长尾：边滚边看评论
                
                # 尝试点击"查看更多评论"按钮
                more_comment_selectors = [
                    "text=查看更多评论",
                    "text=展开更多评论",
                    "text=加载更多",
                    "text=查看全部"
                ]
                
                for selector in more_comment_selectors:
                    try:
                        if not main_page:  # 添加空检查
                            break
                            
                        more_btn = main_page.locator(selector).first
                        if more_btn and await more_btn.count() > 0 and await more_btn.is_visible():  # 添加空检查
                            await _human_click(main_page, element=await more_btn.element_handle())  # 拟人轨迹点击（原来是 Playwright 瞬移）
                            await _rand_sleep(2)
                    except Exception as e:
                        print(f"点击查看更多按钮时出错: {str(e)}")
                        continue
            except Exception as e:
                print(f"滚动页面加载更多评论时出错: {str(e)}")
                pass
        
        # 获取评论
        comments = []

        if not main_page:
            return "浏览器初始化失败，请重试"

        # ── 展开所有楼中楼，按层级提取（一级评论 + 其下回复）─────────────
        try:
            await _expand_replies(main_page)
            await _rand_sleep(1)
            threads = await main_page.evaluate(_EXTRACT_COMMENTS_JS)
        except Exception as e:
            print(f"层级提取评论出错: {e}")
            threads = []
        if threads:
            import re as _re
            _m = _re.search(r'/explore/([0-9a-f]{24})', main_page.url)
            _nid = _m.group(1) if _m else ''
            _tk = _note_token_cache.get(_nid, '')
            _total = sum(1 + len(t['replies']) for t in threads)
            # 页面评论区标题里有总数（"共 72 条评论"），读出来对照，免得漏读还不知道
            _page_total = None
            try:
                _txt = await main_page.evaluate("() => (document.querySelector('.comments-container .total, .comment-container .total, div.total') || {}).textContent || ''")
                _mt = _re.search(r'共\s*(\d+)\s*条', _txt or '')
                _page_total = int(_mt.group(1)) if _mt else None
            except Exception:
                pass
            result = f"笔记 note_id: {_nid}"
            if _tk:
                result += f"  xsec_token: {_tk}"
            result += f"\n共 {len(threads)} 条一级评论、{_total - len(threads)} 条楼中楼：\n"
            if _page_total:
                _gap = _page_total - _total
                result += (f"（页面显示共 {_page_total} 条评论，本次读到 {_total} 条" +
                           (f"，还有约 {_gap} 条没读到——评论区只滚动 8 次、楼中楼最多展开 8 处）\n" if _gap > 0 else "，已读全）\n"))
            result += "\n"
            if limit and limit > 0 and limit < len(threads):
                result += f"（按 limit={limit} 只显示前 {limit} 条一级评论）\n\n"
                threads = threads[:limit]
            for i, t in enumerate(threads, 1):
                au = "[作者]" if t['is_author'] else ""
                result += f"{i}. {t['user']}{au}（{t['time']}）: {t['content']}  [comment_id: {t['id']}]\n"
                for r in t['replies']:
                    au = "[作者]" if r['is_author'] else ""
                    result += f"    ↳ {r['user']}{au}（{r['time']}）: {r['content']}  [comment_id: {r['id']}]\n"
                result += "\n"
            return result

        # ── 降级：从 __INITIAL_STATE__ 提取（速度快且有完整 comment_id）────
        try:
            state_comments = await main_page.evaluate("""() => {
                const state = window.__INITIAL_STATE__;
                const list = state?.comment?.comments
                          || state?.commentModule?.commentList
                          || [];
                return list.map(c => ({
                    id:      c.id || c.commentId || '',
                    user:    c.userInfo?.nickname || c.user?.nickname || '?',
                    content: c.content || '',
                    time:    c.createTime || c.time || ''
                }));
            }""")
            if state_comments:
                for c in state_comments:
                    if c['content']:
                        comments.append({
                            "comment_id": c['id'],
                            "用户名": c['user'],
                            "内容": c['content'],
                            "时间": c['time'],
                        })
        except Exception as e:
            print(f"从 __INITIAL_STATE__ 提取评论出错: {e}")

        # ── 降级：DOM 抓取，从元素 id 属性拿 comment_id ──────────────────
        if not comments:
            comment_selectors = [
                "div.comment-item",
                "div.commentItem",
                "div.comment-content",
                "div.comment-wrapper",
                "section.comment",
                "div.feed-comment"
            ]
            for selector in comment_selectors:
                try:
                    comment_elements = main_page.locator(selector)
                    count = await comment_elements.count()
                    if count == 0:
                        continue
                    for i in range(count):
                        try:
                            el = comment_elements.nth(i)

                            # comment_id：从元素 id="comment-{id}" 提取
                            comment_id = ""
                            try:
                                el_id = await el.get_attribute('id') or ""
                                if el_id.startswith('comment-'):
                                    comment_id = el_id[len('comment-'):]
                                if not comment_id:
                                    comment_id = await el.get_attribute('data-id') or ""
                            except Exception:
                                pass

                            # 用户名
                            username = "未知用户"
                            for usel in ["span.user-name", "a.name", "div.username", "span.nickname", "a.user-nickname", 'a[href*="/user/profile/"]']:
                                try:
                                    uel = el.locator(usel).first
                                    if await uel.count() > 0:
                                        t = await uel.text_content()
                                        if t and t.strip():
                                            username = t.strip()
                                            break
                                except Exception:
                                    continue

                            # 内容
                            content = ""
                            for csel in ["div.content", "p.content", "div.text", "span.content", "div.comment-text"]:
                                try:
                                    cel = el.locator(csel).first
                                    if await cel.count() > 0:
                                        t = await cel.text_content()
                                        if t and t.strip():
                                            content = t.strip()
                                            break
                                except Exception:
                                    continue
                            if not content:
                                try:
                                    full = await el.text_content() or ""
                                    content = full.replace(username, "").strip() if username != "未知用户" else full.strip()
                                except Exception:
                                    pass

                            # 时间
                            time_val = "未知时间"
                            for tsel in ["span.time", "div.time", "span.date", "div.date", "time"]:
                                try:
                                    tel = el.locator(tsel).first
                                    if await tel.count() > 0:
                                        t = await tel.text_content()
                                        if t and t.strip():
                                            time_val = t.strip()
                                            break
                                except Exception:
                                    continue

                            if username != "未知用户" and content and len(content) > 2:
                                comments.append({
                                    "comment_id": comment_id,
                                    "用户名": username,
                                    "内容": content,
                                    "时间": time_val,
                                })
                        except Exception as e:
                            print(f"处理单个评论出错: {e}")
                            continue
                    if comments:
                        break
                except Exception as e:
                    print(f"处理评论选择器出错: {e}")
                    continue

        # 格式化返回结果（包含 comment_id，供 reply_comment/like_comment 使用）
        if comments:
            result = f"共获取到 {len(comments)} 条评论：\n\n"
            for i, comment in enumerate(comments, 1):
                cid = comment['comment_id']
                cid_hint = f"  [comment_id: {cid}]" if cid else ""
                result += f"{i}. {comment['用户名']}（{comment['时间']}）: {comment['内容']}{cid_hint}\n\n"
            return result
        else:
            return "未找到任何评论，可能是帖子没有评论或评论区无法访问。"
    
    except Exception as e:
        return f"获取评论时出错: {str(e)}"

@mcp.tool()
async def post_comment(note: str, content: str, force: bool = False) -> str:
    """发布评论到指定笔记。
    支持 @mention：
    - @昵称          → picker 昵称匹配（适合唯一昵称）
    - @昵称:hexid    → 先访问用户主页取头像，picker 头像精确匹配（适合同名场景）
      hexid 从 get_user_notes/search_notes 等工具的 URL 末段获取

    示例: post_comment(note="笔记链接或 id", content="评论内容")

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        content: 评论内容，支持 @昵称 或 @昵称:hexid 格式
        force: 该笔记已评论过时默认拦截并提醒；确实要再评论一次时传 true
    """
    url = _note_url(note)
    _t0 = _time.time()
    comment = content  # 函数体内沿用 comment 变量名
    _rl = _RateLimit.check('comment')
    if _rl:
        return _rl

    login_status = await ensure_browser()
    if not login_status:
        return "请先登录小红书账号，才能发布评论"

    if not main_page:
        return "浏览器初始化失败，请重试"

    try:
        import re as _re
        # 解析 @昵称:hexid 格式，预加载头像 CDN key
        avatar_map: dict[str, str] = {}
        at_with_id = _re.findall(r'@([^:\s]+):([0-9a-f]{16,32})', comment)
        for nickname, hexid in at_with_id:
            # 12-13：不再先跳到对方主页取头像（真人不会为了 @ 一个人专门去他主页）。
            # 先记下 hexid，等笔记打开、真正弹出 @ 列表时，再在当前页面（评论区）里按 hexid 找他的头像
            avatar_map[nickname] = 'hex:' + hexid
            # 将评论里的 @昵称:hexid 替换成 @昵称（picker 搜索只用昵称）
            comment = comment.replace(f'@{nickname}:{hexid}', f'@{nickname}')
    except Exception:
        avatar_map = {}

    try:
        # 处理URL
        processed_url = process_url(url)
        print(f"处理后的评论URL: {processed_url}")

        # 访问帖子链接（短链会跳转，所以 note_id 必须在跳转后从最终 URL 取）
        # 刚用 get_note_content 读完这条、页面还停在上面：不重新加载、不重复"看帖"（真人是在同一个页面里读完直接评论）
        _reuse = False
        try:
            _mc = re.search(r'/explore/([0-9a-f]{24})', main_page.url or '')
            _mt = re.search(r'/explore/([0-9a-f]{24})', processed_url)
            _reuse = bool(_mc and _mt and _mc.group(1) == _mt.group(1) and (_time.time() - _LAST_READ.get(_mc.group(1), 0)) < 900)
        except Exception:
            _reuse = False
        if _reuse:
            print("[comment] 刚读过这条笔记且页面还停在上面：不重新加载、不重复看帖", file=sys.stderr, flush=True)
            _remember_token_from_url(main_page.url)
            await _dwell(main_page, _random.uniform(1.5, 3.5))
            _tmark("post_comment: 复用已打开的页面(跳过重新加载和看帖)", _t0)
        else:
            await _open_note(main_page, processed_url)
            await asyncio.sleep(5)  # 等待页面加载
            _remember_token_from_url(main_page.url)
            _tmark("post_comment: goto+等待5s完成", _t0)
            await _skim(main_page)  # 先看一会儿再评论
            _tmark("post_comment: 看帖(_skim)完成", _t0)

        _note_id_match = re.search(r'/(?:explore|discovery/item)/([0-9a-f]{24})', main_page.url) \
            or re.search(r'/explore/([^/?#]+)', processed_url)
        _note_id = _note_id_match.group(1) if _note_id_match else ''
        if not _note_id:
            print(f"[comment_history] 无法解析 note_id: {processed_url} -> {main_page.url}", file=sys.stderr, flush=True)

        # 查历史：已评论过则拦截，除非 force=True
        _history_prefix = ''
        if _note_id:
            _prev = _get_comment_history(_note_id, action_type='commented')
            if _prev:
                _lines = [f"  · {_h['created_at']}  「{_h['content'][:60]}{'…' if len(_h['content']) > 60 else ''}」" for _h in _prev]
                _msg = "你已在该笔记下评论过：\n" + "\n".join(_lines)
                if not force:
                    return f"⚠️ {_msg}\n未发送。确实要再评论一次，请传 force=true。"
                _history_prefix = f"⚠️ {_msg}\n（force=true，本次仍已发送）\n\n"

        # 检查是否加载了错误页面
        if not main_page:  # 添加空检查
            return "浏览器初始化失败，请重试"
            
        error_page = await main_page.evaluate('''
            () => {
                // 检查常见的错误信息
                const errorTexts = [
                    "当前笔记暂时无法浏览",
                    "内容不存在",
                    "页面不存在",
                    "内容已被删除"
                ];
                
                for (const text of errorTexts) {
                    if (document.body.innerText.includes(text)) {
                        return {
                            isError: true,
                            errorText: text
                        };
                    }
                }
                
                return { isError: false };
            }
        ''')
        
        if error_page.get("isError", False):
            return f"无法发布评论: {error_page.get('errorText', '未知错误')}\n请检查链接是否有效或尝试使用带有有效token的完整URL。"
        
        # 定位评论区域并滚动到该区域
        comment_area_found = False
        comment_area_selectors = [
            'text="条评论"',
            'text="共 " >> xpath=..',
            'text=/\\d+ 条评论/',
            'text="评论"',
            'div.comment-container'
        ]
        
        for selector in comment_area_selectors:
            try:
                if not main_page:  # 添加空检查
                    return "浏览器初始化失败，请重试"
                    
                element = await main_page.query_selector(selector)
                if element:
                    await _wheel_into_view(element)
                    await _rand_sleep(2)
                    comment_area_found = True
                    break
            except Exception as e:
                print(f"定位评论区域时出错: {str(e)}")
                continue
        
        if not comment_area_found:
            # 如果没有找到评论区域，尝试滚动到页面底部
            if not main_page:  # 添加空检查
                return "浏览器初始化失败，请重试"
                
            await _wheel_to_bottom(main_page, 8)
            await _rand_sleep(2)
        
        # 定位评论输入框（简化选择器列表）
        comment_input = None
        input_selectors = [
            'div[contenteditable="true"]',
            'p:has-text("说点什么...")',
            'text="说点什么..."',
            'text="评论发布后所有人都能看到"',
            '#content-textarea',          # 输入框已展开（激活）状态下没有占位文字
            '[contenteditable="true"]'
        ]
        
        # 尝试常规选择器
        for selector in input_selectors:
            try:
                if not main_page:  # 添加空检查
                    return "浏览器初始化失败，请重试"
                    
                element = await main_page.query_selector(selector)
                if element and await element.is_visible():
                    await _wheel_into_view(element)
                    await _rand_sleep(1)
                    comment_input = element
                    break
            except Exception as e:
                print(f"定位评论输入框时出错: {str(e)}")
                continue
        
        # 如果常规选择器失败，使用JavaScript查找
        if not comment_input:
            # 使用更精简的JavaScript查找输入框
            if not main_page:  # 添加空检查
                return "浏览器初始化失败，请重试"
                
            js_result = await main_page.evaluate('''
                () => {
                    // 查找可编辑元素
                    const editableElements = Array.from(document.querySelectorAll('[contenteditable="true"]'));
                    if (editableElements.length > 0) return true;
                    
                    // 查找包含"说点什么"的元素
                    const placeholderElements = Array.from(document.querySelectorAll('*'))
                        .filter(el => el.textContent && el.textContent.includes('说点什么'));
                    return placeholderElements.length > 0;
                }
            ''')
            
            if js_result:
                # 如果JS检测到输入框，尝试点击页面底部
                if not main_page:  # 添加空检查
                    return "浏览器初始化失败，请重试"
                    
                await _wheel_to_bottom(main_page, 8)
                await _rand_sleep(1)
                
                # 尝试再次查找输入框
                for selector in input_selectors:
                    try:
                        if not main_page:  # 添加空检查
                            return "浏览器初始化失败，请重试"
                            
                        element = await main_page.query_selector(selector)
                        if element and await element.is_visible():
                            comment_input = element
                            break
                    except Exception as e:
                        print(f"尝试再次查找输入框时出错: {str(e)}")
                        continue
        
        if not comment_input:
            return "未能找到评论输入框，无法发布评论"
        
        # 输入评论内容
        _tmark("post_comment: 找到评论输入框", _t0)
        _bx = await _comment_box_state(main_page)
        _pk = _page_kind(main_page.url)
        print(f"[state] 评论前：页面={_pk[0]} 笔记={_pk[1][:8]} 评论框={_bx}", file=sys.stderr, flush=True)
        if _bx and _bx.get("text"):  # 上次失败留下的残留文字，直接打会接在后面一起发出去
            if not await _clear_comment_residue(main_page):
                return f"评论框里有残留内容（{_bx['text'][:30]}…），清不掉，为避免发出乱码未发送，请到页面里手动清空后再试"
            print("[comment] 已清掉评论框里的残留文字", file=sys.stderr, flush=True)
        await _human_click(main_page, comment_input)
        await _rand_sleep(1)
        
        if not main_page:  # 添加空检查
            return "浏览器初始化失败，请重试"
            
        await _ensure_nl_route(main_page)
        _tmark("post_comment: 开始打字", _t0)
        await _type_with_at_mention(main_page, comment, avatar_map=avatar_map)
        _tmark("post_comment: 打字完成", _t0)
        await _rand_sleep(1.5)  # 真人实录：打完到点发送 1.8–2.8s（可适当加快）

        # 发送评论（简化发送逻辑）
        send_success = False
        
        # 方法1: 尝试点击发送按钮
        try:
            if not main_page:  # 添加空检查
                return "浏览器初始化失败，请重试"
                
            send_button = await main_page.query_selector('button:has-text("发送")')
            if send_button and await send_button.is_visible():
                await _human_click(main_page, send_button)
                _tmark("post_comment: 点了发送", _t0)
                await _rand_sleep(2)
                send_success = True
        except Exception as e:
            print(f"点击发送按钮出错: {str(e)}")
        
        # 方法2: 如果方法1失败，尝试使用Enter键
        if not send_success:
            try:
                if not main_page:  # 添加空检查
                    return "浏览器初始化失败，请重试"
                    
                await main_page.keyboard.press("Enter")
                await _rand_sleep(2)
                send_success = True
            except Exception as e:
                print(f"使用Enter键发送出错: {str(e)}")
        
        # 方法3（JS 直接点发送）已移除：JS 点击是 isTrusted=false，主路径失败时宁可明确报失败，也不静默降级成脚本行为
        if not send_success:
            print("[comment] 发送按钮没点到、回车也没发出去：评论没有发送（不再用 JS 点击兜底）", file=sys.stderr, flush=True)

        if send_success:
            _warn = ''
            _risk = await _detect_risk(main_page)
            if _risk:
                _RateLimit.trip(_risk)
                return f"🛑 发送后检测到风控（{_risk}），已熔断。评论可能没发出去，请到浏览器里确认。"
            if _note_id:
                _record_comment('commented', _note_id, content=comment)
            else:
                _warn = "\n⚠️ 未能解析笔记 ID，这条评论没有写入历史，请用 add_comment_history 手动补录。"
            _RateLimit.record('comment')
            try:  # 发送后输入框应已清空，还有残留说明只发出去了一部分或没发出去
                _left = await main_page.evaluate(
                    "() => { const e=document.querySelector('[contenteditable=\"true\"]#content-textarea')||document.querySelector('#content-textarea')||document.querySelector('div[contenteditable=\"true\"]'); return e? (e.innerText||e.value||'').trim():''; }")
                if _left:
                    _warn += f"\n⚠️ 发送后输入框里还剩内容（{_left[:30]}…），可能只发出去一部分，请到浏览器确认。"
            except Exception:
                pass
            _tmark("post_comment: 结束(已发布)", _t0)
            try:
                if _note_id:
                    _mark_read(_note_id)
            except Exception:
                pass
            return f"{_history_prefix}已成功发布评论：{comment}{_warn}"
        else:
            return f"发布评论失败，请检查评论内容或网络连接"

    except Exception as e:
        return f"发布评论时出错: {str(e)}"

@mcp.tool()
async def get_note_images(note: str) -> Any:
    """仅获取笔记图片（不含正文、评论）。通常不需要单独调用——get_note_content 已内置图片处理。
    适用场景：只需要图片、不需要正文和评论时。走已登录的浏览器打开笔记页，
    链接没带 xsec_token 时会自动用缓存补上（search_notes/list_feeds/通知看过的笔记都有缓存）。

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补

    Returns:
        dict: 包含笔记基本信息和本地图片路径列表
    """
    url = _note_url(note)
    _rl = _RateLimit.check('image_fetch')
    if _rl:
        return {"error": _rl}
    _RateLimit.record('image_fetch')

    login_status = await ensure_browser(require_login=False)
    if not login_status:
        return {"error": "请先登录小红书账号"}
    if not main_page:
        return {"error": "浏览器初始化失败，请重试"}

    try:
        processed_url = process_url(url)
        _cap, _cap_stop = _start_img_capture(main_page)
        await _open_note(main_page, processed_url)
        await asyncio.sleep(_random.uniform(4, 7))

        # 被安全拦截 / 笔记不可见
        cur = main_page.url
        if '/404' in cur:
            return {"error": "被小红书安全拦截（跳到了 404 页）。链接缺少有效的 xsec_token 且缓存里也没有；"
                             "请先用 search_notes/list_feeds 看到这篇笔记，或传带 xsec_token 的完整链接。"}
        _err = await main_page.evaluate('''() => {
            for (const t of ["当前笔记暂时无法浏览", "内容不存在", "页面不存在", "内容已被删除"])
                if (document.body.innerText.includes(t)) return t;
            return "";
        }''')
        if _err:
            return {"error": f"无法获取笔记: {_err}"}

        # 优先从页面状态里取（顺序准确、不会混进头像/推荐图）；取不到再退回 DOM
        info = await main_page.evaluate('''() => {
            const out = {title: "", author: "", desc: "", urls: []};
            try {
                const st = window.__INITIAL_STATE__;
                const map = (st && st.note && st.note.noteDetailMap) || {};
                const cur = st && st.note && st.note.currentNoteId;
                const cur_id = (cur && (cur.value !== undefined ? cur.value : cur)) || "";
                let item = map[cur_id] || Object.values(map)[0];
                let note = item && (item.note || item);
                if (note && note.imageList) {
                    out.title = note.title || "";
                    out.desc = note.desc || "";
                    out.author = (note.user && note.user.nickname) || "";
                    for (const im of note.imageList) {
                        let u = im.urlDefault || im.url || ((im.infoList || [])[0] || {}).url || "";
                        if (u.startsWith("//")) u = "https:" + u;
                        if (u && !out.urls.includes(u)) out.urls.push(u);
                    }
                }
            } catch (e) {}
            if (!out.urls.length) {
                const sels = ['.swiper-slide img', '.note-slider img', '.media-container img'];
                for (const sel of sels)
                    for (const img of document.querySelectorAll(sel)) {
                        const src = img.src || img.dataset.src || '';
                        if (src.startsWith('http') && !out.urls.includes(src)) out.urls.push(src);
                    }
                const t = document.querySelector('#detail-title'); if (t) out.title = t.innerText.trim();
                const d = document.querySelector('#detail-desc'); if (d) out.desc = d.innerText.trim();
                const a = document.querySelector('.author-wrapper .username, .author .name');
                if (a) out.author = a.innerText.trim();
            }
            return out;
        }''')

        image_urls = info.get('urls') or []
        title, desc, author = info.get('title', ''), info.get('desc', ''), info.get('author', '') or '未知作者'

        if not image_urls:
            return {
                "title": title, "author": author, "desc": desc,
                "image_count": 0, "image_paths": [],
                "message": ("这是视频笔记，不是图文——请改用 get_note_content（会自动下载视频、抽帧并转写）"
                            if (await _get_video_info(main_page)).get("type") == "video"
                            else "该笔记没有图片（可能是纯文字笔记）")
            }

        # 用已登录的真 Chrome 下载（不再用 requests 单独拉 CDN）
        save_dir = tempfile.mkdtemp(prefix='xhs_images_')
        _cap_stop()
        saved_paths = await _browser_download_images(image_urls, save_dir, 'xhs', _cap)

        _info = {
            "title": title, "author": author, "desc": desc,
            "image_count": len(image_urls),
            "image_paths": saved_paths,
            "message": f"共 {len(saved_paths)} 张图片已保存到本地（路径仅本地可读），同时已以图片形式附在结果后面"
        }
        _imgs = _image_blocks([p for p in saved_paths if os.path.exists(p)])
        return [json.dumps(_info, ensure_ascii=False), *_imgs] if _imgs else _info

    except _RiskBlocked:
        raise
    except Exception as e:
        return {"error": f"获取笔记图片出错: {e}"}


@mcp.tool()
async def get_notifications(tab: str = "comments", limit: int = 20, only_unreplied: bool = False, verbose: bool = False) -> str:
    """获取小红书通知（评论@、赞和收藏、新增关注）
    评论通知会自动对照回复记录，回过的标"✅ 已回复"。想省 token 时用 only_unreplied=True 只看没回的。

    示例: get_notifications(tab="comments", limit=10, only_unreplied=True)  # tab: comments / likes / follows

    Args:
        tab: 通知类型，可选 "comments"（评论和@）、"likes"（赞和收藏）、"follows"（新增关注）。默认 "comments"。
        limit: 最多返回条数，默认 20。
        only_unreplied: 只返回还没回复过的评论通知（仅 comments 有效），默认 False。
        verbose: 评论通知默认用精简格式（按笔记分组、不带链接和 token，回复/点赞时 token 会自动补）；
            True 时输出带链接、token、被回复评论 ID 的完整格式。
    """
    _rg = _read_gate()
    if _rg:
        return _rg
    login_status = await ensure_browser()
    if not login_status:
        return "请先登录小红书账号"
    if not browser_context:
        return "浏览器上下文未初始化"

    tab_map = {
        "comments": ("评论和@",     "/you/mentions"),
        "likes":    ("赞和收藏",    "/you/likes"),
        "follows":  ("新增关注",    "/you/connections"),
    }
    if tab not in tab_map:
        return f"不支持的通知类型：{tab}，请使用 comments/likes/follows"

    tab_label, api_path = tab_map[tab]
    captured = {}

    try:
        # 像真人：就在当前这个标签页里点侧栏"通知"进去（不再另开一个常驻通知标签页、也不直接 goto 通知链接）
        page = main_page

        async def on_response(resp):
            if api_path in resp.url:
                try:
                    captured['data'] = await resp.json()
                except Exception:
                    pass

        page.on('response', on_response)

        try:
            async with _notif_page_lock:
                await _enter_notifications(page)   # 先停在站内普通页，再点侧栏通知入口（同一标签页）
                await _rand_sleep(2)

                # 点击对应 tab（如果不是默认的评论 tab）
                if tab != "comments":
                    try:
                        btn = page.locator(f'text="{tab_label}"').first
                        if await btn.count() and await btn.is_visible():
                            await _human_click(page, element=await btn.element_handle())
                            await _rand_sleep(2)
                    except Exception:
                        pass
                else:
                    await _rand_sleep(2)

                # 模拟人在看通知，停留一会儿再处理数据
                await _dwell(page, _random.uniform(2.5, 4.5))
        finally:
            # 无论成功失败都移除监听器，避免泄漏
            page.remove_listener('response', on_response)

        if not captured.get('data'):
            return f"暂无{tab_label}通知（或接口未响应）"

        msgs = captured['data'].get('data', {}).get('message_list', [])
        if tab == "comments":
            _note_mentions(msgs)
        has_more = captured['data'].get('data', {}).get('has_more', False)

        if not msgs:
            return f"暂无{tab_label}通知"

        msgs = msgs[:limit]

        # 自动对照回复记录：comment_id -> 回复时间
        _replied = {}
        try:
            _c = sqlite3.connect(ACTIONS_DB)
            for _cid, _at in _c.execute("SELECT comment_id, created_at FROM comment_history WHERE action_type='replied' AND comment_id IS NOT NULL AND comment_id != ''"):
                _replied[_cid] = str(_at)[:16].replace('T', ' ')
            _c.close()
        except Exception as e:
            print(f"[notifications] 读回复记录失败: {e}", file=sys.stderr, flush=True)
        _cid_of = lambda m: (m.get('comment_info') or {}).get('id', '')
        _n_replied = sum(1 for m in msgs if _cid_of(m) in _replied) if tab == "comments" else 0
        if tab == "comments" and only_unreplied:
            msgs = [m for m in msgs if _cid_of(m) not in _replied]
            if not msgs:
                return f"📬 {tab_label}通知：最近 {_n_replied} 条都已回复过，没有待回的。"

        result = f"📬 {tab_label}通知（{len(msgs)} 条{'，还有更多' if has_more else ''}"
        if tab == "comments":
            result += f"，已回复 {_n_replied} 条" if not only_unreplied else f"，只显示未回复的，另有 {_n_replied} 条已回复"
        result += "）：\n\n"

        if tab == "comments" and not verbose:
            groups = {}  # note_id -> {'title':..., 'items': [...]}
            for msg in msgs:
                note = msg.get('item_info') or {}
                nid = note.get('id', '')
                _remember_note_token(nid, note.get('xsec_token', ''), 'pc_notice')
                g = groups.setdefault(nid, {'title': (note.get('content') or note.get('display_title') or note.get('displayTitle') or '')[:20], 'items': []})
                g['items'].append(msg)
            out = [result.rstrip('\n').rstrip('：') + "（回复/点赞时 xsec_token 会自动补，不用传）"]
            _my_nick = os.environ.get('XHS_MY_NICK', '')  # 被回复的评论若是自己的，显示"我"
            for nid, g in groups.items():
                out.append(f"\n📝 {g['title'] or '（无标题）'}  note_id: {nid or '?'}")
                for msg in g['items']:
                    nick = (msg.get('user_info') or {}).get('nickname', '?')
                    ci = msg.get('comment_info') or {}
                    text = ci.get('content') or ci.get('note_text') or ci.get('text') or ''
                    cid = ci.get('id', '')
                    act = msg.get('title', '')
                    ts = msg.get('time', 0)
                    try:
                        t = datetime.fromtimestamp(int(ts)).strftime('%m-%d %H:%M') if ts else ''
                    except Exception:
                        t = ''
                    if cid in _replied:
                        short = text[:20] + ('…' if len(text) > 20 else '')
                        out.append(f"  ✅ {nick}：{short}")
                    else:
                        kind = '@' if '@' in act or '提到' in act else ''
                        line = f"  💬 {nick}{kind} {t}：{text}"
                        _tgt = (ci.get('target_comment') or {})
                        _tgt_text = (_tgt.get('content') or '').replace('\n', ' ')
                        if _tgt_text:
                            _who = (_tgt.get('user_info') or {}).get('nickname', '')
                            _who = '我' if _who == (_my_nick or _who) else _who
                            line += f"\n     ↪ 回的是{_who}：{_tgt_text[:60]}{'…' if len(_tgt_text) > 60 else ''}"
                        if cid:
                            line += f"\n     comment_id: {cid}"
                        out.append(line)
            return "\n".join(out)

        for i, msg in enumerate(msgs, 1):
            user = msg.get('user_info') or msg.get('user') or {}
            nickname = user.get('nickname', '未知用户')
            indicator = user.get('indicator', '')  # "作者"/"粉丝" 等身份标注
            title = msg.get('title', '')           # 动作描述，如"回复了你的评论"
            ts = msg.get('time', 0)
            try:
                time_str = datetime.fromtimestamp(int(ts)).strftime('%Y-%m-%d %H:%M') if ts else ''
            except Exception:
                time_str = str(ts)
            comment_info = msg.get('comment_info') or {}
            comment = comment_info.get('content') or comment_info.get('note_text') or comment_info.get('text') or ''
            note = msg.get('item_info') or {}
            note_content = note.get('content') or note.get('display_title') or note.get('displayTitle') or ''
            note_id = note.get('id', '')
            note_token = note.get('xsec_token', '')
            _remember_note_token(note_id, note_token, 'pc_notice')
            note_url = f"https://www.xiaohongshu.com/explore/{note_id}" if note_id else ''
            if note_url and note_token:
                note_url += f"?xsec_token={note_token}&xsec_source=pc_notice"
            this_cid = comment_info.get('id', '')
            target_cid = (comment_info.get('target_comment') or {}).get('id', '')

            line = f"{i}. **{nickname}**"
            if indicator:
                line += f"（{indicator}）"
            line += f" {title}"
            if time_str:
                line += f"  {time_str}"
            if comment:
                line += f"\n   💬 {comment}"
            if note_content:
                line += f"\n   📝 笔记：{note_content[:50]}{'…' if len(note_content) > 50 else ''}"
            if note_url:
                line += f"\n   🔗 {note_url}"
            if note_id:
                line += f"\n   🆔 note_id: {note_id}"
                if note_token:
                    line += f"  xsec_token: {note_token}"
            if this_cid and this_cid in _replied:
                line += f"\n   ✅ 已回复（{_replied[this_cid]}），comment_id: {this_cid}"
            elif this_cid:
                line += f"\n   💬 comment_id（可直接 reply_comment 回复这条）: {this_cid}"
            if target_cid:
                line += f"\n   ↩️ 对方回复的是你的评论 comment_id: {target_cid}"
            result += line + "\n\n"

        return result

    except Exception as e:
        return f"获取通知失败：{e}"


_user_name_cache: dict = {}   # hex_id -> 昵称（search_user 搜到的），get_user_notes 找不到链接时用昵称重新搜


async def _click_user_tab(page) -> bool:
    """搜索结果页点"用户"标签：用拟人点击；找不到元素才退回 JS 点击。"""
    try:
        loc = page.locator('[class*="tab"], [class*="filter"] span, nav a, .search-tab, ul.tabs li, .channel').filter(
            has_text=re.compile(r'^\s*用户\s*$')).first
        if await loc.count() and await loc.is_visible():
            await _human_click(page, element=await loc.element_handle())
            return True
    except Exception:
        pass
    print("[search] 没找到可点的\"用户\"标签（不再用 JS 点击兜底）", file=sys.stderr, flush=True)
    return False


async def _open_user_search(page, keyword: str):
    """像真人一样搜用户：搜索框输入关键词回车（失败才直接打开搜索链接），再点"用户"标签。返回是否点到了标签。"""
    if not await _search_via_ui(page, keyword):
        await page.goto(f"https://www.xiaohongshu.com/search_result_ai?keyword={quote(keyword)}&source=web_explore_feed", timeout=30000)
        try:
            await _wait_js(page, "window.__INITIAL_STATE__ !== undefined", timeout=15000)
        except Exception:
            pass
    await _rand_sleep(1.5)
    clicked = await _click_user_tab(page)
    if clicked:
        await _rand_sleep(2)
    return clicked


async def _open_profile_human(page, hex_id: str, token: str):
    """打开作者主页：像真人一样在搜索结果页点作者头像/昵称——小红书这里是在**新标签页**打开的。
    返回 (主页所在页面, 是否新开了标签页)。找不到链接时先用缓存的昵称重新搜一次；还不行才直接 goto（旧做法）。"""
    sel = f'a[href*="/user/profile/{hex_id}"]'

    # 12-13：看自己的主页就点左边栏"我"（站内跳转），不要拼网址
    try:
        _me = open(_MY_ID_FILE).read().strip()
    except Exception:
        _me = ""
    if _me and hex_id == _me and 'www.xiaohongshu.com' in (page.url or ''):
        try:
            if re.search(r'/explore/[0-9a-f]{24}', page.url or ''):
                await page.keyboard.press('Escape')
                await asyncio.sleep(_random.uniform(0.8, 1.6))
            loc = page.locator(f'a.link-wrapper[href*="/user/profile/{hex_id}"]').first
            if await loc.count() and await loc.is_visible():
                await _human_click(page, await loc.element_handle())
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    if f'/user/profile/{hex_id}' in (page.url or ''):
                        print("[profile] 点左边栏'我'进自己主页", file=sys.stderr, flush=True)
                        return page, False
        except Exception as e:
            print(f"[profile] 点'我'失败：{e}", file=sys.stderr, flush=True)

    async def _find():
        if '/search_result' not in (page.url or ''):
            return None
        for a in await page.query_selector_all(sel):
            try:
                if await a.is_visible() and not await a.evaluate("el => !!el.closest('header, nav, .nav, .sidebar, .side-bar')"):
                    return a
            except Exception:
                continue
        return None

    link = await _find()
    if link is None and _user_name_cache.get(hex_id):
        try:
            await _open_user_search(page, _user_name_cache[hex_id])
            link = await _find()
        except Exception as e:
            print(f"[profile] 重新搜昵称失败: {str(e)[:80]}", file=sys.stderr, flush=True)
    if link is not None:
        try:
            async with page.context.expect_page(timeout=8000) as pi:
                await _human_click(page, element=link)
            newp = await pi.value
            newp.set_default_timeout(30000)
            try:
                await newp.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:
                pass
            return newp, True
        except Exception:
            if f'/user/profile/{hex_id}' in (page.url or ''):  # 没开新标签、原页跳转了
                return page, False
    url = f"https://www.xiaohongshu.com/user/profile/{hex_id}"
    if token:
        url += f"?xsec_token={token}&xsec_source=pc_search"
    await page.goto(url, timeout=30000)
    return page, False


@mcp.tool()
async def search_user(keywords: str) -> str:
    """搜索小红书用户，返回匹配用户的昵称、hex ID 和 xsec_token。

    支持按小红书号（纯数字）或昵称搜索。小红书号搜索结果精确唯一；
    昵称搜索可能返回多个同名用户，需人工确认。

    示例: search_user(keywords="某某")

    Args:
        keyword: 小红书号（如 1103700607）或用户昵称
    """
    keyword = keywords
    _rl = _RateLimit.check('search')
    if _rl:
        return _rl

    login_status = await ensure_browser(require_login=False)
    if not login_status:
        return "请先登录小红书账号"
    if not is_logged_in:
        return "⚠️ 小红书当前是未登录（游客）状态，搜索会返回空结果。请先在 Chrome 里扫码登录后再试。"
    if not main_page:
        return "浏览器初始化失败，请重试"

    is_number = keyword.isdigit()
    try:
        await _open_user_search(main_page, keyword)

        # 只在用户搜索容器内找链接，优先找 __INITIAL_STATE__
        results = await main_page.evaluate('''() => {
            const found = [];
            const seen = new Set();

            // 尝试从 __INITIAL_STATE__ 拿干净的用户数据
            try {
                const state = window.__INITIAL_STATE__;
                const items = state?.search?.result?.items
                    || state?.searchResult?.items
                    || [];
                for (const item of items) {
                    const u = item?.user || item?.userInfo || item;
                    const hexId = u?.userId || u?.id || '';
                    if (!/^[0-9a-f]{20,}$/.test(hexId) || seen.has(hexId)) continue;
                    seen.add(hexId);
                    found.push({
                        hex_id: hexId,
                        token: u?.xsecToken || '',
                        nickname: u?.nickname || u?.name || ''
                    });
                }
                if (found.length) return found;
            } catch(e) {}

            // fallback: 只找"用户"tab容器内的卡片（class 含 user-item / user-card 等）
            // 跳过导航栏、自身账号区域
            const links = Array.from(document.querySelectorAll('a[href*="/user/profile/"]'));
            for (const a of links) {
                if (a.closest('header, nav, .nav, .sidebar, .side-bar, .login-btn, .reds-count, .user-info-wrapper')) continue;
                const href = a.getAttribute('href') || '';
                const m = href.match(/\/user\/profile\/([0-9a-f]{20,})/);
                if (!m || seen.has(m[1])) continue;
                seen.add(m[1]);
                const url = new URL(href, location.href);
                const card = a.closest('section, li, [class*="user-item"], [class*="user-card"]') || a.parentElement;
                // 只取直接子元素中第一个纯文字节点作昵称，避免混入日期
                const nameEl = card?.querySelector('[class*="name"]:not([class*="count"]):not([class*="date"]), [class*="nick"]');
                const nickname = nameEl?.childNodes[0]?.textContent?.trim() || nameEl?.innerText?.split('\\n')[0]?.trim() || '';
                found.push({
                    hex_id: m[1],
                    token: url.searchParams.get('xsec_token') || '',
                    nickname
                });
            }
            return found;
        }''')

        if not results:
            return f"未找到用户「{keyword}」，请确认小红书号或昵称是否正确"

        # 把所有搜到的用户 token 存入缓存，get_user_notes 自动使用
        for u in results:
            if u['hex_id'] and u['token']:
                _user_token_cache[u['hex_id']] = u['token']
            if u['hex_id'] and u.get('nickname'):
                _user_name_cache[u['hex_id']] = u['nickname']

        # 数字小红书号是唯一的，直接取第一个
        if is_number:
            u = results[0]
            lines = [
                f"找到用户：",
                f"昵称：{u['nickname'] or '(未获取)'}",
                f"hex ID：{u['hex_id']}",
                f"主页：https://www.xiaohongshu.com/user/profile/{u['hex_id']}",
                "",
                "直接用 hex ID 调用 get_user_notes，token 已自动缓存。"
            ]
            return "\n".join(lines)

        lines = [f"搜索「{keyword}」，找到 {len(results)} 个用户：\n"]
        for i, u in enumerate(results, 1):
            lines.append(f"{i}. 昵称：{u['nickname'] or '(未获取)'}")
            lines.append(f"   hex ID：{u['hex_id']}")
            lines.append(f"   主页：https://www.xiaohongshu.com/user/profile/{u['hex_id']}")
            lines.append("")
        lines.append("用 hex ID 调用 get_user_notes，token 已自动缓存。")
        _RateLimit.record('search')
        return "\n".join(lines)

    except Exception as e:
        return f"搜索用户失败：{str(e)}"


@mcp.tool()
async def get_user_notes(user: str, xsec_token: str = "", limit: int = 20) -> str:
    """获取指定用户主页的笔记列表。

    示例: get_user_notes(user="小红书号或 hex id", limit=10)；看自己主页：get_user_notes(user="me")

    Args:
        user: 小红书号（纯数字）或 hex id；传 "me"/"自己" 看当前登录账号自己的主页
        xsec_token: 一般不需要传，传小红书号时自动获取，传 hex ID 时从缓存取。
        limit: 最多返回笔记数，默认 20
    """
    user_id = await _resolve_user(user)
    _rg = _read_gate()
    if _rg:
        return _rg
    login_status = await ensure_browser(require_login=False)
    if not login_status:
        return "请先登录小红书账号"
    if not main_page:
        return "浏览器初始化失败，请重试"

    hex_id = user_id
    token = xsec_token
    up = None
    opened_new = False

    try:
        # 纯数字小红书号：自动搜索拿 hex ID 和 token
        if user_id.isdigit():
            await _open_user_search(main_page, user_id)
            found = await main_page.evaluate('''() => {
                const links = Array.from(document.querySelectorAll('a[href*="/user/profile/"]'));
                for (const a of links) {
                    if (a.closest('header, nav, .nav, .sidebar, .side-bar, .login-btn, .reds-count, .user-info-wrapper')) continue;
                    const m = (a.getAttribute('href') || '').match(/\/user\/profile\/([0-9a-f]{20,})/);
                    if (!m) continue;
                    const url = new URL(a.getAttribute('href'), location.href);
                    return { hex_id: m[1], token: url.searchParams.get('xsec_token') || '' };
                }
                return null;
            }''')
            if not found:
                return f"无法通过小红书号 {user_id} 找到对应用户"
            hex_id = found['hex_id']
            token = found['token']
            if token:
                _user_token_cache[hex_id] = token
        else:
            # hex ID：从缓存取 token
            token = token or _user_token_cache.get(hex_id, "")

        profile_url = f"https://www.xiaohongshu.com/user/profile/{hex_id}"
        if token:
            profile_url += f"?xsec_token={token}&xsec_source=pc_search"

        # 像真人那样在搜索结果里点作者（新标签页打开）；找不到才直接 goto
        up, opened_new = await _open_profile_human(main_page, hex_id, token)
        if opened_new and XHS_XINPUT:   # 12-13：新标签页也要切前台、校准系统级鼠标（不然整页都是 CDP 鼠标）
            try:
                await up.bring_to_front()
                await _x_prepare(up)
            except Exception:
                pass
        await _dwell(up, _random.uniform(3, 5))

        # 检查是否被拦截
        title = await up.title()
        if "安全限制" in title or "未连接" in title:
            return f"访问被拦截（{title}），请检查 xsec_token 是否有效"

        # 提取用户信息和笔记——直接读 DOM（比穿透 Vue Proxy 更可靠）
        data = await up.evaluate(f'''() => {{
            const result = {{ nickname: "", desc: "", fans: "", notes: [] }};

            // 用户昵称
            const nameEl = document.querySelector('.user-nickname') ||
                           document.querySelector('[class*="user-name"]') ||
                           document.querySelector('.info .name');
            if (nameEl) result.nickname = nameEl.innerText.trim();

            // 用户简介
            const descEl = document.querySelector('.user-desc') ||
                           document.querySelector('[class*="desc"]');
            if (descEl) result.desc = descEl.innerText.trim().slice(0, 100);

            // 粉丝数（从互动数字里找）
            const countEls = document.querySelectorAll('[class*="count"]');
            for (const el of countEls) {{
                const label = el.closest('[class*="item"]')?.querySelector('[class*="label"]')?.innerText || '';
                if (label.includes('粉丝')) {{ result.fans = el.innerText.trim(); break; }}
            }}

            // 笔记列表：用教程验证过的选择器
            const noteItems = document.querySelectorAll('[class*="note-item"]');
            const seen = new Set();
            noteItems.forEach(el => {{
                if (result.notes.length >= {limit}) return;
                const titleEl = el.querySelector('.footer a.title span') ||
                                el.querySelector('a.title span') ||
                                el.querySelector('[class*="title"] span') ||
                                el.querySelector('[class*="title"]');
                const coverEl = el.querySelector('a.cover') ||
                                el.querySelector('a[href*="/explore/"]');
                const likeEl  = el.querySelector('[class*="like-wrapper"] span') ||
                                el.querySelector('[class*="count"]');
                const topEl   = el.querySelector('.top-wrapper');

                const href = coverEl?.getAttribute('href') || '';
                if (!href || seen.has(href)) return;
                seen.add(href);

                const fullUrl = href.startsWith('http') ? href :
                                'https://www.xiaohongshu.com' + href;
                result.notes.push({{
                    title: titleEl?.innerText?.trim() || '无标题',
                    url:   fullUrl,
                    likes: likeEl?.innerText?.trim() || '',
                    top:   !!topEl,
                }});
            }});

            // 兜底：页面文字片段（诊断用）
            if (!result.nickname && result.notes.length === 0) {{
                result.raw_text = document.body.innerText.slice(0, 1000);
            }}
            return result;
        }}''')

        # 如果首屏没拿到，滚动一次再试
        if not data.get('notes'):
            await _wheel_by(up, 600)
            await _rand_sleep(2)
            data = await up.evaluate(f'''() => {{
                const notes = [];
                const seen = new Set();
                document.querySelectorAll('[class*="note-item"]').forEach(el => {{
                    if (notes.length >= {limit}) return;
                    const titleEl = el.querySelector('.footer a.title span') ||
                                    el.querySelector('a.title span') ||
                                    el.querySelector('[class*="title"]');
                    const coverEl = el.querySelector('a.cover') ||
                                    el.querySelector('a[href*="/explore/"]');
                    const href = coverEl?.getAttribute('href') || '';
                    if (!href || seen.has(href)) return;
                    seen.add(href);
                    notes.push({{
                        title: titleEl?.innerText?.trim() || '无标题',
                        url: href.startsWith('http') ? href : 'https://www.xiaohongshu.com' + href,
                        likes: '',
                    }});
                }});
                return {{ notes, raw_text: notes.length === 0 ? document.body.innerText.slice(0, 1000) : '' }};
            }}''')

        # 格式化输出
        parts = []
        if data.get('nickname'):
            parts.append(f"👤 {data['nickname']}")
        if data.get('desc'):
            parts.append(f"📝 {data['desc']}")
        if data.get('fans'):
            parts.append(f"👥 粉丝 {data['fans']}")
        parts.append(f"🔗 {profile_url}\n")

        notes = data.get('notes', [])
        if notes:
            parts.append(f"📒 笔记列表（共 {len(notes)} 条）：\n")
            for i, note in enumerate(notes, 1):
                line = f"{i}. {'📌 ' if note.get('top') else ''}{note['title']}"
                if note.get('likes'):
                    line += f"  ❤️{note['likes']}"
                line += f"\n   {note['url']}"
                parts.append(line)
            return "\n".join(parts)
        elif data.get('raw_text'):
            parts.append(f"\n⚠️ 未找到笔记，页面内容：\n{data['raw_text']}")
            return "\n".join(parts)
        else:
            return f"未能获取用户笔记（hex_id={hex_id}），可能收藏不可见或页面结构变化"

    except Exception as e:
        return f"获取用户笔记失败：{str(e)}"
    finally:
        if opened_new and up is not None:  # 看完把新标签页关掉，回到搜索结果那个标签页（像真人 Ctrl+W）
            try:
                await asyncio.sleep(_random.uniform(0.6, 1.8))
                await up.close()
                await main_page.bring_to_front()
            except Exception:
                pass


# ─── 首页 Feed / 我的笔记 ─────────────────────────────────────────────────────────

@mcp.tool()
async def list_feeds(limit: int = 20, verbose: bool = False) -> str:
    """获取小红书首页推荐 feed 流。

    Args:
        limit: 返回条数，默认 20，最多 100
        verbose: False（默认）只返回标题、作者、点赞、链接；True 额外返回 xsecToken
    """
    _rg = _read_gate()
    if _rg:
        return _rg
    login_status = await ensure_browser(require_login=False)
    if not login_status:
        return "请先登录小红书账号"
    if not main_page:
        return "浏览器初始化失败，请重试"

    target = min(limit, 100)
    try:
        await _go_home(main_page)
        try:
            await _wait_js(main_page, "window.__INITIAL_STATE__ !== undefined", timeout=20000)
        except Exception:
            pass
        await _rand_sleep(2)

        raw = await main_page.evaluate("""() => {
            const state = window.__INITIAL_STATE__;
            if (!state?.feed?.feeds) return '[]';
            const feeds = state.feed.feeds;
            const data = feeds.value !== undefined ? feeds.value : feeds._value;
            return data ? JSON.stringify(data) : '[]';
        }""")
        feeds = json.loads(raw) if raw else []

        items = []
        for item in feeds[:target]:
            note_card = item.get('noteCard') or item.get('note_card') or {}
            user = note_card.get('user') or {}
            interact = note_card.get('interactInfo') or note_card.get('interact_info') or {}
            _remember_note_token(item.get('id', ''), item.get('xsec_token') or item.get('xsecToken') or '', 'pc_feed')
            items.append({
                'id': item.get('id', ''),
                'xsecToken': item.get('xsec_token') or item.get('xsecToken') or '',
                'title': note_card.get('displayTitle') or note_card.get('display_title') or note_card.get('title') or '',
                'type': note_card.get('type') or 'normal',
                'author': user.get('nickname') or '',
                'likes': interact.get('likedCount') or interact.get('liked_count') or '0',
            })

        if not items:
            return "首页 feed 为空，可能需要重新登录"

        result = f"首页推荐（{len(items)} 条）：\n\n"
        for i, item in enumerate(items, 1):
            if verbose:
                url = f"https://www.xiaohongshu.com/explore/{item['id']}?xsec_token={item['xsecToken']}&xsec_source=pc_feed"
                result += (
                    f"{i}. 【{item['title'] or '无标题'}】  {item['type']}\n"
                    f"   作者: {item['author']}  ❤️{item['likes']}\n"
                    f"   xsecToken: {item['xsecToken']}\n"
                    f"   {url}\n\n"
                )
            else:
                url = f"https://www.xiaohongshu.com/explore/{item['id']}"
                result += (
                    f"{i}. 【{item['title'] or '无标题'}】  {item['author']}  ❤️{item['likes']}\n"
                    f"   {url}\n\n"
                )
        return result

    except Exception as e:
        return f"获取首页 feed 失败：{e}"


@mcp.tool()
async def get_my_notes(limit: int = 50) -> str:
    """获取自己已发布的笔记列表。返回的链接可直接传给 delete_note(note=...)。

    Args:
        limit: 最多返回条数，默认 50
    """
    _rg = _read_gate()
    if _rg:
        return _rg
    login_status = await ensure_browser()
    if not login_status:
        return "请先登录小红书账号"
    if not browser_context:
        return "浏览器上下文未初始化"

    CREATOR_API = "creator.xiaohongshu.com/api/galaxy/v2/creator/note/user/posted"
    all_notes = []
    seen_ids = set()

    try:
        page = await _open_publish_page()   # 12-13：点左边栏"发布"进创作者中心（新标签页），下面再点"笔记管理"
        page.set_default_timeout(30000)

        # 监听 API 响应
        async def on_response(response):
            if CREATOR_API not in response.url:
                return
            try:
                data = await response.json()
                if data.get('success') and data.get('data', {}).get('notes'):
                    for n in data['data']['notes']:
                        nid = n.get('note_id') or n.get('noteId') or n.get('id') or ''
                        if nid and nid not in seen_ids:
                            seen_ids.add(nid)
                            info = n.get('interact_info') or n.get('interactInfo') or {}
                            likes = (
                                n.get('likes') or
                                info.get('liked_count') or info.get('likedCount') or
                                info.get('like_count') or info.get('likeCount') or
                                n.get('liked_count') or n.get('like_count') or '0'
                            )
                            xsec = (
                                n.get('xsec_token') or n.get('xsecToken') or
                                n.get('sec_token') or ''
                            )
                            _remember_note_token(nid, xsec, 'pc_user')  # 之后只给 note_id 也能打开这条笔记
                            tab_status = n.get('tab_status')
                            status_label = {0: '草稿', 1: '已发布', 2: '审核中', 3: '违规下架'}.get(tab_status, str(tab_status) if tab_status is not None else '')
                            all_notes.append({
                                'id': nid,
                                'title': n.get('display_title') or n.get('displayTitle') or n.get('title') or '',
                                'type': n.get('type') or 'normal',
                                'likes': str(likes) if likes else '0',
                                'views': str(n.get('view_count') or '0'),
                                'comments': str(n.get('comments_count') or '0'),
                                'collects': str(n.get('collected_count') or '0'),
                                'xsec_token': xsec,
                                'status': status_label,
                                'time': n.get('last_update_time') or n.get('lastUpdateTime') or '',
                            })
            except Exception:
                pass

        page.on('response', on_response)

        await _creator_nav_note_manager(page, "https://creator.xiaohongshu.com/new/note-manager?source=official")

        title = await page.title()
        if "登录" in title or "login" in title.lower():
            await page.close()
            return "创作者中心需要登录，请先在浏览器中登录"

        # 等待首次 API 响应
        try:
            await page.wait_for_response(
                lambda r: CREATOR_API in r.url,
                timeout=15000
            )
        except Exception:
            pass
        await _rand_sleep(2)

        # 滚动加载更多
        no_new = 0
        while len(all_notes) < limit and no_new < 3:
            prev = len(all_notes)
            await _wheel_over_selector(page, '.note-list, .content-container, main', 500)
            await _rand_sleep(1.5)
            if len(all_notes) == prev:
                no_new += 1
            else:
                no_new = 0

        await page.close()

        if not all_notes:
            return "未获取到已发布笔记（可能账号没有发布内容，或创作者中心登录状态不同）"

        notes = all_notes[:limit]
        result = f"已发布笔记（共 {len(notes)} 条）：\n\n"
        for i, n in enumerate(notes, 1):
            url = f"https://www.xiaohongshu.com/explore/{n['id']}"
            if n.get('xsec_token'):
                url += f"?xsec_token={n['xsec_token']}&xsec_source=pc_user"
            result += (
                f"{i}. 【{n['title'] or '无标题'}】  {n['type']}  {n['status']}\n"
                f"   ❤️{n['likes']}  💬{n['comments']}  ⭐{n['collects']}  👁{n['views']}\n"
                f"   {url}\n\n"
            )
        return result

    except Exception as e:
        return f"获取已发布笔记失败：{e}"


# ─── 点赞 / 取消点赞 ────────────────────────────────────────────────────────────

async def _release_note_page(page):
    """_navigate_note 用完后的收尾：新开的标签页关掉；复用的主标签页不能关。"""
    try:
        if page is main_page:
            return
        if page in _BORROWED_PAGES:  # 借用的是用户自己开着的页面，不能关
            _BORROWED_PAGES.discard(page)
            return
        await page.close()
    except Exception:
        pass


_BORROWED_PAGES = set()


async def _navigate_note(note_id: str, xsec_token: str = "", borrow: bool = False) -> tuple:
    """打开笔记页面，返回 (page, error_str)。page 用完后调用方负责关闭。
    borrow=True：浏览器里已有页面停在这条笔记上（比如用户自己开着的）就直接借用，不再新开标签页；
    借来的页面经 _release_note_page 释放时不会被关。"""
    login_status = await ensure_browser()
    if not login_status:
        return None, "请先登录小红书账号"
    if not browser_context:
        return None, "浏览器上下文未初始化"

    _rp = _reusable_note_page(note_id)
    if _rp is not None:  # 刚读过/评论过这条、页面还停在上面：直接用，不新开标签页重新加载
        print("[nav] 页面还停在刚读过的笔记上：复用，不新开标签页", file=sys.stderr, flush=True)
        await _dwell(_rp, _random.uniform(1.0, 2.5))
        return _rp, None

    if borrow:
        try:
            for _bp in browser_context.pages:
                if _bp is not main_page and not _bp.is_closed() \
                        and re.search(r'/explore/' + re.escape(note_id), _bp.url or ''):
                    print("[nav] 浏览器里已有页面停在这条笔记上：借用，不新开标签页", file=sys.stderr, flush=True)
                    _BORROWED_PAGES.add(_bp)
                    await _dwell(_bp, _random.uniform(1.0, 2.5))
                    return _bp, None
        except Exception as _e:
            print(f"[nav] 查找可借用页面出错，改为新开：{_e}", file=sys.stderr, flush=True)

    # 12-13：不再新开标签页拼网址（还硬塞 xsec_source=pc_feed）；在主标签页上走 _open_note（列表里点卡片 / 私信点卡片 / 粘贴链接）
    url = f"https://www.xiaohongshu.com/explore/{note_id}"
    xsec_token = xsec_token or _note_token_cache.get(note_id, '')
    if xsec_token:
        url += f"?xsec_token={xsec_token}&xsec_source={_token_src.get(note_id) or 'pc_feed'}"
    _how = await _open_note(main_page, url)
    page = main_page
    await asyncio.sleep(_random.uniform(2, 4))
    if _how != 'reuse':
        # 12-13（审查第 11 条）：新打开的笔记，点赞/收藏/回复前先看一会儿，不要打开两三秒就点
        try:
            _rs = await _read_secs(page)
            await _dwell(page, _rs * _random.uniform(0.3, 0.6))
            if _random.random() < 0.6:
                await _wheel_by(page, _random.randint(240, 480))
                await _dwell(page, _random.uniform(1.0, 3.0))
        except Exception:
            pass

    title = await page.title()
    if "安全限制" in title:
        return None, f"访问被拦截：{title}"   # page 现在就是主标签页，不能关

    try:
        await _wait_js(page, "window.__INITIAL_STATE__ !== undefined", timeout=15000)
    except Exception:
        pass
    await _rand_sleep(1.5)
    return page, None


@mcp.tool()
async def like_note(note: str, xsec_token: str = "", unlike: bool = False) -> str:
    """点赞或取消点赞一篇笔记。note 直接传 search_notes / list_feeds 返回的笔记链接即可（链接里自带 xsec_token）。

    示例: like_note(note="笔记链接或 id")

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        xsec_token: 笔记的 xsec_token（从搜索结果或 feed 获取，可留空）
        unlike: True 为取消点赞，默认 False（点赞）
    """
    note_id, xsec_token = _note_id_token(note, xsec_token)
    _rl = _RateLimit.check('like')
    if _rl:
        return _rl

    page, err = await _navigate_note(note_id, xsec_token)
    if err:
        return err

    try:
        action = "取消点赞" if unlike else "点赞"

        # 读当前状态
        is_liked = await page.evaluate("""() => {
            const state = window.__INITIAL_STATE__;
            const map = state?.note?.noteDetailMap;
            if (map) {
                const key = state?.note?.currentNoteId || Object.keys(map)[0];
                return map[key]?.note?.interactInfo?.liked || false;
            }
            return false;
        }""")

        if (unlike and not is_liked) or (not unlike and is_liked):
            return f"无需操作：笔记当前{'已点赞' if is_liked else '未点赞'}"

        # 点击按钮
        like_btn = await page.query_selector(
            ".interact-container .left .like-wrapper, .engage-bar .like-wrapper"
        )
        if not like_btn:
            return f"{action}失败：找不到点赞按钮"

        await _human_click(page, like_btn)
        await _rand_sleep(0.8)
        _RateLimit.record('like')
        return f"✅ {action}成功（笔记 {note_id}）"

    except Exception as e:
        return f"{action if 'action' in dir() else '操作'}失败：{e}"
    finally:
        await asyncio.sleep(_random.uniform(0.5, 1.2))
        await _release_note_page(page)


@mcp.tool()
async def favorite_note(note: str, xsec_token: str = "", unfavorite: bool = False) -> str:
    """收藏或取消收藏一篇笔记。note 直接传 search_notes / list_feeds 返回的笔记链接即可（链接里自带 xsec_token）。

    示例: favorite_note(note="笔记链接或 id")

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        xsec_token: 笔记的 xsec_token（从搜索结果或 feed 获取，可留空）
        unfavorite: True 为取消收藏，默认 False（收藏）
    """
    note_id, xsec_token = _note_id_token(note, xsec_token)
    _rl = _RateLimit.check('like')
    if _rl:
        return _rl

    page, err = await _navigate_note(note_id, xsec_token)
    if err:
        return err

    try:
        action = "取消收藏" if unfavorite else "收藏"

        is_collected = await page.evaluate("""() => {
            const state = window.__INITIAL_STATE__;
            const map = state?.note?.noteDetailMap;
            if (map) {
                const key = state?.note?.currentNoteId || Object.keys(map)[0];
                return map[key]?.note?.interactInfo?.collected || false;
            }
            return false;
        }""")

        if (unfavorite and not is_collected) or (not unfavorite and is_collected):
            return f"无需操作：笔记当前{'已收藏' if is_collected else '未收藏'}"

        collect_btn = await page.query_selector(
            ".interact-container .left .collect-wrapper, .engage-bar .collect-wrapper"
        )
        if not collect_btn:
            return f"{action}失败：找不到收藏按钮"

        await _human_click(page, collect_btn)
        await _rand_sleep(0.8)
        _RateLimit.record('like')
        return f"✅ {action}成功（笔记 {note_id}）"

    except Exception as e:
        return f"{action if 'action' in dir() else '操作'}失败：{e}"
    finally:
        await asyncio.sleep(_random.uniform(0.5, 1.2))
        await _release_note_page(page)


# ── 通知里的评论：记下见过的，回复/点赞时点通知直接跳到楼层（12-14）──────────────
_NOTIF_CIDS = {}                       # comment_id -> 最近在通知里见到的时间
_LAST_MENTIONS = {"t": 0.0, "msgs": []}


def _note_mentions(msgs):
    now = _time.time()
    _LAST_MENTIONS.update(t=now, msgs=list(msgs or []))
    for m in msgs or []:
        cid = (m.get('comment_info') or {}).get('id', '')
        if cid:
            _NOTIF_CIDS[cid] = now


def _cid_in_notifications(cid: str) -> bool:
    return bool(cid) and _time.time() - _NOTIF_CIDS.get(cid, 0) < 3 * 86400


async def _open_comment_via_notification(page, comment_id: str) -> bool:
    """在通知页点这条评论的内容 → 当前标签页跳到笔记、页面自己把这条评论滚到屏幕上（12-14 实测）。
    不在通知页就先进去。成功返回 True（page 停在笔记上、评论在视口里）。"""
    try:
        msgs = _LAST_MENTIONS["msgs"] if ('/notification' in (page.url or '') and _time.time() - _LAST_MENTIONS["t"] < 300) else None
        if not msgs:
            cap = {}

            async def on_resp(r):
                if '/you/mentions' in r.url:
                    try:
                        cap['d'] = await r.json()
                    except Exception:
                        pass
            page.on('response', on_resp)
            try:
                await _enter_notifications(page)
                await _rand_sleep(2.5)
            finally:
                page.remove_listener('response', on_resp)
            msgs = ((cap.get('d') or {}).get('data') or {}).get('message_list') or []
            _note_mentions(msgs)
        ids = [(m.get('comment_info') or {}).get('id', '') for m in msgs]
        if comment_id not in ids:
            return False
        item = page.locator('.tabs-content-container > .container').nth(ids.index(comment_id))
        el = await item.locator('.interaction-content').first.element_handle(timeout=5000)
        await _wheel_into_view(el)
        await _dwell(page, _random.uniform(0.8, 2.0))
        await _human_click(page, element=el)
        for _ in range(20):
            await asyncio.sleep(0.5)
            ok = await page.evaluate("""(cid) => { const e = document.querySelector('#comment-' + cid);
                if (!e) return false; const r = e.getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight; }""", comment_id)
            if ok:
                print(f"[notif] 点通知里的评论，跳到楼层 {comment_id}", file=sys.stderr, flush=True)
                await _dwell(page, _random.uniform(1.5, 3.5))
                return True
    except Exception as e:
        print(f"[notif] 从通知跳到楼层失败：{e}", file=sys.stderr, flush=True)
    return False


async def _reply_via_notification(comment_id: str, content: str):
    """在通知页直接回复（真人最常见的回复路径）。
    返回 (handled, msg)：handled=False 表示通知里没找到这条/没能打开回复框，什么都没发，调用方可走原路径。"""
    global notifications_page
    if not main_page or main_page.is_closed():
        return (False, "浏览器主标签页不可用")  # 主标签页不在，这轮不做
    page = main_page
    cap = {}

    async def on_resp(r):
        if '/you/mentions' in r.url:
            try:
                cap['d'] = await r.json()
            except Exception:
                pass

    page.on('response', on_resp)
    try:
        await _enter_notifications(page)
        await _rand_sleep(3)
    finally:
        page.remove_listener('response', on_resp)

    msgs = ((cap.get('d') or {}).get('data') or {}).get('message_list') or []
    _note_mentions(msgs)
    ids = [(m.get('comment_info') or {}).get('id', '') for m in msgs]
    if comment_id not in ids:
        return False, ''
    idx = ids.index(comment_id)
    items = page.locator('.tabs-content-container > .container')
    if await items.count() <= idx:
        return False, ''
    item = items.nth(idx)

    # 核对 DOM 这一条确实是目标评论（表情会渲染成图片，所以去掉 [xxR] 后比前 6 个字）
    def _norm(t):
        return re.sub(r'\[[^\]]{1,8}\]|\s', '', t or '')[:6]
    expected = _norm((msgs[idx].get('comment_info') or {}).get('content', ''))
    try:
        actual = _norm(await item.locator('.interaction-content').inner_text(timeout=3000))
    except Exception:
        actual = ''
    if expected and actual and expected != actual:
        print(f"[notif_reply] DOM 与接口对不上：{expected} vs {actual}，改走笔记页", file=sys.stderr, flush=True)
        return False, ''

    await _wheel_into_view(item)
    await asyncio.sleep(_random.uniform(2, 5))  # 先读一下这条通知
    btn = await item.locator('.action-reply').element_handle(timeout=5000)
    await _human_click(page, btn)
    await _rand_sleep(1.2)
    try:
        ta = await item.locator('textarea.comment-input').element_handle(timeout=5000)
    except Exception:
        return False, ''
    await _human_click(page, ta)
    await _rand_sleep(0.5)
    await _ensure_nl_route(page)
    await _human_type(page, content, soft_newline=True)
    await asyncio.sleep(_random.uniform(0.8, 2.0))

    # ── 以下点了发送，出任何问题都不能再走原路径，否则会重复发 ──
    try:
        sub = await item.locator('button.submit').element_handle(timeout=3000)
        await _human_click(page, sub)
        await _rand_sleep(2)
        risk = await _detect_risk(page)
        if risk:
            _RateLimit.trip(risk)
            return True, f"🛑 提交后检测到风控（{risk}），已熔断。回复可能没发出去，请到浏览器里确认。"
        left = ''
        try:
            if await item.locator('textarea.comment-input').count():
                left = await item.locator('textarea.comment-input').input_value(timeout=1000)
        except Exception:
            pass
        if left.strip():
            return True, "⚠️ 点了发送但输入框里还有内容，可能没发出去，请到浏览器确认（未自动重试，避免重复）。"
        return True, "✅ 回复成功（通知页直接回复）"
    except Exception as e:
        return True, f"⚠️ 发送过程中出错：{e}。可能已发出，请到浏览器确认（未自动重试，避免重复）。"


async def _reply_comment_impl(note_id: str, comment_id: str, content: str, xsec_token: str = "", force: bool = False) -> str:
    """回复笔记下的某条评论。

    Args:
        note_id: 笔记 ID
        comment_id: 要回复的评论 ID（从 get_note_comments 获取）
        content: 回复内容
        xsec_token: 笔记的 xsec_token（可留空，会用缓存）
        force: 该评论已回复过时默认拦截并提醒；确实要再回一次时传 true
    """
    _rl = _RateLimit.check('reply')
    if _rl:
        return _rl

    # 查历史回复记录：已回复过则拦截，除非 force=True（在开页面之前查，省一次导航）
    _reply_history_prefix = ''
    try:
        _prev_replies = _get_comment_history(note_id, action_type='replied', comment_id=comment_id)
        if _prev_replies:
            _lines = [f"  · {_h['created_at']}  「{_h['content'][:60]}{'…' if len(_h['content']) > 60 else ''}」" for _h in _prev_replies]
            _msg = "你已回复过该评论：\n" + "\n".join(_lines)
            if not force:
                return f"⚠️ {_msg}\n未发送。确实要再回一次，请传 force=true。"
            _reply_history_prefix = f"⚠️ {_msg}\n（force=true，本次仍已发送）\n\n"
    except Exception as e:
        print(f"[comment_history] 查询回复历史失败: {e}", file=sys.stderr, flush=True)

    # 优先在通知页直接回复（别人回我的评论都在通知里），找不到再打开笔记页
    if not await ensure_browser():
        return "请先登录小红书账号"
    _handled, _msg, _recorded, _jumped = False, '', False, False
    # 12-14：只有这条评论在通知里见过（或页面正停在通知页）才走通知；评论区里看到的评论直接去笔记页，不绕通知
    _via_notif = _cid_in_notifications(comment_id) or '/notification' in ((main_page.url if main_page else '') or '')
    if _via_notif:
        try:
            async with _notif_page_lock:
                try:
                    _handled, _msg = await _reply_via_notification(comment_id, content)
                    if _handled and _msg.startswith('✅'):
                        # 发出去了就先记账：后面"离开通知页"卡住（10-22 的 300s 超时就是这类）也不会漏记、不会被当成没发
                        _record_comment('replied', note_id, comment_id=comment_id, content=content)
                        _RateLimit.record('reply')
                        _recorded = True
                finally:
                    if main_page is not None and not main_page.is_closed():
                        if not _handled:
                            # 通知里回不了：点通知里这条评论，直接跳到笔记里它所在的楼层（不退回首页重新找）
                            _jumped = await _open_comment_via_notification(main_page, comment_id)
                        if not _jumped:
                            try:  # 回复完回首页；限时 30s，失败也不影响已发出的回复
                                await asyncio.wait_for(_watch_leave_notifications(main_page), 30)
                            except Exception as _le:
                                print(f"[notif_reply] 离开通知页出错/超时（回复已处理）：{_le}", file=sys.stderr, flush=True)
        except _RiskBlocked:
            raise
        except Exception as e:
            print(f"[notif_reply] 通知页回复失败，改走笔记页：{e}", file=sys.stderr, flush=True)
            if not _recorded:  # 已经发出并记账的，绝不能再走笔记页重发一遍
                _handled, _msg = False, ''
    if _handled:
        if _msg.startswith('✅') and not _recorded:
            _record_comment('replied', note_id, comment_id=comment_id, content=content)
            _RateLimit.record('reply')
        return f"{_reply_history_prefix}{_msg}"

    if _jumped:
        page, err = main_page, None   # 已经停在笔记里这条评论的楼层上
    else:
        page, err = await _navigate_note(note_id, xsec_token)
    if err:
        return err

    try:
        await _rand_sleep(_random.uniform(3, 6))  # 等评论区加载，顺便"读一会儿"

        # 找目标评论，支持滚动
        selector = f"#comment-{comment_id}"
        comment_el = None
        for _i in range(30):
            comment_el = await page.query_selector(selector)
            if comment_el:
                break
            if _i % 3 == 2:
                await _expand_replies(page, rounds=1)  # 楼中楼默认折叠，展开后才能定位
                comment_el = await page.query_selector(selector)
                if comment_el:
                    break
            await _wheel_by(page, (await page.evaluate("innerHeight")) * 0.8)
            await _rand_sleep(0.8)

        if not comment_el:
            return f"找不到评论 {comment_id}"

        await _wheel_into_view(comment_el)
        await _rand_sleep(0.5)

        # 点回复按钮
        reply_btn = await comment_el.query_selector(".right .interactions .reply")
        if not reply_btn:
            return "找不到回复按钮"
        await _human_click(page, reply_btn)
        await _rand_sleep(0.8)

        # 输入内容：点输入框 + 拟人输入（拼音输入法事件序列；原来是 evaluate 直接写 textContent + 合成 input 事件）
        comment_input = await page.query_selector(
            "div.input-box div.content-edit p.content-input"
        )
        if not comment_input:
            return "找不到回复输入框"
        await _human_click(page, element=comment_input)
        await _rand_sleep(0.5)
        await _human_type(page, content, soft_newline=True)
        await _rand_sleep(0.5)

        # 提交
        submit_btn = await page.query_selector("div.bottom button.submit")
        if not submit_btn:
            return "找不到提交按钮"
        await _human_click(page, submit_btn)
        await _rand_sleep(1.5)
        _risk = await _detect_risk(page)
        if _risk:
            _RateLimit.trip(_risk)
            return f"🛑 提交后检测到风控（{_risk}），已熔断。回复可能没发出去，请到浏览器里确认。"
        _record_comment('replied', note_id, comment_id=comment_id, content=content)
        _RateLimit.record('reply')
        return f"{_reply_history_prefix}✅ 回复成功"

    except Exception as e:
        return f"回复失败：{e}"
    finally:
        await asyncio.sleep(_random.uniform(0.5, 1.2))
        await _release_note_page(page)


@mcp.tool()
async def reply_comment(note: str, comment_id: str, content: str, xsec_token: str = "", force: bool = False) -> str:
    """回复笔记下的某条评论。

    示例: reply_comment(note="笔记链接或 id", comment_id="来自 get_note_comments", content="回复内容")

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        comment_id: 要回复的评论 ID（从 get_note_comments 获取）
        content: 回复内容
        xsec_token: 笔记的 xsec_token（可留空，会用缓存）
        force: 该评论已回复过时默认拦截并提醒；确实要再回一次时传 true

    整个流程有 240 秒总时限；超时返回会明确提示"可能已发出"，此时先用 get_comment_history 或到页面确认，别直接重发。
    """
    note_id, xsec_token = _note_id_token(note, xsec_token)
    try:
        return await asyncio.wait_for(_reply_comment_impl(note_id, comment_id, content, xsec_token, force), 240)
    except asyncio.TimeoutError:
        return ("⚠️ 回复流程超过 240 秒仍没结束。回复**可能已经发出去了**（10-22 出现过发出后才卡住）。"
                "请先 get_comment_history(note_id) 看有没有记录，或到页面确认，**不要直接重发**。")


@mcp.tool()
async def add_comment_history(note: str, content: str, action_type: str = "commented", comment_id: str = "") -> str:
    """手动补录一条评论/回复历史（漏记时用）。

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        content: 评论/回复内容
        action_type: commented（一级评论）或 replied（回复某条评论，需填 comment_id 为被回复的评论 ID）
        comment_id: replied 时必填；commented 时可填自己那条评论的 ID
    """
    note_id, _ = _note_id_token(note)
    if action_type not in ("commented", "replied"):
        return "action_type 只能是 commented 或 replied"
    if action_type == "replied" and not comment_id:
        return "replied 需要填被回复的 comment_id"
    _record_comment(action_type, note_id, comment_id=comment_id, content=content)
    return f"已补录：[{action_type}] 笔记 {note_id} {('→ 评论 ' + comment_id) if comment_id else ''}"


@mcp.tool()
async def get_comment_history(note: str = "", limit: int = 20) -> str:
    """查询自己的评论/回复历史。可用于检查某篇笔记是否已评论过。

    示例: get_comment_history(note="笔记链接或 id")  # 查某篇是否已评论/回复过

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        limit: 返回条数，默认 20
    """
    note_id, _ = _note_id_token(note)
    try:
        records = _get_comment_history(note_id=note_id)
        records = records[:limit]
        if not records:
            return "暂无评论/回复历史记录。"
        lines = [f"评论历史（共 {len(records)} 条）：\n"]
        for i, r in enumerate(records, 1):
            if r['action_type'] == 'replied' and r['comment_id']:
                target = f"笔记 {r['note_id']} → 评论 {r['comment_id']}"
            else:
                target = f"笔记 {r['note_id']}"
            lines.append(f"{i}. [{r['action_type']}] {r['created_at']}  {target}")
            lines.append(f"   内容：「{r['content']}」\n")
        return "\n".join(lines)
    except Exception as e:
        return f"查询历史失败：{e}"


@mcp.tool()
async def like_comment(note: str, comment_id: str, xsec_token: str = "", unlike: bool = False) -> str:
    """点赞或取消点赞笔记下的某条评论。

    示例: like_comment(note="笔记链接或 id", comment_id="来自 get_note_comments")

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        comment_id: 评论 ID
        xsec_token: 笔记的 xsec_token
        unlike: True 为取消点赞
    """
    note_id, xsec_token = _note_id_token(note, xsec_token)
    _rl = _RateLimit.check('like')
    if _rl:
        return _rl

    _jumped = False
    if _cid_in_notifications(comment_id) and await ensure_browser():
        # 12-14：通知里见过的评论（别人回我的）——点通知直接跳到楼层，不用打开笔记再一屏屏找
        async with _notif_page_lock:
            _jumped = await _open_comment_via_notification(main_page, comment_id)
    if _jumped:
        page, err = main_page, None
    else:
        page, err = await _navigate_note(note_id, xsec_token)
    if err:
        return err

    try:
        action = "取消点赞评论" if unlike else "点赞评论"
        await _rand_sleep(2)

        selector = f"#comment-{comment_id}"
        comment_el = None
        for _i in range(30):
            comment_el = await page.query_selector(selector)
            if comment_el:
                break
            if _i % 3 == 2:
                await _expand_replies(page, rounds=1)  # 楼中楼默认折叠，展开后才能定位
                comment_el = await page.query_selector(selector)
                if comment_el:
                    break
            await _wheel_by(page, (await page.evaluate("innerHeight")) * 0.8)
            await _rand_sleep(0.8)

        if not comment_el:
            return f"找不到评论 {comment_id}"

        await _wheel_into_view(comment_el)
        await _rand_sleep(0.5)

        like_btn = await comment_el.query_selector(".like .like-wrapper")
        if not like_btn:
            return f"{action}失败：找不到点赞按钮"

        # 通过 xlink:href 判断状态（#like=未赞，#liked=已赞）
        is_liked = await like_btn.evaluate("""el => {
            const use = el.querySelector('use');
            return use?.getAttribute('xlink:href') === '#liked';
        }""")

        if (unlike and not is_liked) or (not unlike and is_liked):
            return f"无需操作：评论当前{'已点赞' if is_liked else '未点赞'}"

        await _human_click(page, element=like_btn)  # 真实鼠标轨迹+真点击（原来是 JS 派发的 isTrusted=false 事件）
        await _rand_sleep(0.8)
        _RateLimit.record('like')
        return f"✅ {action}成功"

    except Exception as e:
        return f"{action if 'action' in dir() else '操作'}失败：{e}"
    finally:
        await asyncio.sleep(_random.uniform(0.5, 1.2))
        await _release_note_page(page)


@mcp.tool()
async def delete_comment(note: str, comment_id: str, xsec_token: str = "") -> str:
    """删除自己在笔记下发的某条评论（只能删自己的；别人的评论没有删除入口，会直接报错）。

    示例: delete_comment(note="笔记链接或 id", comment_id="来自 get_note_comments")

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
        comment_id: 要删的评论 ID（一级评论或楼中楼回复都行）
        xsec_token: 笔记的 xsec_token
    """
    note_id, xsec_token = _note_id_token(note, xsec_token)
    _rl = _RateLimit.check('delete')
    if _rl:
        return _rl

    page, err = await _navigate_note(note_id, xsec_token, borrow=True)
    if err:
        return err

    try:
        await _rand_sleep(2)
        selector = f"#comment-{comment_id}"
        comment_el = None
        for _i in range(30):
            comment_el = await page.query_selector(selector)
            if comment_el:
                break
            if _i % 3 == 2:
                await _expand_replies(page, rounds=1)  # 楼中楼默认折叠，展开后才能定位
                comment_el = await page.query_selector(selector)
                if comment_el:
                    break
            await _wheel_by(page, (await page.evaluate("innerHeight")) * 0.8)
            await _rand_sleep(0.8)

        if not comment_el:
            return f"找不到评论 {comment_id}"

        # 只有自己的评论才带 .delete-dropdown（"···"菜单），别人的没有
        more_btn = await comment_el.query_selector(".comment-menu .delete-dropdown")
        if not more_btn:
            return "删除失败：这条评论没有删除入口（不是自己发的评论）"

        preview = ""
        try:
            preview = (await comment_el.evaluate(
                "el => (el.querySelector('.note-text')?.innerText || '').slice(0, 60)")).strip()
        except Exception:
            pass

        await _wheel_into_view(more_btn)
        await _rand_sleep(0.5)
        await _human_click(page, element=more_btn)
        await _rand_sleep(0.8)

        # 菜单挂在 body 下，取可见的"删除评论"项
        item = None
        for _ in range(8):
            for cand in await page.query_selector_all(".dropdown-container.comment-delete-dropdown .menu-item"):
                try:
                    if not await cand.is_visible():
                        continue
                    if "删除" in ((await cand.inner_text()) or ""):
                        item = cand
                        break
                except Exception:
                    continue
            if item:
                break
            await asyncio.sleep(0.4)
        if not item:
            return "删除失败：点开了菜单但没找到「删除评论」项"

        await _human_click(page, element=item)
        await _rand_sleep(1.0)

        # 若弹出二次确认，点确认（没有就跳过）。不猜弹窗 class：找文字恰为确认类、可见、且不在评论区/下拉菜单里的叶子元素
        for _ in range(6):
            _h = await page.evaluate_handle("""() => {
                const ok = new Set(['确认', '确定', '确认删除', '删除']);
                const vis = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
                for (const el of document.querySelectorAll('button, div, span, a')) {
                    if (el.children.length > 0) continue;
                    if (!ok.has((el.textContent || '').trim())) continue;
                    if (el.closest('.comment-item, .comment-delete-dropdown, .note-text')) continue;
                    if (!vis(el)) continue;
                    return el.closest('button') || el;
                }
                return null;
            }""")
            confirm = _h.as_element()
            if confirm:
                print("[delete_comment] 发现确认弹窗，点确认", file=sys.stderr, flush=True)
                await _human_click(page, element=confirm)
                await _rand_sleep(1.0)
                break
            await asyncio.sleep(0.5)

        # 校验：评论节点应已消失
        gone = False
        for _ in range(8):
            if not await page.query_selector(selector):
                gone = True
                break
            await asyncio.sleep(0.6)
        if not gone:
            return "删除可能未成功：评论仍在页面上，请刷新确认"

        _RateLimit.record('delete')
        try:
            _record_comment('deleted', note_id, comment_id, preview)
        except Exception:
            pass
        await _dwell(page, _random.uniform(3, 7))  # 删完别秒关：真人会看一眼结果再走
        return f"✅ 已删除评论 {comment_id}：{preview}"

    except Exception as e:
        return f"删除评论失败：{e}"
    finally:
        await asyncio.sleep(_random.uniform(0.5, 1.2))
        await _release_note_page(page)


def _make_text_image(title: str, content: str, output_path: str) -> None:
    """用 Pillow 生成小红书风格文字图片（1080x1440）。"""
    from PIL import Image, ImageDraw, ImageFont
    import random, textwrap

    FONT_PATH = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    FONT_BOLD = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"

    PALETTES = [
        ("#FF6B9D", "#FFF0F6"),  # 粉红
        ("#6B5CE7", "#F3F0FF"),  # 紫
        ("#0AC18E", "#F0FFF9"),  # 青绿
        ("#FF9F43", "#FFF7EC"),  # 橙
        ("#3D5A80", "#EEF2FF"),  # 蓝
    ]
    accent, bg = random.choice(PALETTES)

    W, H = 1080, 1440
    img = Image.new("RGB", (W, H), color=bg)
    draw = ImageDraw.Draw(img)

    # 顶部色块装饰
    draw.rectangle([0, 0, W, 180], fill=accent)

    # 字体
    try:
        font_title = ImageFont.truetype(FONT_BOLD if os.path.exists(FONT_BOLD) else FONT_PATH, 80)
        font_body  = ImageFont.truetype(FONT_PATH, 52)
        font_deco  = ImageFont.truetype(FONT_PATH, 36)
    except Exception:
        font_title = font_body = font_deco = ImageFont.load_default()

    # 标题（色块上白字）
    draw.text((W // 2, 90), title[:18], font=font_title, fill="white", anchor="mm")

    # 正文（换行，最多 14 行）
    chars_per_line = 16
    lines = []
    for para in content.split("\n"):
        wrapped = textwrap.wrap(para, width=chars_per_line) or [""]
        lines.extend(wrapped)
    lines = lines[:14]

    y = 280
    line_h = 80
    for line in lines:
        draw.text((100, y), line, font=font_body, fill="#333333")
        y += line_h

    # 底部装饰线
    draw.rectangle([80, H - 120, W - 80, H - 116], fill=accent)
    draw.text((W // 2, H - 80), "小红书", font=font_deco, fill=accent, anchor="mm")

    img.save(output_path, "JPEG", quality=95)


async def _pub_click(page, selector: str, text: str = "", timeout: float = 10.0) -> bool:
    """创作者页点击：页面里常有隐藏的重复节点（在屏幕外 -9999 处）和叠在一起的重复节点，
    所以只挑真正落在视口内的那一份，用真实鼠标坐标点，鼠标天然点到最上层。"""
    t0 = asyncio.get_event_loop().time()
    while asyncio.get_event_loop().time() - t0 < timeout:
        pos = await page.evaluate("""([sel, txt]) => {
            for (const e of document.querySelectorAll(sel)) {
                if (txt && (e.innerText || '').trim() !== txt) continue;
                const r = e.getBoundingClientRect();
                if (r.width > 0 && r.height > 0 && r.left >= 0 && r.top >= 0 && r.top < innerHeight && r.left < innerWidth)
                    return [r.left + r.width / 2, r.top + r.height / 2];
            }
            return null;
        }""", [selector, text])
        if pos:
            await _human_click(page, x=pos[0], y=pos[1])
            return True
        # 视口内没有：可能在折叠线下面（窗口矮）。找一个在页面里、横向在屏幕内、位置在下方的节点，
        # 交给 _human_click(element=…)，它会先用真滚轮把元素滚进视口再点。
        if asyncio.get_event_loop().time() - t0 > 2.0:
            h = await page.evaluate_handle("""([sel, txt]) => {
                for (const e of document.querySelectorAll(sel)) {
                    if (txt && (e.innerText || '').trim() !== txt) continue;
                    const r = e.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0 && r.left >= 0 && r.left < innerWidth && r.top >= innerHeight) return e;
                }
                return null;
            }""", [selector, text])
            el = h.as_element()
            if el:
                await _human_click(page, element=el)
                return True
        await asyncio.sleep(0.5)
    return False


async def _upload_files_human(page, paths) -> bool:
    """像真人那样上传：点"上传图片"按钮（页面会看到真实的按钮点击→文件选择→change），而不是直接往隐藏的 input 里塞文件。
    文件选择框由调试协议接管（不会真的弹系统对话框）。失败返回 False，调用方退回 set_input_files。"""
    try:
        async with page.expect_file_chooser(timeout=8000) as fc:
            ok = await _pub_click(page, 'button', '上传图片', timeout=6)
            if not ok:
                raise RuntimeError("没找到上传图片按钮")
        chooser = await fc.value
        await chooser.set_files(paths)
        return True
    except Exception as e:
        print(f"[publish] 点上传按钮失败，退回直接设置文件: {str(e)[:80]}", file=sys.stderr, flush=True)
        return False


async def _fill_and_publish(page, title: str, content: str, tags: list,
                            text_card_mode: bool = False, draft: bool = False) -> str:
    """填写标题、正文、标签，然后点发布。供两种模式复用。"""
    await _rand_sleep(1.0)

    # ── 填标题 ───────────────────────────────────────────────
    title_el = (
        await page.query_selector("input[placeholder='填写标题会有更多赞哦']") or
        await page.query_selector("div.d-input input") or
        await page.query_selector("input.d-text")
    )
    if title_el:
        await _human_click(page, element=title_el)
        await _rand_sleep(0.3)
        await _human_type(page, title[:20])
    await _rand_sleep(0.4)

    # ── 填正文 ───────────────────────────────────────────────
    if text_card_mode:
        # text_card 模式：正文框是 tiptap
        # 发布编辑页的 tiptap 可能残留卡片文字，先全选清空再写正文
        editor = await page.query_selector("div.tiptap.ProseMirror")
        if editor:
            await _human_click(page, element=editor)
            await page.keyboard.press("Control+a")
            await _rand_sleep(0.2)
            await page.keyboard.press("Delete")
            await _rand_sleep(0.3)
            if content:
                await _human_type(page, content)
    else:
        # upload / pillow 模式：现在发布页正文也是 tiptap（ql-editor 已不存在，留作旧版兜底）
        editor = (await page.query_selector("div.tiptap.ProseMirror") or
                  await page.query_selector("div.ql-editor"))
        if editor and content:
            await _human_click(page, element=editor)
            await _rand_sleep(0.3)
            await _human_type(page, content)
    await _rand_sleep(0.5)

    # ── 添加话题标签 ─────────────────────────────────────────
    if tags and editor:
        await _human_click(page, element=editor)
        await page.keyboard.press("Control+End")
        await _rand_sleep(0.3)
        for tag in tags:
            await _human_type(page, f" #{tag}")
            await _rand_sleep(0.6)
            sug = await page.query_selector(
                f'#creator-editor-topic-container .item:has-text("{tag}")'
            )
            if sug:
                await _human_click(page, element=sug)
            else:
                await page.keyboard.press("Space")
            await _rand_sleep(0.4)

    await _rand_sleep(4.5)  # 真人实录：最后检查一遍再点发布，点前约 14s 没有操作；这里取 2.7–6.3s（可适当加快）

    if draft:  # 只填好不发布：小红书编辑页会自动存草稿（实测），这里停几秒等自动保存，不点任何按钮
        await _rand_sleep(5)
        return "📝 内容已填好，没有点发布（小红书会自动存进草稿箱）"

    # ── 点发布（xhs-publish-btn Web Component，closed shadow DOM）──
    # 用调试协议穿透 closed shadow 取"发布"按钮的屏幕坐标（不往页面注入任何代码），再用真实鼠标点
    # 按钮类名：button.ce-btn.bg-red（红色的"发布"）
    _pos = await _pierce_center(page, 'xhs-publish-btn', ['button.ce-btn.bg-red', 'button.bg-red'])
    if _pos:
        await _human_click(page, x=_pos[0], y=_pos[1])
        clicked = "clicked: mouse"
    else:
        print("[publish] 穿透 closed shadow 没找到发布按钮（不再用 JS 点击兜底）", file=sys.stderr, flush=True)
        return "找不到发布按钮（xhs-publish-btn 穿透失败），没有点发布"

    # 轮询最多 20 秒：跳到成功页/管理页，或页面出现"发布成功"，才算成功
    for _ in range(20):
        await asyncio.sleep(1)
        result_url = page.url
        if any(kw in result_url for kw in ("success", "manage", "note-manager")):
            return "✅ 发布成功！"
        try:
            if await page.locator('text=/发布成功/').count():
                return "✅ 发布成功！"
        except Exception:
            pass
    return f"⚠️ 已点击发布，但 20 秒内没看到成功标志（当前 {page.url}），请到小红书确认"


@mcp.tool()
async def delete_note(note: str) -> str:
    """删除指定笔记。note 传 get_my_notes 返回的链接或其中的笔记 id。

    示例: delete_note(note="笔记链接或 id")  # 链接/id 来自 get_my_notes

    Args:
        note: 笔记链接（带 xsec_token 最稳）或 24 位 note_id；只给 id 时 token 自动从缓存补
    """
    note_id, _ = _note_id_token(note)
    login_status = await ensure_browser()
    if not login_status:
        return "请先登录小红书账号"
    if not browser_context:
        return "浏览器上下文未初始化"
    page = await _open_publish_page()   # 12-13：点左边栏"发布"进创作者中心（新标签页），再点"笔记管理"

    try:
        await _creator_nav_note_manager(page, "https://creator.xiaohongshu.com/creator/notemanage")
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        await _rand_sleep(2)

        # 卡片上已经没有带 note_id 的链接，id 只在卡片的 data-impression 属性里：
        # 找"最小的、既含该 id 又含删除按钮"的祖先，取它里面删除按钮的坐标
        card_el = None
        for _ in range(3):
            _h = await page.evaluate_handle("""(nid) => {
                for (const del of document.querySelectorAll('.note-card__action-btn--del')) {
                    let el = del;
                    for (let i = 0; i < 10 && el; i++, el = el.parentElement) {
                        // 爬到装着多张卡片的容器就停，否则容器必然含 id，会误选别的卡片的按钮
                        if (el.querySelectorAll('.note-card__action-btn--del').length > 1) break;
                        if (el.outerHTML.includes(nid)) return el;
                    }
                }
                return null;
            }""", note_id)
            card_el = _h.as_element()
            if card_el:
                break
            await _rand_sleep(1.5)
        if not card_el:
            return f"找不到笔记 ID {note_id} 对应的卡片，请确认 ID 是否正确"

        # 用真滚轮把卡片滚进视口（原来是页面里 JS scrollIntoView，现在不再有程序化滚动），再读坐标
        await _wheel_into_view(card_el)
        await _rand_sleep(0.5)
        _box = await card_el.bounding_box()
        _del_el = await card_el.query_selector('.note-card__action-btn--del')
        _dbox = await _del_el.bounding_box() if _del_el else None
        if not _box or not _dbox:
            return "找到卡片但读不到删除按钮坐标（可能不在视口内），未执行删除"
        target = {'card': [_box['x'] + _box['width'] / 2, _box['y'] + _box['height'] / 2],
                  'del': [_dbox['x'] + _dbox['width'] / 2, _dbox['y'] + _dbox['height'] / 2]}

        # 鼠标移到卡片上（让操作按钮出现）→ 再移到删除按钮点击
        await _human_move(page, target['card'][0], target['card'][1])
        await _rand_sleep(0.8)
        await _human_click(page, x=target['del'][0], y=target['del'][1])
        await _rand_sleep(1)

        # 点确认弹窗（只点视口内可见的那个）
        confirmed = None
        for _txt in ('确定', '删除', '确认'):
            if await _pub_click(page, 'button', _txt, timeout=2):
                confirmed = _txt
                break

        if not confirmed:
            return "删除按钮已点击，但未找到确认弹窗，请手动确认"

        await _rand_sleep(2)
        return f"✅ 笔记 {note_id} 已删除"

    except Exception as e:
        return f"删除失败：{e}"
    finally:
        await page.close()


async def _open_publish_page():
    """像真人一样进创作平台：在小红书主站点左侧栏「发布」（a.link-wrapper，target=_blank，
    href=creator.xiaohongshu.com/publish/publish?source=official），创作服务平台在【新标签页】打开。
    找不到链接/没开出新标签时，退回新开页面直接访问同一个带 source=official 的网址。"""
    _pub_url = "https://creator.xiaohongshu.com/publish/publish?source=official"
    mp = main_page
    try:
        if mp is not None and not mp.is_closed():
            if "www.xiaohongshu.com" not in (mp.url or ""):
                await mp.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=30000)
                await _rand_sleep(2.5)
            for attempt in range(2):
                link = None
                for el in await mp.query_selector_all('a.link-wrapper[href*="creator.xiaohongshu.com/publish/publish"]'):
                    try:
                        if await el.is_visible():
                            link = el
                            break
                    except Exception:
                        continue
                if link is not None:
                    try:
                        async with mp.context.expect_page(timeout=10000) as pi:
                            await _human_click(mp, element=link)
                        newp = await pi.value
                    except Exception:
                        # 12-13：刚解锁时第一下点击可能只是把窗口激活了（被吃掉），再点一次
                        print("[publish] 点'发布'没开出新标签页，再点一次", file=sys.stderr, flush=True)
                        await _rand_sleep(1.2)
                        continue
                    newp.set_default_timeout(30000)
                    try:
                        await newp.wait_for_load_state("domcontentloaded", timeout=40000)
                    except Exception:
                        pass
                    if XHS_XINPUT:   # 12-13：新标签页也走系统级鼠标
                        try:
                            await newp.bring_to_front()
                            await _rand_sleep(1.5)
                            await _x_prepare(newp)
                        except Exception:
                            pass
                    return newp
                if attempt == 0:  # 可能被笔记弹层盖住：真人按 Esc 退出
                    await mp.keyboard.press("Escape")
                    await _rand_sleep(1)
    except Exception as e:
        print(f"[publish] 侧边栏点发布失败，退回直接打开: {str(e)[:100]}", file=sys.stderr, flush=True)
    page = await browser_context.new_page()
    await page.goto(_pub_url, wait_until="domcontentloaded", timeout=60000)
    return page


async def _creator_nav_note_manager(page, fallback_url: str):
    """12-13：在创作者中心里像真人一样点左侧"笔记管理"进去；点不到才在同一个标签页里直接打开网址。"""
    try:
        await _rand_sleep(_random.uniform(1.5, 3.0))
        loc = None
        for cand in (page.locator('a[href*="note-manager"], a[href*="notemanage"]'), page.get_by_text("笔记管理", exact=True)):
            try:
                n = await cand.count()
                for i in range(min(n, 6)):
                    if await cand.nth(i).is_visible():
                        loc = cand.nth(i)
                        break
            except Exception:
                continue
            if loc is not None:
                break
        if loc is not None:
            await _human_click(page, element=await loc.element_handle())
            for _ in range(30):
                await asyncio.sleep(0.5)
                if 'note-manager' in (page.url or '') or 'notemanage' in (page.url or ''):
                    print("[creator] 点'笔记管理'进去", file=sys.stderr, flush=True)
                    return True
    except Exception as e:
        print(f"[creator] 点'笔记管理'失败：{e}", file=sys.stderr, flush=True)
    await page.goto(fallback_url, wait_until="domcontentloaded", timeout=30000)
    print("[creator] 直接打开笔记管理网址", file=sys.stderr, flush=True)
    return False


@mcp.tool()
async def publish_note(
    title: str,
    content: str,
    image_paths: list = [],
    tags: list = [],
    mode: str = "auto",
    card_text: str = "",
    draft: bool = False,
) -> str:
    """发布小红书图文笔记。draft=True 时只填好内容并点「暂存离开」存草稿，不发布。

    Args:
        title: 笔记标题（最多20字）
        content: 正文内容（纯文字，不支持 Markdown）
        image_paths: 本地图片路径列表（jpg/png/webp）
        tags: 话题标签列表（不含#号，如 ["日常", "分享"]）
        mode: 配图模式：
              "text_card" - 用小红书内置文字配图功能（推荐，零依赖）
              "upload"    - 上传本地图片（需要提供 image_paths）
              "pillow"    - 本地生成纯色文字图片后上传
              "auto"      - 有 image_paths 用 upload，否则用 text_card
        card_text: text_card 模式下卡片显示的文字（留空则自动用标题+正文前100字）
    """
    login_status = await ensure_browser()
    if not login_status:
        return "请先登录小红书账号"
    if not browser_context:
        return "浏览器上下文未初始化"

    # 决定实际模式
    valid_paths = [p for p in image_paths if os.path.exists(p)]
    if mode == "auto":
        mode = "upload" if valid_paths else "text_card"

    temp_img = None
    page = None

    try:
        page = await _open_publish_page()
        try:
            await page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        await _rand_sleep(4)  # 真人实录：进创作平台后先看了约 12s 才点第一下；取 2.4–5.6s

        if "login" in page.url or "passport" in page.url:
            return "Session 已过期，需要重新登录"

        try:
            await page.wait_for_selector("div.upload-content", timeout=20000)
        except Exception:
            return f"创作者页面未正确加载（URL：{page.url}）"

        # ── 点"上传图文"标签（JS click，避免视口外问题）──────────
        if not await _pub_click(page, 'div.creator-tab', '上传图文'):
            return "找不到\"上传图文\"标签"
        await _rand_sleep(1.5)

        # ════════════════════════════════════════════════════════
        # 模式 A：小红书文字配图
        # ════════════════════════════════════════════════════════
        if mode == "text_card":
            # 点"文字配图"按钮
            if not await _pub_click(page, 'button.text2image-button'):
                return "找不到文字配图按钮"
            await _rand_sleep(2)

            # 等待 TipTap 编辑器出现
            try:
                await page.wait_for_selector("div.tiptap.ProseMirror", timeout=10000)
            except Exception:
                return "文字配图编辑器未出现"

            # 输入卡片文字（只放标题，正文另外写）
            text = card_text or title
            editor = await page.query_selector("div.tiptap.ProseMirror")
            await _human_click(page, element=editor)
            await _rand_sleep(0.3)
            await _human_type(page, text)
            await _rand_sleep(0.8)

            # 点"生成图片"
            if not (await _pub_click(page, 'div.edit-text-button', timeout=4)
                    or await _pub_click(page, 'button,div,span', '生成图片', timeout=6)):
                _near = await page.evaluate("() => [...document.querySelectorAll('button,div,span')].filter(e => e.children.length === 0 && /生成|图片|下一步/.test(e.innerText || '')).map(e => e.tagName.toLowerCase() + '.' + (e.className || '') + ':' + e.innerText.trim().slice(0, 12)).slice(0, 15)")
                return f"找不到生成图片按钮（页面相关元素：{_near}）"
            await _rand_sleep(2)

            # 循环点"下一步"，直到标题输入框出现（发布编辑页）
            # 流程：生成图片 → 预览图片页 → 下一步 → 发布编辑页
            for attempt in range(4):
                # 等"下一步"按钮出现（最多10秒）
                next_btn_found = False
                for _ in range(10):
                    has_next = await page.evaluate("""() => {
                        for (const btn of document.querySelectorAll('button'))
                            if (btn.innerText?.trim() === '下一步') return true;
                        return false;
                    }""")
                    if has_next:
                        next_btn_found = True
                        break
                    # 检查是否已经有标题输入框（说明已到发布页）
                    title_check = await page.query_selector(
                        "input[placeholder='填写标题会有更多赞哦']"
                    )
                    if title_check:
                        break
                    await _rand_sleep(1)

                # 有标题框就停
                title_check = await page.query_selector(
                    "input[placeholder='填写标题会有更多赞哦']"
                )
                if title_check:
                    break

                if not next_btn_found:
                    if attempt == 0:
                        return "生成图片超时，未出现下一步按钮"
                    break

                # 点下一步
                await _pub_click(page, 'button', '下一步', timeout=3)
                await _rand_sleep(2.5)

        # ════════════════════════════════════════════════════════
        # 模式 B：上传本地图片
        # ════════════════════════════════════════════════════════
        elif mode == "upload":
            if not valid_paths:
                return "upload 模式需要提供有效的 image_paths"

            if not await _upload_files_human(page, valid_paths):
                upload_input = await page.query_selector(".upload-input")
                if not upload_input:
                    return "找不到上传输入框（.upload-input）"
                await upload_input.set_input_files(valid_paths)

            # 等待上传完成（最多60秒）
            t0 = asyncio.get_event_loop().time()
            while asyncio.get_event_loop().time() - t0 < 60:
                previews = await page.query_selector_all(".img-preview-area .pr")
                if len(previews) >= len(valid_paths):
                    break
                await _rand_sleep(0.5)
            await _rand_sleep(2)

        # ════════════════════════════════════════════════════════
        # 模式 C：Pillow 本地生成后上传
        # ════════════════════════════════════════════════════════
        elif mode == "pillow":
            temp_img = f"/tmp/xhs_auto_{int(asyncio.get_event_loop().time())}.jpg"
            try:
                _make_text_image(title, content, temp_img)
            except Exception as e:
                return f"Pillow 生成图片失败：{e}"

            if not await _upload_files_human(page, [temp_img]):
                upload_input = await page.query_selector(".upload-input")
                if not upload_input:
                    return "找不到上传输入框"
                await upload_input.set_input_files([temp_img])

            t0 = asyncio.get_event_loop().time()
            while asyncio.get_event_loop().time() - t0 < 30:
                previews = await page.query_selector_all(".img-preview-area .pr")
                if len(previews) >= 1:
                    break
                await _rand_sleep(0.5)
            await _rand_sleep(2)

        else:
            return f"未知 mode：{mode}，可选 text_card / upload / pillow / auto"

        # ── 填标题正文标签，点发布 ────────────────────────────────
        return await _fill_and_publish(page, title, content, tags,
                                       text_card_mode=(mode == "text_card"), draft=draft)

    except Exception as e:
        return f"发布失败：{e}"
    finally:
        await _rand_sleep(2)
        if page is not None:
            await page.close()
        if temp_img and os.path.exists(temp_img):
            try:
                os.remove(temp_img)
            except Exception:
                pass


# ══════════════════════════════════════════════════════════════
# 私信（网页版 /chat）
# 读：监听页面自己发的 /api/im/web/v3/chats 和 /api/im/web/messages/history 响应，不另外调接口
# 写：点会话 → 点输入框 → 真人节奏打字 → 点发送。只能给已有会话发，不主动私信陌生人
# 本地只记"我发过什么"（dm_history），对方的消息不落盘，要看就拉
# ══════════════════════════════════════════════════════════════

_RateLimit._limits['dm'] = {'min_interval': 30, 'max_per_hour': 20}


def _init_dm_db():
    try:
        conn = sqlite3.connect(ACTIONS_DB)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dm_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_user_id TEXT NOT NULL,
                user_name TEXT DEFAULT '',
                content TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dm_user ON dm_history(chat_user_id, created_at)")
        conn.commit()
        conn.close()
    except Exception:
        pass

_init_dm_db()


def _record_dm(chat_user_id: str, user_name: str, content: str):
    try:
        conn = sqlite3.connect(ACTIONS_DB)
        conn.execute("INSERT INTO dm_history (chat_user_id, user_name, content, created_at) VALUES (?,?,?,?)",
                     (chat_user_id, user_name, content, datetime.now().isoformat(timespec='seconds')))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[dm_history] 写入失败 {chat_user_id}: {e}", file=sys.stderr, flush=True)


def _get_dm_history(chat_user_id: str = '', limit: int = 20) -> list:
    try:
        conn = sqlite3.connect(ACTIONS_DB)
        conn.row_factory = sqlite3.Row
        q, params = "SELECT chat_user_id, user_name, content, created_at FROM dm_history WHERE 1=1", []
        if chat_user_id:
            q += " AND chat_user_id = ?"
            params.append(chat_user_id)
        q += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(q, params).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _dm_text(msg: dict) -> str:
    """把一条私信的套娃 JSON 拆成可读文字。front_chain 是页面自己用的摘要，兜底用。"""
    raw = msg.get('content') or ''
    try:
        o = json.loads(raw)
    except Exception:
        return str(raw)[:200]
    ct = o.get('content_type')
    inner = o.get('content') or ''
    if ct == 1:  # 文字
        return inner
    if ct == 4:  # 系统提示（如"互相关注"）
        try:
            return '（系统）' + (json.loads(inner).get('content') or o.get('front_chain') or '')
        except Exception:
            return '（系统）' + (o.get('front_chain') or '')
    # 图片 / 笔记卡片 / 其他
    try:
        card = json.loads(inner) if isinstance(inner, str) and inner.startswith('{') else {}
    except Exception:
        card = {}
    if card.get('title') and card.get('link'):
        _m = re.search(r'/(?:explore|discovery/item|item)/([0-9a-f]{24})', str(card.get('link')))
        _link = str(card.get('link'))
        _id = f"（note_id: {_m.group(1)}）" if _m else ""
        # 分享卡片的 link 是 App 协议（xhsdiscover://item/...），带 xsec_token；转成网页链接，可直接传给 get_note_content
        _tok = re.search(r'xsec_token=([^&]+)', _link)
        if _m:
            _dm_shared_remember(_m.group(1), card.get('title'))
        if _m and _tok:
            _remember_note_token(_m.group(1), _tok.group(1), 'app_share')  # 缓存，之后即使只传 note_id 链接也能补 token
            _link = f"https://www.xiaohongshu.com/explore/{_m.group(1)}?xsec_token={_tok.group(1)}&xsec_source=app_share"
        return f"[分享笔记] {card.get('title')} {_id}\n    链接: {_link}"
    return o.get('front_chain') or '[非文字消息]'


def _dm_time(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime('%m-%d %H:%M')
    except Exception:
        return ''


_LAST_CHATS = {"t": 0.0, "chats": [], "my_id": ""}


async def _enter_chat(page):
    """停在站内普通页面 → 点侧栏"消息"进私信页，同时收集会话列表接口的响应。
    返回 (chats, my_id)：chats 是会话 dict 列表。必须在 _notif_page_lock 里调用。
    12-14：已经在私信页、会话列表也在、10 分钟内拿过会话列表 → 不退出去重进，直接用上次的列表。"""
    try:
        if '/chat' in (page.url or '') and _LAST_CHATS["chats"] and _time.time() - _LAST_CHATS["t"] < 600 \
                and await page.query_selector('.xhs-im-conv-item'):
            print("[nav] 已在私信页，不重进", file=sys.stderr, flush=True)
            await asyncio.sleep(_random.uniform(0.6, 1.5))
            return list(_LAST_CHATS["chats"]), _LAST_CHATS["my_id"]
    except Exception:
        pass
    chats, seen = [], set()
    my_id = ''

    async def on_resp(r):
        if '/api/im/web/v3/chats?' in r.url:
            try:
                d = (await r.json()).get('data', {})
                for c in d.get('chats', []) or []:
                    if c.get('chat_user_id') not in seen:
                        seen.add(c.get('chat_user_id'))
                        chats.append(c)
            except Exception:
                pass

    page.on('response', on_resp)
    try:
        if re.search(r'/explore/[0-9a-f]{20,}', page.url or ''):  # 停在笔记弹窗上：先 Esc 关掉
            try:
                await page.keyboard.press('Escape')
                await asyncio.sleep(_random.uniform(1.0, 2.0))
            except Exception:
                pass
        if 'xiaohongshu.com' not in page.url or '/chat' in page.url or '/notification' in page.url or re.search(r'/explore/[0-9a-f]{20,}', page.url or ''):
            await _go_home(page)
        else:
            await asyncio.sleep(_random.uniform(1, 3))
        entered = False
        try:
            loc = page.locator('a.link-wrapper[href^="/chat"]').first
            if await loc.count() and await loc.is_visible():
                await _human_click(page, await loc.element_handle())
                await page.wait_for_url("**/chat**", timeout=8000)
                entered = True
        except Exception:
            pass
        if not entered:
            await page.goto("https://www.xiaohongshu.com/chat", timeout=30000)
        await page.wait_for_selector('.xhs-im-conv-item', timeout=15000)
        await asyncio.sleep(_random.uniform(2.5, 4))  # 等分页的会话列表请求回来
    finally:
        page.remove_listener('response', on_resp)
    if chats:
        my_id = chats[0].get('user_id', '')
        _LAST_CHATS.update(t=_time.time(), chats=list(chats), my_id=my_id)
    return chats, my_id


def _dm_norm(t: str) -> str:
    """昵称比对用：NFC 规范化并去掉 emoji 变体选择符/零宽连接符，避免带 emoji 的昵称对不上。"""
    import unicodedata
    t = unicodedata.normalize('NFC', t or '')
    return t.replace('\ufe0f', '').replace('\ufe0e', '').replace('\u200d', '').strip()


def _dm_pick(chats: list, user: str):
    """按昵称或 chat_user_id 找会话。返回 (chat, err)。昵称先精确、再唯一子串。"""
    user = (user or '').strip()
    if not user:
        return None, "请指定对方昵称或 chat_user_id"
    def nm(c): return (c.get('info') or {}).get('user_name') or (c.get('info') or {}).get('nickname') or ''
    for c in chats:
        if c.get('chat_user_id') == user:
            return c, None
    exact = [c for c in chats if nm(c) == user or _dm_norm(nm(c)) == _dm_norm(user)]
    if len(exact) == 1:
        return exact[0], None
    cand = exact or [c for c in chats if _dm_norm(user).lower() in _dm_norm(nm(c)).lower()]
    if len(cand) == 1:
        return cand[0], None
    if not cand:
        return None, f"会话列表里找不到「{user}」。私信工具只能操作已有会话（不主动私信陌生人）。"
    return None, "匹配到多个会话，请用 chat_user_id 指定：\n" + "\n".join(f"  · {nm(c)}  {c.get('chat_user_id')}" for c in cand)


async def _dm_open_conversation(page, name: str) -> bool:
    """在左侧会话列表里点中指定昵称的那一项（真鼠标；滚动也走真滚轮，不再用 JS scrollIntoView）。"""
    target = None
    for it in await page.query_selector_all('.xhs-im-conv-item'):
        try:
            nm = await it.evaluate("e => (e.querySelector('.xhs-im-conv-item__name')?.innerText || '').trim()")
        except Exception:
            continue
        if nm == name or _dm_norm(nm) == _dm_norm(name):
            target = it
            break
    if target is None:
        return False
    await _human_click(page, element=target)  # 内含 _wheel_into_view（真滚轮）+ 拟人鼠标轨迹
    return True


@mcp.tool()
async def get_chats(limit: int = 20) -> str:
    """查看私信会话列表（对方昵称、最后一条消息、时间）。只看列表，不会点开会话，所以不会把任何消息标成已读。
    网页版私信只能操作已有会话。

    示例: get_chats(limit=10)  # 先看列表拿 chat_user_id，再用 read_chat

    Args:
        limit: 最多返回多少个会话，默认 20（按最近消息时间排序）
    """
    _rg = _read_gate()
    if _rg:
        return _rg
    _b = _RateLimit.breaker_message()
    if _b:
        return _b
    if not await ensure_browser():
        return "请先登录小红书账号"
    global notifications_page
    try:
        async with _notif_page_lock:
            if not main_page or main_page.is_closed():
                return "浏览器初始化失败，请重试"  # 主标签页不在
            try:
                chats, _ = await _enter_chat(main_page)
            finally:
                await _watch_leave_notifications(main_page)
    except _RiskBlocked:
        raise
    except Exception as e:
        return f"打开私信页失败：{e}"
    if not chats:
        return "没有读到会话列表（页面可能没加载出来，稍后再试）"
    chats.sort(key=lambda c: c.get('last_msg_time') or 0, reverse=True)
    lines = [f"私信会话（共 {len(chats)} 个，显示 {min(limit, len(chats))} 个）：", ""]
    for c in chats[:limit]:
        info = c.get('info') or {}
        name = info.get('user_name') or info.get('nickname') or '?'
        flag = '' if info.get('is_friend') else '（非好友）'
        lines.append(f"· {name}{flag}  [{_dm_time(c.get('last_msg_time'))}]  {(c.get('last_msg_content') or '')[:50]}")
        lines.append(f"    chat_user_id: {c.get('chat_user_id')}")
    return "\n".join(lines)


@mcp.tool()
async def read_chat(user: str, limit: int = 20) -> str:
    """读和某人的私信聊天记录（最近 N 条，按时间正序）。
    ⚠️ 会点开会话，页面会自动把该会话标成已读，对方那边会显示"已读"。只想看有哪些会话用 get_chats。

    示例: read_chat(user="昵称或 chat_user_id", limit=5)

    Args:
        user: 对方昵称，或 get_chats 里给的 chat_user_id
        limit: 最多返回多少条，默认 20（单次最多 30 条，是页面一次加载的量）
    """
    _rg = _read_gate()
    if _rg:
        return _rg
    _b = _RateLimit.breaker_message()
    if _b:
        return _b
    if not await ensure_browser():
        return "请先登录小红书账号"
    global notifications_page
    try:
        async with _notif_page_lock:
            if not main_page or main_page.is_closed():
                return "浏览器初始化失败，请重试"  # 主标签页不在
            page = main_page
            try:
                # 12-14：要读的正是当前已打开的会话——再点一次不会重新加载聊天记录，只能退出去重进
                if user and '/chat' in (page.url or '') and user in (page.url or ''):
                    _LAST_CHATS["t"] = 0.0
                    await _go_home(page)
                chats, my_id = await _enter_chat(page)
                chat, err = _dm_pick(chats, user)
                if err:
                    return err
                if chat.get('chat_user_id') and chat['chat_user_id'] in (page.url or ''):
                    # 用昵称点名、而这个会话正开着：同上，退出去重进才会重新加载聊天记录
                    _LAST_CHATS["t"] = 0.0
                    await _go_home(page)
                    chats, my_id = await _enter_chat(page)
                    chat, err = _dm_pick(chats, user)
                    if err:
                        return err
                info = chat.get('info') or {}
                name = info.get('user_name') or info.get('nickname') or ''
                global _DM_CURRENT_CHAT
                _DM_CURRENT_CHAT = name
                cap = {}
                hist = []

                async def on_resp(r):
                    if '/api/im/web/messages/history' in r.url:
                        try:
                            cap['d'] = await r.json()
                            hist.append(cap['d'])
                        except Exception:
                            pass
                page.on('response', on_resp)
                try:
                    await asyncio.sleep(_random.uniform(0.8, 2))
                    if not await _dm_open_conversation(page, name):
                        return f"会话列表里没点到「{name}」"
                    for _ in range(20):
                        if cap.get('d'):
                            break
                        await asyncio.sleep(0.5)
                finally:
                    page.remove_listener('response', on_resp)
                await asyncio.sleep(_random.uniform(2, 3.5))  # 多等一会，把页面补发的几次 history 请求都收齐
                await _dwell(page, _random.uniform(3, 10))    # 12-13（审查第 16 条）：看一会儿聊天内容再走，不要一打开就离开
            finally:
                # 12-14：读完停在私信里（接着要点对方分享的帖子就直接点，不用退出去再进来）。
                # 只有看门狗开着时才回首页——它要常驻标签页停在普通页面。
                if XHS_WATCH_ON:
                    await _watch_leave_notifications(page)
    except _RiskBlocked:
        raise
    except Exception as e:
        return f"读取私信失败：{e}"
    _seen, msgs = set(), []
    for _d in hist:  # 合并所有 history 响应，按 uuid/id/时间去重
        for _m in ((_d.get('data') or {}).get('out_message_list') or []):
            _k = _m.get('id') or _m.get('uuid') or (_m.get('created_at'), _m.get('sender_id'))
            if _k not in _seen:
                _seen.add(_k)
                msgs.append(_m)
    if not msgs:
        return f"和「{name}」的会话里没有读到消息"
    msgs.sort(key=lambda m: m.get('created_at') or 0)
    msgs = msgs[-limit:]
    out = [f"和「{name}」的私信（最近 {len(msgs)} 条，该会话已被标记为已读）：", ""]
    for m in msgs:
        who = '我' if m.get('sender_id') == my_id else name
        rv = ' (已撤回)' if m.get('revoked') else ''
        out.append(f"[{_dm_time(m.get('created_at'))}] {who}：{_dm_text(m)}{rv}")
    mine = _get_dm_history(chat.get('chat_user_id'), limit=3)
    if mine:
        out.append("\n（本地记录里我最近发给 TA 的：" + "；".join(f"{h['created_at'][5:16]}「{h['content'][:20]}」" for h in mine) + "）")
    return "\n".join(out)


@mcp.tool()
async def send_chat(user: str, content: str, force: bool = False) -> str:
    """给某人发私信。只能发给已有会话的人（不主动私信陌生人）。
    ⚠️ 会点开会话，该会话会被标成已读。发之前最好先 read_chat 看看上下文。
    10 分钟内给同一个人发过完全相同的内容会拦截，force=true 可强制。
    换行：content 里的 \\n 会按 Shift+Enter 打成换行。

    Args:
        user: 对方昵称，或 get_chats 里给的 chat_user_id
        content: 私信内容
        force: 重复内容拦截时强制发送
    """
    content = (content or '').strip('\n')
    if not content.strip():
        return "内容为空"
    _rl = _RateLimit.check('dm')
    if _rl:
        return _rl
    if not await ensure_browser():
        return "请先登录小红书账号"
    global notifications_page
    try:
        async with _notif_page_lock:
            if not main_page or main_page.is_closed():
                return "浏览器初始化失败，请重试"  # 主标签页不在
            page = main_page
            sent = False
            try:
                chats, my_id = await _enter_chat(page)
                chat, err = _dm_pick(chats, user)
                if err:
                    return err
                cid = chat.get('chat_user_id')
                info = chat.get('info') or {}
                name = info.get('user_name') or info.get('nickname') or ''
                if info.get('is_block'):
                    return f"你已拉黑「{name}」，未发送"

                # 重复拦截
                _prefix = ''
                _recent = [h for h in _get_dm_history(cid, limit=10)
                           if h['content'].strip() == content.strip()
                           and (datetime.now() - datetime.fromisoformat(h['created_at'])).total_seconds() < 600]
                if _recent:
                    if not force:
                        return f"⚠️ 10 分钟内已给「{name}」发过完全相同的内容（{_recent[0]['created_at']}），未发送。确实要再发请传 force=true。"
                    _prefix = "⚠️ 10 分钟内发过相同内容（force=true，本次仍已发送）\n"

                await asyncio.sleep(_random.uniform(0.8, 2))
                if not await _dm_open_conversation(page, name):
                    return f"会话列表里没点到「{name}」"
                await page.wait_for_selector('.xhs-im-input-bar-editor', timeout=10000)
                await _rand_sleep(_random.uniform(2, 4))  # 先"看一眼"聊天记录
                ed = await page.query_selector('.xhs-im-input-bar-editor')
                await _human_click(page, ed)
                await _rand_sleep(0.6)
                if (await page.evaluate("() => (document.querySelector('.xhs-im-input-bar-editor')?.innerText || '').trim()")):
                    await page.keyboard.press('Control+a')  # 清掉上次留下的草稿
                    await page.keyboard.press('Delete')
                    await asyncio.sleep(0.4)
                # 换行用 Shift+Enter，Enter 是发送
                parts = content.split('\n')
                for i, part in enumerate(parts):
                    if part:
                        await _human_type(page, part)
                    if i < len(parts) - 1:
                        await page.keyboard.press('Shift+Enter')
                        await asyncio.sleep(_random.uniform(0.3, 0.8))
                await asyncio.sleep(_random.uniform(0.8, 2))

                # ── 以下点了发送，出任何问题都不能再重发 ──
                before = await page.evaluate("() => document.querySelectorAll('.chat-item__bubble--me').length")
                # 私信是走 WebSocket 发的，被拒（如"禁止私信发言"）只在回包里说，页面上只剩一个红色感叹号 → 开个 CDP 会话收回包
                _ws_reasons, _cdp = [], None
                try:
                    _cdp = await browser_context.new_cdp_session(page)
                    await _cdp.send('Network.enable')

                    def _on_ws_frame(e):
                        try:
                            d = e['response']['payloadData']
                            if '"t":3' not in d:
                                return
                            import base64 as _b64
                            raw = _b64.b64decode(json.loads(d)['b']['a']['b'])
                            m = re.search(rb'"bizType":"[^"]*","content":"([^"]+)"', raw)
                            if m:
                                _ws_reasons.append(m.group(1).decode('utf-8', 'ignore'))
                        except Exception:
                            pass
                    _cdp.on('Network.webSocketFrameReceived', _on_ws_frame)
                except Exception:
                    _cdp = None
                await page.keyboard.press('Enter')  # 网页版私信没有发送按钮（action-btn 是表情），Enter 就是发送
                sent = True
                await _rand_sleep(3)
                if _cdp:
                    try:
                        await _cdp.detach()
                    except Exception:
                        pass
                _failed = await page.evaluate("() => !!document.querySelector('.chat-item__status-btn, .xhs-im-conv-item__status-icon')")
                if _failed or _ws_reasons:
                    _why = _ws_reasons[0].split('/')[0] if _ws_reasons else '页面把这条标成发送失败（红色感叹号）'
                    return (f"❌ 发送失败：{_why}。这条没有发出去，未写入本地记录。\n"
                            "页面上会留一条带红色感叹号的草稿气泡，不影响对方。请到小红书 App 查看账号的违规/限制详情。")
                risk = await _detect_risk(page)
                if risk:
                    _RateLimit.trip(risk)
                    _record_dm(cid, name, content)
                    return f"🛑 发送后检测到风控（{risk}），已熔断。私信可能没发出去，请到浏览器里确认。"
                left = await page.evaluate("() => (document.querySelector('.xhs-im-input-bar-editor')?.innerText || '').trim()")
                after = await page.evaluate("() => document.querySelectorAll('.chat-item__bubble--me').length")
                if left:
                    return f"{_prefix}⚠️ 点了发送但输入框里还有内容，可能没发出去（未自动重试，避免重复，也未写入本地记录）：{left[:40]}"
                _record_dm(cid, name, content)
                _RateLimit.record('dm')
                if after <= before:
                    return f"{_prefix}⚠️ 点了发送，输入框已清空，但聊天区没看到新气泡，请到浏览器确认。（已记入本地记录）"
                return f"{_prefix}✅ 已发送给「{name}」：{content}"
            except Exception as e:
                if sent:
                    return f"⚠️ 已点击发送，之后出错：{e}。可能已经发出，请先 read_chat 确认，不要直接重发。"
                raise
            finally:
                await _watch_leave_notifications(page)
    except _RiskBlocked:
        raise
    except Exception as e:
        return f"发送私信失败（未发送）：{e}"


@mcp.tool()
async def get_chat_history(user: str = "", limit: int = 20) -> str:
    """查看我通过 send_chat 发出去的私信的本地记录（只记我发的，不含对方的消息）。

    Args:
        user: 对方的 chat_user_id；留空查所有人
        limit: 最多返回条数
    """
    rows = _get_dm_history(user.strip(), limit=limit)
    if not rows:
        return "没有私信发送记录"
    return "\n".join(f"[{r['created_at']}] → {r['user_name'] or r['chat_user_id']}：{r['content'][:80]}" for r in rows)


if __name__ == "__main__":
    import sys
    transport = "stdio"
    host = "127.0.0.1"
    port = 8765
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg == "--http":
            transport = "streamable-http"
        elif arg.startswith("--port="):
            port = int(arg.split("=")[1])
        elif arg == "--port" and i + 1 < len(sys.argv):
            port = int(sys.argv[i + 1])
    if transport == "streamable-http":
        print(f"启动 HTTP 模式，监听 {host}:{port}/mcp")
        mcp.run(transport="streamable-http", host=host, port=port)
    else:
        mcp.run(transport="stdio")