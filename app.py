#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot-hosting 自动续期（GitHub Actions, windows-latest）

2026-12-31: Turnstile 过法借用 jywxg/Sugar-XSG 的思路，移植到 SeleniumBase(UC)：
  1) Chrome 启动参数补 WebGL 软件渲染（SwiftShader）+ 反自动化标记
     —— GitHub runner 无 GPU，WebGL=none 会让 Turnstile 直接报 600010；Chrome 132+ 需要 --enable-unsafe-swiftshader
  2) 每次运行打一次浏览器探针：Chrome 版本 / webgl 渲染器 / navigator.webdriver / 时区
  3) Turnstile 定位：JS 多级 fallback（.cf-turnstile iframe → 任意 cf iframe → .cf-turnstile → .turnstile-wrapper
     → [data-sitekey]），找不到再用 CDP DOM.getDocument(pierce=True) 穿透 shadow root 兜底
  4) 点击：先等 widget 真正就绪（能拿到可点 rect 再稳 2 秒）→ 只点一次（连点会被 Turnstile 判异常）
     点 checkbox 中心：x + min(max(24, w*0.14), 56)，y + max(20, h/2)
     3 种点击方式按尝试次数轮换：0=sb.cdp.gui_click_x_y（浏览器级）
                                1=CDP Input.dispatchMouseEvent（原生可信鼠标）
                                2=OS 级真实鼠标（Windows: user32 mouse_event；Linux: xdotool）
  5) 轮询 token：前两次 10 秒、最后一次 30 秒（TURNSTILE_TOKEN_POLL_SECONDS 可调），每秒查 cf-turnstile-response；
     iframe + 容器都消失 → 等 2 秒复查 token；拿到 token 后再等 1 秒确认稳定
  6) 最多 3 次尝试；失败存 turnstile_failed.png
  7) 新增 Cloudflare 拦截页（Just a moment / checking your browser）等待：期间出现 Turnstile 框会自动点
"""

import os, re, sys, time, random, json, requests, subprocess, ctypes
from seleniumbase import SB

# 环境变量配置(可以直接私库在双引号里填写)
EMAIL         = os.environ.get("EMAIL") or ""           # 邮箱必填，登录和通知使用
PASSWORD      = os.environ.get("PASSWORD") or ""        # 主用密码登录方式, 失败时才使用,必须填写
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID") or ""      # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN") or ""    # TG bot token 

BASE_URL = "https://bot-hosting.net"

if not (EMAIL and PASSWORD):
    print("ℹ️ 未配置 EMAIL 和 PASSWORD,脚本终止。")
    sys.exit(1)

# 发送tg通知
def send_telegram_message(message: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("⚠️ Telegram 未配置，跳过通知")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": message}, timeout=10)
        print("✅ Telegram 通知已发送")
    except Exception as e:
        print(f"❌ Telegram 发送失败: {e}")

# 通知格式
def format_notification(status: str, extra: str = "", error: str = "", expiry_date: str = "") -> str:
    local_time = time.gmtime(time.time() + 8 * 3600)
    now = time.strftime("%Y-%m-%d %H:%M:%S", local_time)
    if '@' in EMAIL:
        name, domain = EMAIL.split('@', 1)
        if len(name) > 4:
            masked_email = f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            masked_email = f"{name}@{domain}"
    else:
        masked_email = EMAIL[:2] + '****' 
    
    lines = [
        "🇫🇮 Bot-hosting 续期通知",
        "",
        f"{status}",
        f"👤 登录账户: {masked_email}",
    ]
    if expiry_date:
        lines.append(f"📅 到期时间: {expiry_date}")
    if extra:
        lines.append(extra)
    if error:
        lines.append(f"⚠️ 错误信息: {error}")
    lines.append(f"⏱️ 登录时间: {now}")
    return "\n".join(lines)

# ---------- 基础工具 ----------
def js(sb, script, default=None, errors=None):
    try:
        result = sb.execute_script(script)
        return default if result is None else result
    except Exception as e:
        if errors is not None:
            errors.append(f"execute_script: {type(e).__name__}: {e}")
        try:
            result = sb.cdp.evaluate("(function(){ " + script + " })()")
            return default if result is None else result
        except Exception as e2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(e2).__name__}: {e2}")
            return default


def _cdp(sb, method, params=None):
    """执行一条原生 CDP 命令：优先 sb.execute_cdp_cmd，其次 sb.driver.execute_cdp_cmd。"""
    params = params or {}
    for fn in (getattr(sb, "execute_cdp_cmd", None),
               getattr(getattr(sb, "driver", None), "execute_cdp_cmd", None)):
        if callable(fn):
            try:
                return fn(method, params)
            except Exception:
                return None
    return None


# Turnstile 定位失败时的现场诊断快照
def diag_turnstile_dom(sb, errors=None):
    snap = js(sb, """
        var out = [];
        var ifr = document.querySelectorAll('iframe');
        out.push('top-doc iframes: ' + ifr.length);
        for (var i = 0; i < ifr.length; i++) {
            var r = ifr[i].getBoundingClientRect();
            out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height) + ' src=' + (ifr[i].src || '').slice(0, 90));
        }
        var ts = document.querySelectorAll('[class*="turnstile"], [id*="turnstile"], input[name="cf-turnstile-response"]');
        out.push('turnstile-ish elements: ' + ts.length);
        for (var j = 0; j < ts.length; j++) {
            var rr = ts[j].getBoundingClientRect();
            var cls = (typeof ts[j].className === 'string') ? ts[j].className : (ts[j].getAttribute('class') || '');
            out.push(' - ' + ts[j].tagName + ' class=' + cls + ' w=' + Math.round(rr.width) + ' h=' + Math.round(rr.height));
        }
        out.push('window.turnstile=' + (typeof window.turnstile) + ' readyState=' + document.readyState);
        return out.join('\\n');
    """, "")
    for line in str(snap).splitlines():
        print("   [diag] " + line)
    if errors:
        for err in errors:
            print("   [diag][exec-error] " + str(err)[:200])


# ======================= Turnstile（借用 Sugar-XSG 的做法） =======================

# Turnstile token（官方 JS 接口 或 表单隐藏域），未通过时为空串
TURNSTILE_TOKEN_JS = """
try { if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse(); if (t) return t; } } catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_EXISTS_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

# 定位 Turnstile 可点击区域：优先 iframe（checkbox 实际所在），其次 .cf-turnstile 容器，最后带 data-sitekey 的元素
TS_RECT_JS = """
var el = document.querySelector('.cf-turnstile iframe[src*="challenges.cloudflare.com"]');
if (!el || el.getClientRects().length === 0) el = document.querySelector('.cf-turnstile iframe');
if (!el || el.getClientRects().length === 0) el = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
if (!el || el.getClientRects().length === 0) el = document.querySelector('.cf-turnstile');
if (!el || el.getClientRects().length === 0) el = document.querySelector('.turnstile-wrapper');
if (!el || el.getClientRects().length === 0) el = document.querySelector('[data-sitekey]');
if (!el) return null;
var r = el.getBoundingClientRect();
if (!r || r.width === 0 || r.height === 0) return null;
return [r.left, r.top, r.width, r.height];
"""

# 注意：bot-hosting 的登录/续期弹窗本身就带 Turnstile 控件（页面里本来就有 "turnstile" 字样和 challenges.cloudflare.com iframe），
# 所以这里只认真正的 Cloudflare 拦截页（Just a moment / checking your browser / cf-chl- 等），不能拿 "turnstile"/"cloudflare" 当标记。
CF_MARKERS = ("just a moment", "checking your browser", "verify you are human", "cf-chl-", "cf-browser-verification", "attention required")


def _ts_token(sb) -> str:
    """读取 Turnstile token（cf-turnstile-response 隐藏域 / turnstile.getResponse），长度 > 20 才算通过。"""
    tok = js(sb, TURNSTILE_TOKEN_JS, "")
    return tok if isinstance(tok, str) and len(tok) > 20 else ""


def _has_cf_iframe(sb) -> bool:
    return bool(js(sb, "var f=document.querySelector('iframe[src*=\"challenges.cloudflare.com\"]'); return !!f;", False))


def _has_ts_widget(sb) -> bool:
    return bool(js(sb, TURNSTILE_EXISTS_JS, False))


def _ts_rect_cdp(sb):
    """CDP DOM.getDocument(pierce=True) 穿透 shadow root 查找 challenges.cloudflare.com iframe，返回视口坐标 [x,y,w,h]。"""
    doc = _cdp(sb, "DOM.getDocument", {"depth": -1, "pierce": True})
    if not doc:
        return None
    boxes = []

    def walk(n):
        try:
            if n.get("nodeName") == "IFRAME":
                attrs = n.get("attributes") or []
                src = ""
                for i in range(0, len(attrs) - 1, 2):
                    if attrs[i] == "src":
                        src = attrs[i + 1]
                if "challenges.cloudflare.com" in src:
                    try:
                        m = _cdp(sb, "DOM.getBoxModel", {"nodeId": n.get("nodeId")})["model"]["border"]
                        w = m[2] - m[0]
                        h = m[5] - m[1]
                        if w > 50 and h > 20:
                            boxes.append([m[0], m[1], w, h])
                    except Exception:
                        pass
            for c in (n.get("children") or []):
                walk(c)
            for c in (n.get("shadowRoots") or []):
                walk(c)
        except Exception:
            pass

    walk((doc or {}).get("root", {}))
    if not boxes:
        return None
    boxes.sort(key=lambda b: b[2] * b[3])
    b = boxes[0]
    try:
        sc = js(sb, "return [window.scrollX || 0, window.scrollY || 0];", [0, 0])
        b[0] -= sc[0]
        b[1] -= sc[1]
    except Exception:
        pass
    return [float(v) for v in b]


def _find_turnstile_rect(sb):
    """找到 Turnstile 可点击区域，返回视口坐标 [x, y, w, h]；找不到返回 None。"""
    try:
        rect = js(sb, TS_RECT_JS, None)
        if rect and len(rect) == 4:
            return [float(v) for v in rect]
    except Exception:
        pass
    return _ts_rect_cdp(sb)


def _click_ts_cdp(sb, cx, cy):
    """CDP Input.dispatchMouseEvent 原生可信鼠标点击。"""
    fn = getattr(sb, "execute_cdp_cmd", None) or getattr(getattr(sb, "driver", None), "execute_cdp_cmd", None)
    if not callable(fn):
        print("⚠️ 当前环境不支持 execute_cdp_cmd，跳过 CDP 点击")
        return False
    try:
        _cdp(sb, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
        time.sleep(0.12)
        _cdp(sb, "Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy,
                                              "button": "left", "buttons": 1, "clickCount": 1})
        time.sleep(0.06)
        _cdp(sb, "Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy,
                                              "button": "left", "buttons": 0, "clickCount": 1})
        return True
    except Exception as e:
        print(f"⚠️ CDP 点击失败: {e}")
        return False


def _activate_window():
    if os.name == "nt":
        return

    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls], capture_output=True, text=True, timeout=3)
            wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]], timeout=3, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"], timeout=3, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _windows_mouse_click(x: int, y: int):
    try:
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.08)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
    except Exception:
        pass


def _xdotool_click(x: int, y: int):
    """OS 级真实鼠标点击：Windows 用 user32 mouse_event，Linux 用 xdotool。"""
    if os.name == "nt":
        _windows_mouse_click(x, y)
        return

    _activate_window()
    try:
        subprocess.run(["xdotool", "mousemove", "--sync", str(x), str(y)], timeout=3, stderr=subprocess.DEVNULL)
        time.sleep(0.15)
        subprocess.run(["xdotool", "click", "1"], timeout=2, stderr=subprocess.DEVNULL)
    except Exception:
        os.system(f"xdotool mousemove {x} {y} click 1 2>/dev/null")


def _click_ts_os(sb, cx, cy):
    """OS 级点击：把视口坐标换算成屏幕坐标（窗口位置 + 浏览器标题栏高度）。"""
    try:
        wi = js(sb, "return '' + (window.screenX || 0) + '|' + (window.screenY || 0) + '|' +"
                    " window.outerHeight + '|' + window.innerHeight;", "")
        parts = str(wi).split("|")
        sx, sy = int(parts[0] or 0), int(parts[1] or 0)
        bar = int(parts[2] or 800) - int(parts[3] or 768)
        ax = int(cx) + sx
        ay = int(cy) + sy + bar
        print(f"🖱️ OS 级点击 Turnstile ({ax}, {ay})")
        _xdotool_click(ax, ay)
        return True
    except Exception as e:
        print(f"⚠️ OS 级点击失败: {e}")
        return False


def _click_turnstile(sb, rect, tier=0):
    """点击 Turnstile checkbox：取 iframe/容器中心点，而非固定偏移。
    多策略轮换：0=sb.cdp.gui_click_x_y（浏览器级）, 1=CDP Input 原生鼠标事件, 2=OS 级真实鼠标。
    只点一次：连续双击会被 Turnstile 当成异常交互。"""
    x, y, w, h = rect
    cx = x + min(max(24, w * 0.14), 56)  # Turnstile 复选框中心
    cy = y + max(20, h / 2)
    tier = int(tier) % 3
    names = {0: "sb.cdp.gui_click", 1: "CDP Input", 2: "OS 级"}
    print(f"🎯 点击 Turnstile ({int(cx)},{int(cy)}) 方式={names[tier]}...")
    ok = False
    if tier == 0:
        try:
            if hasattr(sb, "cdp") and hasattr(sb.cdp, "gui_click_x_y"):
                sb.cdp.gui_click_x_y(int(cx), int(cy))
                ok = True
            else:
                print("⚠️ 当前 SeleniumBase 无 sb.cdp.gui_click_x_y，改用 CDP Input")
                ok = _click_ts_cdp(sb, cx, cy)
        except Exception as e:
            print(f"⚠️ gui_click_x_y 失败: {e}")
            ok = _click_ts_cdp(sb, cx, cy)
    elif tier == 1:
        ok = _click_ts_cdp(sb, cx, cy)
    else:
        ok = _click_ts_os(sb, cx, cy)
    if not ok:
        # 兜底：再换一种
        try:
            ok = _click_ts_cdp(sb, cx, cy)
        except Exception:
            ok = False
    time.sleep(0.8)
    return ok


_WEBGL_PROBE_DONE = False


def browser_probe(sb):
    """每次运行记一次浏览器探针：webgl=none 是 Turnstile 600010 的已知原因。"""
    global _WEBGL_PROBE_DONE
    if _WEBGL_PROBE_DONE:
        return
    _WEBGL_PROBE_DONE = True
    try:
        raw = js(sb, r"""
        return (function(){
          var out = {webgl: 'none', webdriver: !!navigator.webdriver, ua: navigator.userAgent || '', tz: ''};
          try { out.tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch(e) {}
          try {
            var c = document.createElement('canvas');
            var g = c.getContext('webgl') || c.getContext('experimental-webgl');
            if (g) {
              var d = g.getExtension('WEBGL_debug_renderer_info');
              out.webgl = d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : (g.getParameter(g.RENDERER) || 'ok');
            }
          } catch(e) { out.webgl = 'error:' + e; }
          return JSON.stringify(out);
        })();
        """, "")
        info = json.loads(raw) if isinstance(raw, str) else (raw or {})
        webgl = str(info.get('webgl', 'unknown'))
        ua = str(info.get('ua', ''))
        m = re.search(r'Chrome/([0-9.]+)', ua)
        chrome_ver = m.group(1) if m else '?'
        print(f"🧪 浏览器探针: Chrome {chrome_ver} | webgl={webgl} | webdriver={info.get('webdriver')} | tz={info.get('tz', '')}")
        if not webgl or webgl.lower() in ('none', 'unknown') or webgl.lower().startswith('error'):
            print("⚠️ WebGL 不可用：Turnstile 可能报 600010，请检查 --enable-unsafe-swiftshader / --use-angle=swiftshader")
    except Exception as e:
        print(f"⚠️ 浏览器探针失败: {e}")


# Turnstile 脚本异步渲染，轮询等待组件出现
def wait_turnstile_present(sb, timeout=12):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if js(sb, TURNSTILE_EXISTS_JS, False):
            return True
        time.sleep(1)
    return False


def turnstile_token(sb) -> str:
    return _ts_token(sb)


def _looks_like_cf(sb):
    """是不是 Cloudflare 的拦截/挑战页（Just a moment…）。
    只看标题 + 正文可见文本 + CF 挑战专用元素；普通页面里的 Turnstile 控件不算。"""
    try:
        r = js(sb, """
          var t = ((document.title || '') + '\\n' + ((document.body && document.body.innerText) ? document.body.innerText.slice(0, 3000) : '')).toLowerCase();
          var ms = ['just a moment', 'checking your browser', 'verify you are human', 'cf-chl-', 'cf-browser-verification', 'attention required'];
          for (var i = 0; i < ms.length; i++) { if (t.indexOf(ms[i]) >= 0) return true; }
          return !!(document.querySelector('#challenge-running, #challenge-stage, #cf-challenge-running, .cf-browser-verification, #challenge-form'));
        """, False)
        return bool(r)
    except Exception:
        return False


def _cf_clear(sb):
    """CF 拦截页是否已通过：不再像 CF 挑战页即视为通过。"""
    return not _looks_like_cf(sb)


def wait_cf_challenge(sb, tag="page", timeout=None):
    """Cloudflare 拦截页（Just a moment / checking your browser）等待：
    自动等待 JS 挑战通过；期间出现 Turnstile 框会自动点（最多 3 次，间隔 10 秒）。"""
    if not _looks_like_cf(sb):
        return True
    if timeout is None:
        timeout = int(os.environ.get("TURNSTILE_WAIT_SECONDS", "45"))
    print(f"🛡️ [{tag}] 检测到 Cloudflare 拦截页，等待自动通过...")
    end = time.time() + timeout
    clicks = 0
    last_click_at = 0.0
    while time.time() < end:
        time.sleep(1)
        if not _looks_like_cf(sb):
            print(f"✅ [{tag}] Cloudflare 挑战已通过/消失")
            return True
        rect = _find_turnstile_rect(sb)
        token_ok = bool(_ts_token(sb))
        need_click = rect and (clicks == 0 or (not token_ok and time.time() - last_click_at >= 10))
        if need_click and clicks < 3:
            _click_turnstile(sb, rect, tier=clicks)
            clicks += 1
            last_click_at = time.time()
    if not _looks_like_cf(sb):
        print(f"✅ [{tag}] Cloudflare 挑战已通过/消失")
        return True
    print(f"❌ [{tag}] Cloudflare 挑战在 {timeout}s 内未完成")
    return False


def solve_turnstile(sb, tag="Turnstile") -> bool:
    """过 Turnstile：已有 token 直接过；没控件视为不需要；否则最多 3 次「等就绪 → 点一次 → 轮询 token」。"""
    print("🤖 检查 Turnstile...")
    browser_probe(sb)
    if _ts_token(sb):
        print(f"✅ {tag} 已通过（有 token）")
        return True

    # 页面未必每次都有 Turnstile 控件：没有就继续正常流程，不要误判成失败
    if not _has_ts_widget(sb):
        print("ℹ️ 当前页面未发现 Turnstile 控件，继续正常流程")
        return True

    miss_streak = 0
    for attempt in range(3):
        if attempt > 0 and _ts_token(sb):
            # 上一轮点击可能已生效只是 token 来得慢
            print(f"✅ {tag} 验证通过")
            return True

        rect = None
        for _ in range(15):
            rect = _find_turnstile_rect(sb)
            if rect:
                break
            time.sleep(1)
        if not rect:
            miss_streak += 1
            print(f"⚠️ 第 {attempt+1} 次没找到 Turnstile 容器")
            if miss_streak >= 2:
                print("⚠️ 连续 2 次找不到 Turnstile 容器，提前放弃")
                break
            continue
        miss_streak = 0

        # 容器出现在 DOM 里 ≠ widget 可交互：等能拿到可点 rect 才算就绪（最多 10 秒），再稳 2 秒
        widget_ready = False
        for _ in range(20):
            try:
                widget_ready = bool(_find_turnstile_rect(sb))
            except Exception:
                widget_ready = False
            if widget_ready:
                break
            time.sleep(0.5)
        if widget_ready:
            time.sleep(2)
        else:
            print("⚠️ Turnstile widget 10 秒未就绪，仍尝试点击")
        rect_fresh = _find_turnstile_rect(sb)
        if rect_fresh:
            rect = rect_fresh

        _click_turnstile(sb, rect, tier=attempt)

        # 轮询 token：前两次 10 秒，最后一次 30 秒（TURNSTILE_TOKEN_POLL_SECONDS 可调）
        poll_seconds = int(os.environ.get("TURNSTILE_TOKEN_POLL_SECONDS", "30")) if attempt >= 2 else 10
        token = ""
        for _ in range(poll_seconds):
            token = _ts_token(sb)
            if token:
                break
            # 挑战 iframe 消失且 Turnstile 容器消失 → 挑战大概率已结束，多等 2 秒确认 token
            if not _has_cf_iframe(sb):
                has_ct = bool(js(sb, "return !!document.querySelector('.cf-turnstile');", False))
                if not has_ct:
                    time.sleep(2)
                    token = _ts_token(sb)
                    if token:
                        break
            time.sleep(1)
        if token:
            # 刚拿到 token 时可能被 CF 重置，再确认一次稳定
            time.sleep(1)
            if _ts_token(sb):
                print(f"✅ {tag} 验证通过")
                return True

        print(f"⏳ 第 {attempt+1} 次轮询未通过，重试...")

    print(f"❌ {tag} 3 次均未通过")
    try:
        sb.save_screenshot("turnstile_failed.png")
        print("📸 已保存 turnstile_failed.png")
    except Exception as e:
        print(f"⚠️ 截图失败: {e}")
    return False


def handle_turnstile(sb) -> bool:
    print("🛡️ 处理 Turnstile 验证...")
    return solve_turnstile(sb, tag="Turnstile")


# 获取当前出口ip
def get_current_ip(proxy_server: str = "") -> str:
    proxies = None
    if proxy_server:
        proxies = {"http": proxy_server, "https": proxy_server}
    response = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
    response.raise_for_status()
    return response.text.strip()

# 时间格式化
def format_countdown(countdown_str: str) -> str:
    try:
        h, m, _ = countdown_str.split(':')
        h = int(h)
        m = int(m)
        if h > 0:
            return f"{h}h{m}min"
        else:
            return f"{m}min"
    except:
        return countdown_str

# 归一化日期为 YYYY/MM/DD
def normalize_date(date_str: str) -> str:
    parts = date_str.split('/')
    if len(parts) == 3:
        if len(parts[2]) == 4:   # MM/DD/YYYY
            return f"{parts[2]}/{int(parts[0]):02d}/{int(parts[1]):02d}"
        if len(parts[0]) == 4:   # YYYY/MM/DD
            return f"{parts[0]}/{int(parts[1]):02d}/{int(parts[2]):02d}"
    return date_str

DATE_RE = r"(\d{4}/\d{1,2}/\d{1,2}|\d{1,2}/\d{1,2}/\d{4})"

# 获取过期日期
DATE_RE = r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"
def extract_expiry_date(page_source: str) -> str:
    patterns = [
        r"[Ee]xpires\s*[:\-]?\s*" + DATE_RE,   # 优先匹配包含 "Expires" 的
        DATE_RE,                                # 兜底匹配
    ]
    
    for pattern in patterns:
        match = re.search(pattern, page_source)
        if match:
            # match.group(1) 现在能准确拿到完整的日期字符串
            return normalize_date(match.group(1))
            
    return None

# 优先从 DOM 的 st-meta 元素提取到期日期 (不依赖页面语言)
def get_expiry_from_dom(sb) -> str:
    for selector in ['span.st-meta', '.st-meta', '[class*="st-meta"]']:
        try:
            if sb.is_element_present(selector):
                match = re.search(DATE_RE, sb.get_text(selector))
                if match:
                    return normalize_date(match.group(1))
        except Exception:
            pass
    return None

# 主流程
def main():
    print("#" * 25)
    print("   Bot-hosting 自动续期")
    print("#" * 25)

    IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
    PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"
    HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true" 

    sb_kwargs = {"uc": True, "headless": HEADLESS, "locale_code": "en-US"}

    # 借用 Sugar-XSG：Turnstile 需要 WebGL；GitHub runner 没有 GPU，用 SwiftShader 软件渲染（Chrome 132+ 还要 --enable-unsafe-swiftshader）
    chrome_args = [
        "--enable-unsafe-swiftshader",
        "--use-angle=swiftshader",
        "--ignore-gpu-blocklist",
        "--enable-webgl",
        "--disable-blink-features=AutomationControlled",
        "--disable-infobars",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
    ]

    if IS_PROXY:
        print(f"🔗 挂载代理: {PROXY_SERVER}")
        sb_kwargs["proxy"] = PROXY_SERVER
        # 禁止 WebRTC 走非代理 UDP，避免真实出口 IP 和代理 IP 不一致被 CF 风控
        chrome_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    else:
        print("🍭 未使用代理，直连访问")

    if os.name != "nt":
        sb_kwargs["swiftshader"] = True
    sb_kwargs["chromium_arg"] = chrome_args

    with SB(**sb_kwargs) as sb:
        try:
            ip = get_current_ip(PROXY_SERVER if IS_PROXY else "")
            print(f"📍 当前出口IP: {ip}")
        except Exception as e:
            print(f"⚠️ 获取出口 IP 失败: {e}")

        login_ok = False

        # 账号密码登录（密码不过期，唯一登录方式；整段兜异常，失败只标记 login_ok=False 走统一失败通知）
        if EMAIL and PASSWORD:
            print("🚀 启动浏览器...")
            try:
                print(f"🌐 访问 {BASE_URL}/login")
                sb.open(f"{BASE_URL}/login")
                sb.wait_for_ready_state_complete()
                browser_probe(sb)
                wait_cf_challenge(sb, "login")
                sb.sleep(3)
                sb.click('button[type="submit"]') # 点击 Continue with email 按钮
                sb.sleep(12)  # 等待页面加载
                wait_cf_challenge(sb, "login-form")
                print(f"📧 填写邮箱...")
                sb.input('input[type="email"]', EMAIL)
                sb.sleep(1)
                print(f"🔑 填写密码...")
                sb.input('input[type="password"]', PASSWORD)
                sb.sleep(3)

                if wait_turnstile_present(sb):
                    if not handle_turnstile(sb):
                        print("❌ 登录界面的 Turnstile 未通过，继续尝试提交登录...")
                        diag_turnstile_dom(sb)
                else:
                    print("ℹ️ 未检测到 Turnstile")
                sb.sleep(1)
                sb.click('button[type="submit"]') # 点击登录按钮
                print("🖱️ 点击按钮提交登录")
                sb.sleep(6)  # 等待页面加载
                sb.wait_for_ready_state_complete()
                sb.open(f"{BASE_URL}/dash/billings")
                sb.wait_for_ready_state_complete()
                wait_cf_challenge(sb, "billings")
                sb.sleep(3)
                current_url = sb.get_current_url()
                current_title = sb.get_title()
                print(f"📝 当前URL: {current_url}, Title: {current_title}")

                if "/dash/billings" in current_url and "/login" not in current_url and "error=" not in current_url:
                    login_ok = True
                    print("✅ Password 登录成功,当前已到达账单页")
                else:
                    print(f"❌ Password 登录后仍未到达账单页，当前URL: {current_url}")
            except Exception as e:
                    print(f"❌ Password 登录过程异常: {type(e).__name__}: {str(e)[:150]}")

        if not login_ok:
            send_telegram_message(format_notification("❌ 登录失败", error="Password 登录失败"))
            return

        # 提取当前到期日期
        sb.sleep(3)
        try:
            page_source = sb.get_page_text() + "\n" + sb.get_page_source()
        except Exception:
            page_source = sb.get_page_source()
        current_expiry = get_expiry_from_dom(sb) or extract_expiry_date(page_source)
        if current_expiry:
            print(f"📅 当前到期日期: {current_expiry}")
        else:
            print("⚠️ 未能提取当前到期日期")

        # 寻找外部续期按钮
        outer_renew_selector = None
        countdown_text = None
        possible_selectors = [
            'type:button("Renew free plan")',
            'button:contains("Renew free plan")',
            '[class*="btn btn-primary btn-sm"]',
        ]

        for selector in possible_selectors:
            try:
                if sb.is_element_visible(selector):
                    button_text = sb.get_text(selector)
                    # "Renew in HH:MM:SS" / "Renewal cooldown HH:MM:SS" 都表示冷却中, 时间为距可续期的剩余时长
                    match = re.search(r"(?:Renew in|Renewal cooldown)\s+(\d{1,2}:\d{2}:\d{2})", button_text, re.I)
                    if match:
                        countdown_text = match.group(1)
                        print(f"⏳ 续期冷却中, 未到续期时间: '{button_text}'")
                        break
                    elif "Renew" in button_text:
                        outer_renew_selector = selector
                        print(f"✅ 续期按钮可用: '{button_text}'")
                        break
            except Exception as e:
                pass

        # 点击外部续期按钮等待弹窗
        if outer_renew_selector:
            print("🔄 点击外部续期按钮，等待验证窗口...")
            try:
                sb.sleep(2)
                sb.click(outer_renew_selector)
                sb.sleep(15)  # 等待模态框加载，可能因网络因素加载慢
            except Exception as e:
                print(f"❌ 点击外部按钮失败: {e}")
                send_telegram_message(format_notification("❌ 续期失败", error="点击外部续期按钮出错"))
                return

            # 处理弹窗中的 Turnstile
            turnstile_passed = True  # 未检测到 Turnstile 时视为无需验证
            if wait_turnstile_present(sb):
                turnstile_passed = handle_turnstile(sb)
                if not turnstile_passed:
                    print("❌ Turnstile 验证失败，打印现场诊断:")
                    diag_turnstile_dom(sb)
            else:
                print("ℹ️ 未检测到 Turnstile")

            if not turnstile_passed:
                print("❌ Turnstile 验证最终未通过，脚本退出")
                send_telegram_message(format_notification("❌ 续期失败", error="Turnstile 验证未通过"))
                return

            # 点击续期按钮
            print("⏳ 等待续期按钮可用并点击...")
            time.sleep(5) 

            modal_button_clicked = False
            try:
                selector = 'div[role="dialog"] button.btn-primary' 
                sb.click(selector, timeout=8)
                modal_button_clicked = True
                print("✅ 已点击续期按钮")
            except Exception as e:
                print(f"续期按钮点击失败: {e}")

            sb.sleep(5)
            sb.refresh()
            print("⏳ 等待新的过期时间...")
            sb.wait_for_ready_state_complete()
            sb.sleep(3)

            # 提取新的到期日期和倒计时
            try:
                new_page_text = sb.get_page_text() + "\n" + sb.get_page_source()
            except Exception:
                new_page_text = sb.get_page_source()
            new_expiry = get_expiry_from_dom(sb) or extract_expiry_date(new_page_text)
            new_match = re.search(r"(?:Renewal cooldown|Renew in)\s+(\d{1,2}:\d{2}:\d{2})", new_page_text)
            if new_match:
                new_countdown = new_match.group(1)
                print(f"✅ 续期成功！新的倒计时: {new_countdown}")
                if new_expiry:
                    print(f"📅 新的到期日期: {new_expiry}")
                send_telegram_message(
                    format_notification(
                        "✅ 续期成功",
                        extra=f"⏱️ 可续期时间: {format_countdown(new_countdown)}后",
                        expiry_date=new_expiry or "（未获取到）"
                    )
                )
            else:
                if new_expiry and new_expiry != current_expiry:
                    print(f"✅ 续期成功，到期日期已更新为: {new_expiry}")
                    send_telegram_message(
                        format_notification(
                            "✅ 续期成功",
                            extra="到期日期已更新",
                            expiry_date=new_expiry
                        )
                    )
                else:
                    print("⚠️ 续期结果未知，到期日期未变化，请手动检查")
                    send_telegram_message(
                        format_notification(
                            "⚠️ 续期可能未成功",
                            extra="请登录后台检查",
                            expiry_date=current_expiry or "（未获取到）"
                        )
                    )

        else:
            if countdown_text:
                friendly = format_countdown(countdown_text)
                print(f"⏳ 未到续期时间，倒计时: {countdown_text} ({friendly})")
                send_telegram_message(
                    format_notification(
                        "⏳ 未到续期时间",
                        extra=f"⏱️ 可续期时间: {friendly}后",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )
            else:
                print("ℹ️ 未找到续期按钮或倒计时，状态未知")
                send_telegram_message(
                    format_notification(
                        "ℹ️ 无需续期",
                        extra="当前状态未知，请手动检查",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )

        print("🏁 脚本执行完毕")

if __name__ == "__main__":
    main()
