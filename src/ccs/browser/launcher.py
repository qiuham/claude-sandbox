"""浏览器启动器：建持久化上下文、准备页面、关窗口时收摊。"""

from __future__ import annotations

import os
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ccs import config, paths
from ccs.browser import deps, process
from ccs.browser.prefs import engine_class
from ccs.errors import die, log_line, say
from ccs.sandbox import store

if TYPE_CHECKING:
    from pathlib import Path


@dataclass
class Session:
    context: object
    page: object
    closed: threading.Event
    browser_pid: int
    profile: Path
    started_at: float = 0.0


def _timeouts(cfg: dict) -> dict:
    return cfg["browser"]["timeouts"]


def quiet_exit(bctx) -> None:
    with suppress(Exception):
        bctx.__exit__(None, None, None)


def unfix_viewport(bctx) -> None:
    """页面跟着真实窗口大小重排。

    新版引擎在 no_viewport=True 时会把窗口按声明屏幕最大化；
    启动后再用 X11 把窗口缩到正常大小，之后用户可自行拖动窗口。
    """
    original = bctx._persistent_context_kwargs      # noqa: SLF001 - 引擎没有公开开关

    def patched():
        kwargs = dict(original())
        kwargs.pop("viewport", None)
        kwargs["no_viewport"] = True
        return kwargs

    bctx._persistent_context_kwargs = patched  # noqa: SLF001 - 引擎没有公开开关


def _resize_x11_window(width: int, height: int, attempts: int = 20) -> None:
    """把 Firefox 窗口从最大化状态缩成 width x height；窗口还没出来就重试。"""
    if not os.environ.get("DISPLAY"):
        return
    try:
        from Xlib import display  # noqa: PLC0415 - 只在有 X11 时用
    except ImportError:
        return
    for _ in range(attempts):
        d = display.Display()
        root = d.screen().root
        found = []

        def walk(win, depth=0):
            try:
                cls = win.get_wm_class()
                if depth and cls and "Navigator" in " ".join(cls):
                    found.append(win)
                if depth < 3:
                    for child in win.query_tree().children:
                        walk(child, depth + 1)
            except Exception:  # noqa: BLE001 - 遍历窗口失败就跳过
                pass

        walk(root)
        for win in found:
            try:
                parent = win.query_tree().parent
                for target in (parent, win):
                    if target is not None and target.id != root.id:
                        target.configure(width=width, height=height)
                d.sync()
                d.close()
                return
            except Exception:  # noqa: BLE001 - 改不了窗口不阻塞启动
                continue
        d.close()
        time.sleep(0.1)


def _allow_titlebar_decoration() -> None:
    """新版引擎默认丢掉所有宿主 MOZ_* 变量；把标题栏偏好放行回引擎。"""
    try:
        from invisible_core import environment  # noqa: PLC0415 - 可选依赖
    except ImportError:
        return
    name = "MOZ_GTK_TITLEBAR_DECORATION"
    if name not in environment.FAMILIES_PASSED:
        environment.FAMILIES_PASSED = (*environment.FAMILIES_PASSED, name)


def _make_context(engine, kw: dict):
    bctx = engine(**kw)
    unfix_viewport(bctx)
    return bctx


def open_browser(profile: Path, engine, kw: dict, *, cfg: dict):
    """进入持久化上下文。profile 被占用时清场重试一次。"""
    grace = _timeouts(cfg)["close_grace_s"]
    bctx = _make_context(engine, kw)
    try:
        return bctx, bctx.__enter__()
    except Exception as exc:
        text = str(exc)
        # 引擎缺系统库时直接退出，报的是共享库加载失败，不是 Python 错误
        if "shared object file" in text or "XPCOM" in text:
            info = deps.hint()
            if info:
                die(info)
        if "already running" not in text.lower():
            raise
        say("浏览器说 profile 被占用，清场后重试一次")
        process.prepare_profile(profile, grace)
        bctx = _make_context(engine, kw)
        return bctx, bctx.__enter__()


def browser_pid(profile: Path) -> int:
    main_pids = process.browser_pids(profile)
    pid = main_pids[0] if main_pids else 0
    log_line(f"浏览器主进程 PID = {pid}（候选 {main_pids}）")
    return pid


def _attach_close_events(page, ctx) -> threading.Event:
    # 关窗口时 Firefox 进程不一定退出（实测会留着），PID 判断不到。
    # 靠 Playwright 自己的事件：页面/上下文一关就置位。
    closed = threading.Event()
    for target in (page, ctx):
        with suppress(Exception):
            target.on("close", lambda *_: closed.set())
    return closed


def _attach_log_events(page) -> None:
    # 浏览器这边的错误也写进同一份日志：控制台 error 和未捕获异常
    try:
        page.on("console", lambda m: log_line(f"[console:{m.type}] {m.text}")
                if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda exc: log_line(f"[pageerror] {exc}"))
    except Exception as exc:  # noqa: BLE001 - 注册日志监听失败不能影响启动
        log_line(f"[warn] 注册浏览器日志失败: {exc}")


def _prepare_page(browser, cfg: dict):
    ctx = browser.contexts[0] if hasattr(browser, "contexts") and browser.contexts else browser
    page = ctx.new_page()
    page.set_default_timeout(_timeouts(cfg)["page_ms"])
    closed = _attach_close_events(page, ctx)
    _attach_log_events(page)
    return page, closed


def open_claude(page, cfg: dict) -> None:
    # 打开首页失败不算启动失败：窗口已经在了，用户自己输网址就行。
    try:
        page.goto("https://claude.ai/", timeout=_timeouts(cfg)["goto_ms"])
    except Exception as exc:  # noqa: BLE001 - 页面打不开不算启动失败，窗口已经在
        say(f"打开 claude.ai 失败: {type(exc).__name__}（窗口已打开，可以手动输入网址）")
        log_line(f"打开 claude.ai 失败: {type(exc).__name__}: {exc}")


def close_session(bctx, profile: Path, cfg: dict) -> None:
    """关闭浏览器放到线程里，最多等 5 秒。

    实测：Ctrl-C 或关窗口之后，Playwright 的关闭会卡住两分多钟。
    """
    t = _timeouts(cfg)
    closer = threading.Thread(target=quiet_exit, args=(bctx,), daemon=True)
    closer.start()
    closer.join(t["close_join_s"])
    if closer.is_alive():
        say("关闭超时，强制结束浏览器")
        process.stop_browser(profile, grace=t["close_grace_s"])
        closer.join(t["close_join_extra_s"])
    # 正常关闭时 Firefox 自己会删锁；被强杀时不会，这里补一刀
    if not process.profile_pids(profile):
        process.clear_lock_files(profile)


def _context_kwargs(profile: Path, *, headless: bool, proxy: str,
                    pin: dict | None, cfg: dict) -> dict:
    kw = {
        "seed": store.seed_of(profile)[0],
        "headless": headless,
        "humanize": float(cfg.get("humanize_s") or 1.5),
        "locale": "en-US",             # 固定英文：页面结构只对一套语言，自动化更好认
        "profile_dir": str(profile),
        "extra_prefs": cfg["browser"]["prefs"],
    }
    if proxy:
        kw["proxy"] = {"server": proxy.replace("socks5h://", "socks5://")}
    if pin:
        kw["pin"] = pin
    return kw


def open_session(name: str, proxy: str, cfg: dict, *,  # noqa: PLR0913 - 启动参数就是这些，拆对象反而绕
                 headless: bool, pin: dict | None) -> Session:
    engine = engine_class()
    profile = paths.profile_dir(name)
    profile.mkdir(parents=True, exist_ok=True)
    process.prepare_profile(profile, grace=_timeouts(cfg)["close_grace_s"])
    # 双保险：即使某个版本不认偏好，也别让崩溃报告器冒出来
    os.environ["MOZ_CRASHREPORTER_NO_REPORT"] = "1"   # 留 dump，不弹窗
    # WSLg 的 Wayland 合成器会断，Firefox 跟着以 SIGSEGV 退出
    # （Error reading events from display: Broken pipe）。走 XWayland 更稳。
    os.environ.setdefault("MOZ_ENABLE_WAYLAND", "0")
    # XWayland 下由 Firefox 自己画标题栏，不交给 WSLg 的窗口管理器，
    # 否则会套一圈白色边框。
    os.environ.setdefault("MOZ_GTK_TITLEBAR_DECORATION", "client")
    _allow_titlebar_decoration()
    kw = _context_kwargs(profile, headless=headless, proxy=proxy, pin=pin, cfg=cfg)
    window = config.parse_window(cfg.get("window"))
    try:
        bctx, browser = open_browser(profile, engine, kw, cfg=cfg)
    except Exception as exc:
        if type(exc).__name__ != "GeoTimezoneError":
            raise
        die("出口探测失败：代理连不上用来查 IP 的网站。\n"
            "多半是当前出口节点坏了（或者 DoH 查询失败），换一个节点再启动。\n"
            f"{exc}")
    pid = browser_pid(profile)
    page, closed = _prepare_page(browser, cfg)
    if not headless:
        dpr = config.parse_dpr(cfg.get("dpr") or 1.5)
        _resize_x11_window(round(window["width"] * dpr), round(window["height"] * dpr))
    return Session(context=bctx, page=page, closed=closed, browser_pid=pid,
                   profile=profile, started_at=time.time())
