#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import json
import time
import socket
import subprocess
import requests
import re
import random
from seleniumbase import SB

# 从环境变量获取账号密码和 TG 配置
EMAIL        = os.environ.get("LUNES_EMAIL") or ""     # 登录邮箱（账号1）
PASSWORD     = os.environ.get("LUNES_PASSWORD") or ""  # 登录密码（账号1）
TG_CHAT_ID   = os.environ.get("TG_CHAT_ID") or ""      # chat id,可选
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""    # bot token,可选

# 账号2 环境变量（可选；不配置时自动跳过，行为与单账号版一致）
EMAIL1       = os.environ.get("LUNES_EMAIL1") or ""    # 登录邮箱（账号2）
PASSWORD1    = os.environ.get("LUNES_PASSWORD1") or "" # 登录密码（账号2）

# 🆕 Cookie 直通（优先于账号密码登录）：cf_clearance=xxx; session=yyy
COOKIE       = os.environ.get("LUNES_COOKIE") or ""    # 账号1 的 cookie
COOKIE1      = os.environ.get("LUNES_COOKIE1") or ""   # 账号2 的 cookie
# cookie 对应的浏览器 UA（可选；cf_clearance 有时绑定 UA，取 cookie 那个浏览器的 UA 填进来更稳）
COOKIE_UA    = os.environ.get("LUNES_COOKIE_UA") or ""

# 账号列表——收集「邮箱+密码齐全」或「cookie 存在」的账号，main 里依次执行
ACCOUNTS = []
if (EMAIL and PASSWORD) or COOKIE:
    ACCOUNTS.append({"name": "账号1", "email": EMAIL,  "password": PASSWORD,  "shot": "acc1", "flag": "🇺🇸", "cookie": COOKIE})
if (EMAIL1 and PASSWORD1) or COOKIE1:
    ACCOUNTS.append({"name": "账号2", "email": EMAIL1, "password": PASSWORD1, "shot": "acc2", "flag": "🇩🇪", "cookie": COOKIE1})

LOGIN_URL = "https://betadash.lunes.host/login?next=/"

PROXY_LOCAL  = "http://127.0.0.1:1081"   # sing-box 本地监听地址
PROXY_PORT   = 1081
SETUP_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "setup_proxy.sh")

# 邮箱掩码
def mask_email(email: str) -> str:
    if '@' in email:
        name, domain = email.split('@', 1)
        if len(name) > 4:
            return f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            return f"{name}@{domain}"
    else:
        return email[:2] + '****'

#  Telegram 推送
def send_tg_message(status_icon, status_text, extra_text="", email="", name="", flag="🇺🇸"):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("ℹ️ 未配置 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过 Telegram 推送。")
        return

    local_time = time.gmtime(time.time() + 8 * 3600)
    current_time_str = time.strftime("%Y-%m-%d %H:%M:%S", local_time)

    masked_email = mask_email(email)

    text = (
        f"{flag} Lunes 保活通知\n\n"
        f"{status_icon} {status_text}\n"
        f"👤 登录账户: {name} {masked_email}\n"
        f"⏱️ 登录时间: {current_time_str}"
    )
    if extra_text:
        text += f"\n\n{extra_text}"

    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TG_CHAT_ID, "text": text}

    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            print("📩 Telegram 通知发送成功！")
        else:
            print(f"  ⚠️ Telegram 通知发送失败: {r.text}")
    except Exception as e:
        print(f"  ⚠️ Telegram 通知发送异常: {e}")

# ============ 🆕 多节点代理管理 ============
# NODE_LINK 支持多行（一行一个节点）：
#   0 行        → 全部直连（原逻辑）
#   1 行        → 账号1、账号2 都走该节点
#   2 行        → 账号1 走第1行，账号2 走第2行
#   3 行及以上  → 只取前 2 行，多余忽略
def parse_node_links():
    raw = os.environ.get("NODE_LINK") or ""
    lines = [l.strip() for l in raw.splitlines() if l.strip()]
    if len(lines) > 2:
        print(f"ℹ️ NODE_LINK 共 {len(lines)} 行，只取前 2 行，其余忽略。")
    return lines[:2]

# 按账号序号分配节点，返回 (节点链接 or None, 展示标签)
def assign_node(nodes, idx):
    if not nodes:
        return None, "直连"
    if len(nodes) == 1:
        return nodes[0], "节点1"
    if idx < len(nodes):
        return nodes[idx], f"节点{idx + 1}"
    return nodes[-1], f"节点{len(nodes)}"

# setup_proxy.sh 支持的协议（2026-10 核对该脚本源码确认，不支持 ss://）
SUPPORTED_PROTOS = {"vless", "vmess", "trojan", "hysteria2", "hy2", "tuic", "anytls", "socks5", "socks"}

def node_proto(link: str) -> str:
    return link.split("://", 1)[0].split(":", 1)[0].strip().lower()

def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False

def stop_singbox():
    # 杀掉残留 sing-box，避免上一个账号的节点串到下一个账号
    subprocess.run(["pkill", "-f", "sing-box"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # 🆕 修改：等端口真正释放（最多 5 秒），避免新 sing-box 绑不上 1081
    for _ in range(10):
        if not _port_open(PROXY_PORT):
            return
        time.sleep(0.5)

# 🆕 新增：通过本地代理发真实请求，确认节点真的可用（仅端口通不算数）
def verify_proxy() -> bool:
    try:
        r = requests.get("https://api.ip.sb/ip",
                         proxies={"http": PROXY_LOCAL, "https": PROXY_LOCAL},
                         timeout=15)
        if r.status_code == 200:
            print(f"✅ 代理实测可用，出口 IP: {r.text.strip()}")
            return True
        print(f"⚠️ 代理实测返回 HTTP {r.status_code}")
    except Exception as e:
        print(f"⚠️ 代理实测失败: {e}")
    return False

def _print_file_tail(path: str, n: int = 20):
    try:
        with open(path, "r", errors="replace") as f:
            lines = f.readlines()
        for line in lines[-n:]:
            print(f"    {line.rstrip()}")
    except Exception:
        pass

# 🆕 新增：IPv4 强制重试——GitHub Actions runner 无 IPv6 出口，
#           hy2/tuic 等 UDP 节点域名若解析到 AAAA 会 dial 失败 (network is unreachable)。
#           做法：把配置里的服务器域名解析成 A 记录（IPv4 字面量）写回配置，自行重启 sing-box。
def retry_singbox_ipv4() -> bool:
    script_dir = os.path.dirname(SETUP_SCRIPT)
    cfg_path   = os.path.join(script_dir, "sing-box-config.json")
    bin_path   = os.path.join(script_dir, "sing-box")
    log_path   = os.path.join(script_dir, "sing-box.log")
    if not (os.path.exists(cfg_path) and os.path.exists(bin_path)):
        print("⚠️ 未找到 sing-box 配置或二进制，无法 IPv4 重试")
        return False
    try:
        with open(cfg_path) as f:
            conf = json.load(f)
    except Exception as e:
        print(f"⚠️ 读取 sing-box 配置失败: {e}")
        return False

    changed = False
    for ob in conf.get("outbounds", []):
        server = ob.get("server", "")
        if not server:
            continue
        # 已是 IPv4 字面量则无需改写
        try:
            socket.inet_pton(socket.AF_INET, server)
            continue
        except OSError:
            pass
        # IPv6 字面量在 Actions 上无路由，改不了
        try:
            socket.inet_pton(socket.AF_INET6, server)
            print(f"⚠️ 节点服务器是 IPv6 字面量 {server}，runner 无 IPv6 出口，无法重试")
            continue
        except OSError:
            pass
        try:
            ipv4 = socket.getaddrinfo(server, None, socket.AF_INET)[0][4][0]
        except OSError as e:
            print(f"⚠️ 解析 {server} 的 A 记录失败: {e}")
            continue
        print(f"🔧 强制 IPv4: {server} → {ipv4}")
        ob["server"] = ipv4   # tls.server_name 已在配置里是原域名/SNI，不受影响
        changed = True

    if not changed:
        print("⚠️ 配置无需改写（或改写失败），跳过重试")
        return False

    try:
        with open(cfg_path, "w") as f:
            json.dump(conf, f, indent=2)
    except Exception as e:
        print(f"⚠️ 写回配置失败: {e}")
        return False

    stop_singbox()
    print("🔧 以 IPv4 配置重启 sing-box...")
    try:
        log_file = open(log_path, "w")
        subprocess.Popen([bin_path, "run", "-c", cfg_path],
                         cwd=script_dir, stdout=log_file, stderr=subprocess.STDOUT,
                         start_new_session=True)
    except Exception as e:
        print(f"⚠️ 重启 sing-box 失败: {e}")
        return False

    for _ in range(10):
        if _port_open(PROXY_PORT):
            break
        time.sleep(1)
    else:
        print("❌ IPv4 重试后端口未监听，sing-box.log 末尾：")
        _print_file_tail(log_path)
        return False

    for _ in range(3):
        if verify_proxy():
            print("✅ IPv4 强制重试成功")
            return True
        time.sleep(2)
    print("❌ IPv4 重试后代理仍不可用，sing-box.log 末尾：")
    _print_file_tail(log_path)
    return False

def start_singbox(node_link: str) -> bool:
    # 🆕 新增：前置协议校验——setup_proxy.sh 不支持 ss:// 等协议，直接判失败，不白跑 1~3 分钟
    proto = node_proto(node_link)
    print(f"🔎 节点协议: {proto}")
    if proto not in SUPPORTED_PROTOS:
        print(f"❌ setup_proxy.sh 不支持协议 [{proto}]（支持: vless/vmess/trojan/hysteria2/tuic/anytls/socks5），本账号降级直连")
        return False

    stop_singbox()
    if not os.path.exists(SETUP_SCRIPT):
        print(f"⚠️ 未找到 {SETUP_SCRIPT}，无法启动代理")
        return False
    env = os.environ.copy()
    env["NODE_LINK"] = node_link   # 只把本账号分到的那一行传给安装脚本
    print("🔗 启动 sing-box 代理...")

    # 🆕 修改：捕获脚本输出并检查返回码——失败时把脚本输出和 sing-box.log 打出来，排查不再抓瞎
    try:
        proc = subprocess.run(["bash", SETUP_SCRIPT], env=env, timeout=240,
                              capture_output=True, text=True)
        script_out = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        print("❌ setup_proxy.sh 执行超时（240s）")
        return False
    except Exception as e:
        print(f"⚠️ setup_proxy.sh 执行异常: {e}")
        return False

    if proc.returncode != 0:
        print(f"❌ setup_proxy.sh 返回码 {proc.returncode}，脚本输出如下：")
        for line in script_out.strip().splitlines()[-25:]:
            print(f"    {line}")
        log_path = os.path.join(os.path.dirname(SETUP_SCRIPT), "sing-box.log")
        if os.path.exists(log_path):
            print("  ---- sing-box.log 末尾 ----")
            _print_file_tail(log_path)
        # 🆕 新增：UDP 节点解析到 IPv6 是 Actions 上最常见的死法，强制 IPv4 重试一次
        print("🔧 尝试强制 IPv4 重试（Actions 无 IPv6 出口，UDP 节点解析到 AAAA 会 network unreachable）...")
        if retry_singbox_ipv4():
            return True
        return False

    # 轮询等待本地端口就绪（脚本返回 0 时 sing-box 已在后台运行，正常应立即可通）
    for _ in range(10):
        if _port_open(PROXY_PORT):
            print(f"✅ sing-box 已就绪 (127.0.0.1:{PROXY_PORT})")
            # 🆕 新增：端口通不代表节点可用，再发真实代理请求实测
            if verify_proxy():
                return True
            print("❌ 代理端口已监听但实测不通（节点可能已失效）")
            return False
        time.sleep(1)
    print(f"⚠️ 等待 sing-box 端口 {PROXY_PORT} 超时")
    return False
# ============ 多节点代理管理 END ============

#  js注入脚本
_EXPAND_JS = """
(function() {
    var ts = document.querySelector('input[name="cf-turnstile-response"]');
    if (!ts) return 'no-turnstile';
    var el = ts;
    for (var i = 0; i < 20; i++) {
        el = el.parentElement;
        if (!el) break;
        var s = window.getComputedStyle(el);
        if (s.overflow === 'hidden' || s.overflowX === 'hidden' || s.overflowY === 'hidden')
            el.style.overflow = 'visible';
        el.style.minWidth = 'max-content';
    }
    document.querySelectorAll('iframe').forEach(function(f){
        if (f.src && f.src.includes('challenges.cloudflare.com')) {
            f.style.width = '300px'; f.style.height = '65px';
            f.style.minWidth = '300px';
            f.style.visibility = 'visible'; f.style.opacity = '1';
        }
    });
    return 'done';
})()
"""

_EXISTS_JS = """
(function(){
    return document.querySelector('input[name="cf-turnstile-response"]') !== null;
})()
"""

_SOLVED_JS = """
(function(){
    var i = document.querySelector('input[name="cf-turnstile-response"]');
    return !!(i && i.value && i.value.length > 20);
})()
"""

_COORDS_JS = """
(function(){
    var iframes = document.querySelectorAll('iframe');
    for (var i = 0; i < iframes.length; i++) {
        var src = iframes[i].src || '';
        if (src.includes('cloudflare') || src.includes('turnstile') || src.includes('challenges')) {
            var r = iframes[i].getBoundingClientRect();
            if (r.width > 0 && r.height > 0)
                return {cx: Math.round(r.x + 30), cy: Math.round(r.y + r.height / 2)};
        }
    }
    var inp = document.querySelector('input[name="cf-turnstile-response"]');
    if (inp) {
        var p = inp.parentElement;
        for (var j = 0; j < 5; j++) {
            if (!p) break;
            var r = p.getBoundingClientRect();
            if (r.width > 100 && r.height > 30)
                return {cx: Math.round(r.x + 30), cy: Math.round(r.y + r.height / 2)};
            p = p.parentElement;
        }
    }
    return null;
})()
"""

_WININFO_JS = """
(function(){
    return {
        sx: window.screenX || 0,
        sy: window.screenY || 0,
        oh: window.outerHeight,
        ih: window.innerHeight
    };
})()
"""

def js_fill_input(sb, selector: str, text: str):
    safe_text = text.replace('\\', '\\\\').replace('"', '\\"')
    sb.execute_script(f"""
    (function(){{
        var el = document.querySelector('{selector}');
        if (!el) return;
        var nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
        if (nativeInputValueSetter) {{
            nativeInputValueSetter.call(el, "{safe_text}");
        }} else {{
            el.value = "{safe_text}";
        }}
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }})()
    """)

# 🆕 修改：Turnstile 点击改为 UC 隐身流程 —— 点击瞬间断开 chromedriver，
#          避免 CF 在「CDP 已连接」状态评估请求（正是 600010/300030 失败的直接诱因）

_JS_MODE = {"expr": False}   # 仅作参考；不对时会自动切换

def js_eval(sb, body_or_expr: str):
    """在 SeleniumBase 里执行 JS 并取回值，兼容两套语义并自动纠错：
      A) CDP Runtime.evaluate（表达式语义）：脚本是一个表达式，顶层不能写 return；
      B) WebDriver execute_script（脚本体语义）：顶层必须写 return。
    同一进程在 disconnect/reconnect 前后语义可能切换，所以不依赖一次性探测：
    先按上次成功的形态试，拿不到值再换另一种形态。两条路都只试一次，绝不重复执行。"""
    text = body_or_expr.strip()
    if text.startswith("return"):
        forms = [(text, _JS_MODE["expr"])]
    else:
        expr_form = text                    # A：裸表达式
        body_form = "return " + text        # B：补 return
        forms = [(expr_form, True), (body_form, False)]
        if not _JS_MODE["expr"]:
            forms.reverse()

    results = []
    for s, is_expr in forms:
        try:
            r = sb.execute_script(s)
        except Exception as e:
            results.append(e)
            continue
        if r is not None:
            _JS_MODE["expr"] = is_expr
            return r
        results.append(None)                # 跑通但值为空（可能是合法的 null）

    # 至少一种形态跑通了但值为空 → 合法的空结果（别抛）
    if any(x is None for x in results):
        return None
    # 全部是异常：抛第一个方便诊断
    for x in results:
        if isinstance(x, Exception):
            raise x
    return None

def _activate_window():
    # 取最大的可见 chrome 窗口（页面窗口，非弹窗/提示框）
    best, best_area = None, -1
    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls],
                               capture_output=True, text=True, timeout=3)
            for w in [x for x in r.stdout.strip().split("\n") if x.strip()]:
                g = subprocess.run(["xdotool", "getwindowgeometry", "--shell", w],
                                   capture_output=True, text=True, timeout=3)
                ww = hh = 0
                for line in g.stdout.splitlines():
                    if line.startswith("WIDTH="):  ww = int(line.split("=")[1] or 0)
                    if line.startswith("HEIGHT="): hh = int(line.split("=")[1] or 0)
                if ww * hh > best_area:
                    best, best_area = w, ww * hh
        except Exception:
            pass
    if best:
        subprocess.run(["xdotool", "windowactivate", "--sync", best],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        time.sleep(0.2)

def _human_mouse_move(x: int, y: int):
    """像人一样把鼠标从当前位置移到 (x, y)：分步 + 轻微抖动 + 随机停顿。"""
    import random as _r
    cx, cy = x, y
    try:
        r = subprocess.run(["xdotool", "getmouselocation", "--shell"], capture_output=True, text=True, timeout=2)
        for line in r.stdout.splitlines():
            if line.startswith("X="): cx = int(line.split("=")[1] or x)
            if line.startswith("Y="): cy = int(line.split("=")[1] or y)
    except Exception:
        pass

    steps = _r.randint(10, 18)
    # ease-out: 先快后慢
    prev = (cx, cy)
    for i in range(1, steps + 1):
        t = i / steps
        e = 1 - (1 - t) ** 2
        nx = int(cx + (x - cx) * e + _r.uniform(-2.5, 2.5))
        ny = int(cy + (y - cy) * e + _r.uniform(-2.5, 2.5))
        try:
            subprocess.run(["xdotool", "mousemove", "--sync", str(nx), str(ny)],
                           timeout=2, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        time.sleep(_r.uniform(0.02, 0.06))
        prev = (nx, ny)
    # 落点微调，最后停在真实点上
    try:
        subprocess.run(["xdotool", "mousemove", "--sync", str(x), str(y)], timeout=2, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    time.sleep(_r.uniform(0.12, 0.28))

def _xdotool_click(x: int, y: int):
    """真实鼠标点击：激活窗口 → 近似人类轨迹移动 → 按下/抬起（中间有极短停顿）。"""
    _activate_window()
    _human_mouse_move(x, y)
    try:
        subprocess.run(["xdotool", "mousedown", "1"], timeout=2, stderr=subprocess.DEVNULL)
        time.sleep(__import__("random").uniform(0.04, 0.09))
        subprocess.run(["xdotool", "mouseup", "1"], timeout=2, stderr=subprocess.DEVNULL)
    except Exception:
        os.system(f"xdotool mousemove {x} {y} click 1 2>/dev/null")

def _install_ts_watcher(sb):
    """在页面里挂一个 postMessage 监听，把 Turnstile 的事件名/错误码记到 window.__tslog，
    失败时能把 CF 的 fail code 打出来（600010 / 110620 / 300030 等）。"""
    try:
        js_eval(sb,
            "(function(){if(window.__tslog)return 'ok';window.__tslog=[];"
            "window.addEventListener('message',function(e){try{var d=e.data;"
            "if(d&&d.source==='cloudflare-challenge'&&(d.event==='fail'||d.event==='complete'||d.event==='interactiveTimeout')){"
            "window.__tslog.push(d.event+(d.code?'('+d.code+')':''));}}catch(x){}},true);"
            "return 'ok';})()")
    except Exception:
        pass

def _ts_log_tail(sb, n=8) -> str:
    try:
        log = js_eval(sb, "(function(){return (window.__tslog||[]).slice(-%d).join(' , ');})()" % n)
        return str(log or "")
    except Exception:
        return ""

def _turnstile_token(sb) -> str:
    """读取当前 Turnstile token（先看官方 getResponse，再看兼容层隐藏域）"""
    try:
        api = js_eval(sb, "(function(){return (window.turnstile && window.turnstile.getResponse) "
                          "? String(window.turnstile.getResponse() || '') : '';})()") or ""
    except Exception:
        api = ""
    if len(api) > 20:
        return api
    try:
        val = js_eval(sb, "(function(){var i = document.querySelector('input[name=\"cf-turnstile-response\"]');"
                          "return i ? (i.value || '') : '';})()") or ""
    except Exception:
        val = ""
    return val if len(val) > 20 else ""

def _disconnect_cdp(sb):
    """断开 chromedriver（UC 隐身态）"""
    try:
        drv = sb.driver
        if hasattr(drv, "disconnect"):
            drv.disconnect()
    except Exception as e:
        print(f"⚠️ disconnect 失败: {e}")

def _reconnect_cdp(sb, timeout=2.0):
    """重连 chromedriver（恢复 selenium 控制）"""
    try:
        drv = sb.driver
        if hasattr(drv, "reconnect"):
            drv.reconnect(timeout)
    except Exception as e:
        print(f"⚠️ reconnect 失败: {e}")

def _page_state(sb):
    """返回 {hasEmail, hasTs, url, bodyHint}；读不到返回 {}。"""
    try:
        st = js_eval(sb,
            "(function(){var e=document.querySelector('input[name=\"email\"]');"
            "var t=document.querySelector('input[name=\"cf-turnstile-response\"]');"
            "var b=(document.body&&document.body.innerText||'').slice(0,60);"
            "return {hasEmail: !!e, hasTs: !!t, url: location.href.slice(0,120), hint: b};})()")
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}

def _ensure_login_tab(sb, need_ts=True, wait_sec=0) -> bool:
    """reconnect 后窗口/标签可能漂移：切回登录页标签。
    need_ts=True 时要求 Turnstile 隐藏域已出现（脚本异步初始化，可能需等）。
    wait_sec>0 时在判定失败前轮询等待（给异步加载留时间）。"""
    def ok(st):
        if not st.get("hasEmail"):
            return False
        return (not need_ts) or bool(st.get("hasTs"))

    deadline = time.time() + wait_sec
    while True:
        st = _page_state(sb)
        if ok(st):
            return True
        if time.time() >= deadline:
            break
        time.sleep(0.5)

    try:
        handles = sb.driver.window_handles
    except Exception:
        handles = []
    for h in handles:
        try:
            sb.driver.switch_to.window(h)
            if ok(_page_state(sb)):
                return True
        except Exception:
            continue

    st = _page_state(sb)
    print(f"  ℹ️ 当前页面: {st.get('url', '?')} | hasEmail={st.get('hasEmail')} hasTs={st.get('hasTs')} body={st.get('hint','')[:40]!r}")
    return False

def _turnstile_rect_js() -> str:
    """定位 Turnstile 组件容器（闭封 shadow 里的 iframe 查不到，只能量外层 .g-recaptcha /
    隐藏域祖先的 rect）。返回视口坐标 {x,y,w,h}；并给出 elementFromPoint 命中信息用于安全检查。"""
    return """
    (function(){
        var cands = [];
        var g = document.querySelector('.g-recaptcha');
        if (g) cands.push(g);
        var c = document.querySelector('.cf-turnstile, [class*="turnstile"], [id*="turnstile"]');
        if (c) cands.push(c);
        var inp = document.querySelector('input[name="cf-turnstile-response"]');
        if (inp) {
            var p = inp;
            for (var j = 0; j < 6 && p; j++) { cands.push(p); p = p.parentElement; }
        }
        for (var i = 0; i < cands.length; i++) {
            var r = cands[i].getBoundingClientRect();
            if (r.width > 50 && r.height > 20) {
                var cx = r.x + 30, cy = r.y + r.height / 2;
                var hit = document.elementFromPoint(cx, cy);
                var inG = !!(g && hit && (hit === g || g.contains(hit))) || !!(g && hit && hit.contains && hit.contains(g));
                return {x: r.x, y: r.y, w: r.width, h: r.height,
                        hit: hit ? (hit.tagName + '.' + String(hit.className).slice(0, 24)) : null,
                        hitInWidget: inG};
            }
        }
        return null;
    })()
    """

def _click_turnstile(sb, email="", password="") -> bool:
    try:
        rect = js_eval(sb, _turnstile_rect_js())
    except Exception as e:
        print(f"⚠️ 获取 Turnstile 坐标失败: {e}")
        return False
    if not rect:
        print("⚠️ 无法定位 Turnstile 坐标（组件不在当前页？）")
        print(f"   诊断: {_page_state(sb)}")
        return False

    # 视口坐标 → 屏幕坐标：用 WebDriver 的窗口矩形（可信）而不是 JS screenX/screenY
    # （xvfb 无窗口管理器时两者可能不一致，这是上一轮点到提交按钮的元凶）
    try:
        win = sb.driver.get_window_rect()
    except Exception:
        try:
            win = sb.get_window_rect()
        except Exception:
            win = {"x": 0, "y": 0, "width": 1280, "height": 840}
    try:
        inner_h = js_eval(sb, "(function(){return window.innerHeight || 0;})()") or 0
    except Exception:
        inner_h = 0

    cx = rect["x"] + 30
    cy = rect["y"] + rect["h"] / 2
    if inner_h:
        ax = int(win["x"] + cx)
        ay = int(win["y"] + win["height"] - inner_h + cy)
    else:
        ax = int(win["x"] + cx)
        ay = int(win["y"] + cy)

    print(f"🖱️ 尝试点击 Turnstile ({ax}, {ay})  [rect={rect['x']:.0f},{rect['y']:.0f},{rect['w']:.0f}x{rect['h']:.0f} "
          f"hit={rect.get('hit')} inWidget={rect.get('hitInWidget')} win={win.get('x')},{win.get('y')},{win.get('width')}x{win.get('height')} inner={inner_h:.0f}]")

    # 安全检查：落点必须仍在组件容器内；否则宁可不点，避免点到提交按钮把表单发出去
    if rect.get("hitInWidget") is False:
        print("⚠️ 落点不在 Turnstile 容器内（命中了别的元素），放弃本次点击")
        return False

    # ★ 关键：先断开 CDP，再真实点击，CF 评估时看不到自动化连接
    _disconnect_cdp(sb)
    try:
        _xdotool_click(ax, ay)
        time.sleep(random.uniform(4.0, 5.8))   # 给 CF 评估留足时间（期间 CDP 保持断开）
    finally:
        _reconnect_cdp(sb, timeout=2.0)

    return True

def _recover_after_click(sb, email="", password="") -> bool:
    """点击后如果页面被踢回登录页/清掉组件（例如误触提交得到 400 页），
    重新打开登录页并回填账密，让下一次尝试有东西可点。"""
    st = _page_state(sb)
    hint = (st.get("hint") or "")
    if "Complete the login verification" in hint:
        print("⚠️ 页面提示『Complete the login verification and try again』—— 说明点击误提交了表单（没拿到 token）")
    if _ensure_login_tab(sb, need_ts=False):
        # 页面还在登录表单上，但组件可能没了：等一会儿看会不会加载出来
        if _ensure_login_tab(sb, need_ts=True, wait_sec=6):
            return True
    else:
        print(f"⚠️ 点击后页面状态异常（url={st.get('url','?')} body={hint[:50]!r}），重新打开登录页")
    try:
        sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=5)
        try:
            sb.wait_for_element('input[name="email"]', timeout=15)
        except Exception:
            time.sleep(3)
        try:
            js_fill_input(sb, 'input[name="email"]', email or "")
            js_fill_input(sb, 'input[name="password"]', password or "")
            _install_ts_watcher(sb)
        except Exception:
            pass
        return _ensure_login_tab(sb, need_ts=True, wait_sec=8)
    except Exception as e:
        print(f"⚠️ 重新打开登录页失败: {e}")
        return False

def handle_turnstile(sb, email="", password="") -> bool:
    print("🔍 处理 Cloudflare Turnstile 验证...")
    time.sleep(2)

    if js_eval(sb, _SOLVED_JS) or _turnstile_token(sb):
        print("✅ 已静默通过")
        return True

    for _ in range(2):
        try: js_eval(sb, _EXPAND_JS)
        except Exception: pass
        time.sleep(0.5)

    # 部分情况：展开组件后 CF 会静默自行通过，先给 3~5 秒
    for _ in range(5):
        time.sleep(1)
        if js_eval(sb, _SOLVED_JS) or _turnstile_token(sb):
            print("✅ 展开后静默通过")
            return True

    # 需要人工点选：最多 4 次（每次点击间隔拉长、不连点，避免触发 110620，
    # 且每次点击都经过 disconnect 隐身流程）
    for attempt in range(4):
        if js_eval(sb, _SOLVED_JS) or _turnstile_token(sb):
            print(f"✅ Turnstile 通过（第 {attempt + 1} 次尝试）")
            return True
        if not _ensure_login_tab(sb, need_ts=True, wait_sec=8):
            if not _recover_after_click(sb, email, password):
                break
        try: js_eval(sb, _EXPAND_JS)
        except Exception: pass
        time.sleep(0.3)

        clicked = _click_turnstile(sb, email, password)
        if not clicked:
            time.sleep(2)
            continue

        for _ in range(6):
            time.sleep(0.5)
            if js_eval(sb, _SOLVED_JS) or _turnstile_token(sb):
                print(f"✅ Turnstile 通过（第 {attempt + 1} 次尝试）")
                return True

        # 点击后失败：可能页面被踢回/表单被误提交，尝试恢复登录页再重试
        ts_tail = _ts_log_tail(sb)
        print(f"  ⚠️ 第 {attempt + 1} 次未通过，等待后重试..." + (f"  [TS事件: {ts_tail}]" if ts_tail else ""))
        # 连续失败多半是 Turnstile 实例已进入失败态：重开登录页拿一个全新挑战（并重装 watcher）
        try:
            sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=5)
            try:
                sb.wait_for_element('input[name="email"]', timeout=15)
            except Exception:
                time.sleep(3)
            js_fill_input(sb, 'input[name="email"]', email or "")
            js_fill_input(sb, 'input[name="password"]', password or "")
            _install_ts_watcher(sb)
        except Exception as e:
            print(f"  ⚠️ 重开登录页失败: {e}")
            if not _recover_after_click(sb, email, password):
                pass
        time.sleep(3)

    print("  ❌ Turnstile 4 次均失败")
    return False

def login(sb, email: str, password: str, shot: str) -> bool:
    print(f"🌐 打开登录页面: {LOGIN_URL}")
    sb.uc_open_with_reconnect(LOGIN_URL, reconnect_time=5)
    time.sleep(6)

    print("⏳ 等待 Cloudflare 验证通过...")
    cf_passed = False
    for i in range(30):
        page_src = sb.get_page_source() or ""
        if 'input[name="email"]' in page_src.lower() or 'name="email"' in page_src.lower():
            cf_passed = True
            print(f"✅ Cloudflare 验证已通过（{i+1}s）")
            break
        time.sleep(1)
    if not cf_passed:
        print("⚠️ Cloudflare 验证可能未通过，继续尝试...")

    try:
        sb.wait_for_element('input[name="email"]', timeout=15)
    except Exception:
        try:
            sb.wait_for_element('input[name="Email"]', timeout=5)
        except Exception:
            print("❌ 页面未加载出登录表单")
            cur_url = sb.get_current_url()
            page_title = sb.get_title() or ""
            print(f"  当前 URL: {cur_url}")
            print(f"  当前标题: {page_title}")
            sb.save_screenshot(f"login_load_fail_{shot}.png")
            return False

    _install_ts_watcher(sb)

    print("🍪 关闭可能的 Cookie 弹窗...")
    try:
        for btn in sb.find_elements("button"):
            if "Accept" in (btn.text or ""):
                btn.click()
                time.sleep(0.5)
                break
    except Exception:
        pass

    print(f"📧 填写邮箱...")
    js_fill_input(sb, 'input[name="email"]', email)
    time.sleep(0.3)

    print("🔑 填写密码...")
    js_fill_input(sb, 'input[name="password"]', password)
    time.sleep(1)

    if js_eval(sb, _EXISTS_JS):
        if not handle_turnstile(sb, email, password):
            print("❌ 登录界面的 Turnstile 验证失败")
            sb.save_screenshot(f"login_turnstile_fail_{shot}.png")
            return False
    else:
        print("ℹ️ 未检测到 Turnstile")

    print("🖱️ 点击登录按钮提交登录...")
    sb.click('button[type="submit"]')

    print("⏳ 等待登录跳转...")
    for _ in range(12):
        time.sleep(1)
        cur_url = sb.get_current_url().split('?')[0].lower()
        page_title = sb.get_title() or ""
        if cur_url.startswith("https://betadash.lunes.host") or "Lunes host | Account page" in page_title.lower():
            break

    cur_url = sb.get_current_url().split('?')[0].lower()
    page_title = sb.get_title() or ""
    if "login" not in cur_url and "account" in page_title.lower():
        print(f"✅ 登录成功！(URL: {sb.get_current_url()}, Title: {page_title})")
        return True

    print(f"❌ 登录失败，页面未跳转到账户页。(URL: {sb.get_current_url()}, Title: {page_title})")
    sb.save_screenshot(f"login_failed_{shot}.png")
    return False

# 访问服务器页面
def visit_server(sb) -> (bool, dict):
    print("🔍 正在查找服务器卡片...")
    try:
        sb.wait_for_element('a.server-card', timeout=15)
    except Exception:
        print("❌ 未找到服务器卡片（可能没有服务器）")
        return False, {"error": "未找到服务器卡片，可能账户无服务器"}

    cards = sb.find_elements('a.server-card')
    if not cards:
        return False, {"error": "未找到服务器卡片"}

    card = cards[0]
    href = card.get_attribute('href')
    if not href:
        return False, {"error": "卡片缺少 href 属性"}

    match = re.search(r'/servers/(\d+)', href)
    if not match:
        # 🆕 修改：日志脱敏，href 细节只进 TG 推送
        return False, {"error": "无法从卡片 href 解析服务器 ID",
                       "error_tg": f"无法从 href 解析服务器 ID: {href}"}
    server_id = match.group(1)

    # 🆕 修改：日志脱敏——Actions 日志不打印服务器 ID/名称（防平台识别拉黑），TG 推送仍带完整信息
    print("🖱️ 点击服务器卡片")
    card.click()
    time.sleep(3)

    expected_url_prefix = f"https://betadash.lunes.host/servers/{server_id}"
    for _ in range(10):
        cur_url = sb.get_current_url().split('?')[0]
        if cur_url == expected_url_prefix:
            break
        time.sleep(1)
    else:
        # error 给日志用（脱敏）；error_tg 给推送用（含当前 URL，便于排查）
        return False, {"server_id": server_id,
                       "error": "跳转后 URL 不匹配",
                       "error_tg": f"跳转后 URL 不匹配，当前: {sb.get_current_url()}"}

    page_title = sb.get_title() or ""
    server_name = ""
    if "Server " in page_title:
        server_name = page_title.split("Server ", 1)[-1].strip()
    else:
        server_name = f"ID {server_id}"

    print("✅ 成功访问服务器")
    return True, {"server_id": server_id, "server_name": server_name}

# 🆕 修改：单账号流程新增 node_link / proxy_label 入参——
#           启动浏览器前先用本账号分到的节点重启 sing-box，结束后再杀掉
def _export_cookie_string(sb) -> str:
    """从浏览器导出 betadash.lunes.host 的 cookie 串（cf_clearance=...; session=...）。"""
    cookies = []
    try:
        if hasattr(sb, "get_cookies"):
            cookies = sb.get_cookies() or []
        if not cookies:
            cookies = sb.driver.get_cookies() or []
    except Exception:
        try:
            cookies = sb.driver.get_cookies() or []
        except Exception:
            cookies = []
    want = {"cf_clearance", "session"}
    parts = []
    for c in cookies or []:
        n = c.get("name", "")
        if n in want and c.get("value"):
            parts.append(f"{n}={c['value']}")
    # 如果浏览器里有别的名字的会话 cookie（比如 session 换名），也一并带上，方便排查
    if not parts:
        parts = [f"{c.get('name')}={c.get('value')}" for c in (cookies or []) if c.get("name")]
    return "; ".join(parts)

def browser_cookie_login(sb, cookie_str: str) -> bool:
    """浏览器里注入 cookie 后访问账号页：cookie 有效时不需要过 Turnstile。
    返回 True 表示已进入登录态（后续直接 visit_server 即可）。"""
    cookies = _parse_cookie_header(cookie_str)
    if not cookies:
        return False
    try:
        sb.uc_open_with_reconnect("https://betadash.lunes.host/", reconnect_time=5)
        time.sleep(2)
    except Exception as e:
        print(f"⚠️ browser_cookie_login 打开首页失败: {e}")
        return False

    try:
        for k, v in cookies.items():
            try:
                sb.add_cookie({"name": k, "value": v, "domain": "betadash.lunes.host", "path": "/"})
            except Exception:
                sb.driver.add_cookie({"name": k, "value": v, "domain": "betadash.lunes.host", "path": "/"})
    except Exception as e:
        print(f"⚠️ 注入 cookie 失败: {e}")
        return False

    try:
        sb.uc_open_with_reconnect("https://betadash.lunes.host/", reconnect_time=5)
        time.sleep(3)
    except Exception as e:
        print(f"⚠️ 注入 cookie 后打开账号页失败: {e}")
        return False

    cur = ""
    try:
        cur = (sb.get_current_url() or "")
    except Exception:
        pass
    if "/login" in cur:
        print(f"ℹ️ 注入 cookie 后仍被踢到登录页（{cur[:80]}），cookie 无效")
        return False

    # 看页面里有没有 server-card
    try:
        if sb.is_element_present("a.server-card"):
            print("✅ 注入 cookie 有效，已进入账号页")
            return True
    except Exception:
        pass
    try:
        title = sb.get_title() or ""
        if "account" in title.lower():
            print(f"✅ 注入 cookie 有效（title={title[:40]}）")
            return True
    except Exception:
        pass
    print(f"ℹ️ 注入 cookie 后页面不像已登录（url={cur[:80]}）")
    return False

# ============ 🆕 Cookie 直通（不走浏览器/Turnstile） ============
BASE_URL = "https://betadash.lunes.host"
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

def _parse_cookie_header(cookie_str: str) -> dict:
    """把 "cf_clearance=xxx; session=yyy" 解析成 dict。"""
    out = {}
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out

def cookie_renew(cookie_str: str, proxy_url: str = None) -> (str, str):
    """用 cookie 访问账号页 + 服务器页完成续期。
    返回 (status, detail)，status ∈ {"ok", "invalid", "cf_blocked", "error"}。"""
    cookies = _parse_cookie_header(cookie_str)
    if not cookies:
        return "invalid", "cookie 为空或格式不对（应为 cf_clearance=..; session=..）"

    s = requests.Session()
    s.headers.update({
        "User-Agent": COOKIE_UA or DEFAULT_UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    for k, v in cookies.items():
        s.cookies.set(k, v, domain="betadash.lunes.host", path="/")

    proxies = None
    if proxy_url:
        proxies = {"http": proxy_url, "https": proxy_url}

    try:
        r = s.get(BASE_URL + "/", proxies=proxies, timeout=25, allow_redirects=True)
    except Exception as e:
        return "error", f"请求账号页失败: {e}"

    text = r.text or ""
    low = text.lower()
    # 先在「是否被踢回登录页」上判定：正常登录页也带 CF 的 jsd 脚本（challenge-platform），不能误判成被拦
    if "/login" in (r.url or "") or "name=\"password\"" in low:
        return "invalid", f"被重定向到登录页（HTTP {r.status_code}），cookie 已失效"
    # 真正的 CF 拦截页特征（Turnstile/Managed Challenge）
    if r.status_code == 403 or "just a moment" in low or "cf-challenge" in low or "performing security verification" in low or "verify you are human" in low or "attention required" in low:
        return "cf_blocked", f"HTTP {r.status_code}，被 Cloudflare 拦了（cookie 的 IP/UA 与当前出口不一致？）"
    if r.status_code != 200:
        return "error", f"账号页返回 HTTP {r.status_code}"

    # 登录态判断：有服务器卡片 或 页面出现账户特征
    m = re.search(r'/servers/(\d+)', text)
    if not m:
        if any(k in low for k in ("log out", "logout", "sign out", "account")):
            return "ok", "已登录（未找到服务器卡片，可能无服务器）"
        return "invalid", "页面内容不像已登录的账户页"

    server_id = m.group(1)
    try:
        r2 = s.get(f"{BASE_URL}/servers/{server_id}", proxies=proxies, timeout=25, allow_redirects=True)
    except Exception as e:
        return "error", f"访问服务器页失败: {e}"
    if r2.status_code == 403:
        return "cf_blocked", f"服务器页 HTTP 403（Cloudflare 拦截）"
    if "/login" in (r2.url or ""):
        return "invalid", "访问服务器页时被踢回登录页，cookie 失效"
    if r2.status_code != 200:
        return "error", f"服务器页返回 HTTP {r2.status_code}"

    title_m = re.search(r"<title>(.*?)</title>", r2.text or "", re.S | re.I)
    title = (title_m.group(1).strip() if title_m else "")
    return "ok", f"已访问服务器 {server_id}（title={title[:40]}）"

# ============ Cookie 直通 END ============

def run_account(base_kwargs, acc, node_link, proxy_label) -> bool:
    name = acc["name"]
    print("\n" + "#" * 25)
    print(f"   Lunes 自动登录续期 - {name}")
    print("#" * 25)

    sb_kwargs = dict(base_kwargs)   # 🆕 复制一份，避免代理配置串到其他账号

    # 🆕 新增：按节点启动本账号专属代理；启动失败则降级直连
    programmatic_proxy = None
    if node_link:
        print(f"🌐 {name} 分配出口: {proxy_label}")
        if start_singbox(node_link):
            sb_kwargs["proxy"] = PROXY_LOCAL
            programmatic_proxy = PROXY_LOCAL
        else:
            proxy_label = f"{proxy_label}(启动失败,降级直连)"
            print(f"⚠️ {name} 代理启动失败，本账号走直连")
    else:
        print(f"🌐 {name} 未分配节点，直连访问")

    # ============ 🆕 第一优先：Cookie 直通（不走浏览器，绕开 Turnstile） ============
    cookie_str = acc.get("cookie") or ""
    if cookie_str:
        print(f"🍪 {name} 有 cookie，先尝试 cookie 直通...")
        st, detail = cookie_renew(cookie_str, programmatic_proxy)
        print(f"   cookie 结果: [{st}] {detail}")
        if st != "ok" and programmatic_proxy:
            # cookie 可能是按直连 IP/其它出口取到的：代理走不通再试直连
            print("   cookie 走代理未通过，再试直连...")
            st2, detail2 = cookie_renew(cookie_str, None)
            print(f"   cookie(直连) 结果: [{st2}] {detail2}")
            if st2 == "ok":
                st, detail = st2, detail2
        if st == "ok":
            extra = (f"方式: Cookie 直通（免 Turnstile）\n"
                     f"🌐 出口: {proxy_label}\n"
                     f"详情: {detail}")
            send_tg_message("✅", "续期成功", extra, email=acc.get("email",""), name=name, flag=acc["flag"])
            if node_link:
                stop_singbox()
            return True
        print(f"⚠️ {name} cookie 不通（{st}），回退到账号密码登录...")
    else:
        print(f"ℹ️ {name} 未配置 cookie，走账号密码登录")

    try:
        with SB(**sb_kwargs) as sb:
            print("✅ 浏览器已启动")
            try:
                sb.open("https://api.ip.sb/ip")
                print(f"🌐 当前出口真实 IP: {sb.get_text('body')}")
            except Exception:
                pass

            # 🆕 cookie 存在但 requests 直通没成功（如被 CF 拦）→ 先在浏览器里注入 cookie 试，不行再走账密登录
            logged_in = False
            if cookie_str:
                print(f"🧪 {name} 浏览器注入 cookie 尝试登录态...")
                if browser_cookie_login(sb, cookie_str):
                    logged_in = True
                else:
                    print(f"⚠️ {name} 浏览器注入 cookie 也不行，回退账号密码登录...")

            if not logged_in and not (acc.get("email") and acc.get("password")):
                print(f"❌ {name} 既没有有效 cookie 也没有邮箱密码可用于登录")
                send_tg_message("❌", "登录失败", f"cookie 无效且缺少邮箱密码\n🌐 出口: {proxy_label}",
                                email=acc.get("email",""), name=name, flag=acc["flag"])
                return False

            if logged_in or login(sb, acc.get("email",""), acc.get("password",""), acc["shot"]):
                # 🆕 登录成功后把有效 cookie 导出，方便下次直接 Cookie 直通（不用再面对 Turnstile）
                new_cookie = _export_cookie_string(sb)
                if new_cookie:
                    print(f"🍪 已获取新 cookie（请更新 secret）：{new_cookie}")
                success, info = visit_server(sb)
                if success:
                    extra = (f"服务器: {info['server_name']}\n"
                             f"ID: {info['server_id']}\n"
                             f"🌐 出口: {proxy_label}")
                    if new_cookie:
                        extra += f"\n\n🍪 新cookie（请更新 secret）:\n{new_cookie}"
                    send_tg_message("✅", "续期成功", extra, email=acc["email"], name=name, flag=acc["flag"])
                    return True
                else:
                    error_msg = info.get('error', '未知错误')
                    print(f"❌ 访问服务器失败: {error_msg}")   # 日志只打脱敏版
                    extra = f"错误: {info.get('error_tg', error_msg)}"   # 🆕 推送用详细版
                    if 'server_id' in info:
                        extra += f"\n服务器ID: {info['server_id']}"
                    extra += f"\n🌐 出口: {proxy_label}"
                    send_tg_message("❌", "续期失败", extra, email=acc["email"], name=name, flag=acc["flag"])
                    return False
            else:
                print(f"\n❌ {name} 登录失败，终止该账号后续续期操作。")
                send_tg_message("❌", "登录失败", f"🌐 出口: {proxy_label}",
                                email=acc["email"], name=name, flag=acc["flag"])
                return False
    except Exception as e:
        print(f"❌ {name} 执行出现异常: {e}")
        send_tg_message("❌", "执行异常", f"错误: {e}\n🌐 出口: {proxy_label}",
                        email=acc["email"], name=name, flag=acc["flag"])
        return False
    finally:
        # 🆕 新增：无论成败，杀掉本账号的 sing-box，避免节点串号
        if node_link:
            stop_singbox()

def main():
    sb_kwargs = {"uc": True, "headless": False}

    # 🆕 修改：代理来源改为解析 NODE_LINK 多行节点（优先级最高）
    nodes = parse_node_links()
    if nodes:
        print(f"🔗 NODE_LINK 检测到 {len(nodes)} 个有效节点。")
    else:
        # 兼容旧逻辑：外部已自行在 1081 起好代理时，可用 IS_PROXY=true 挂载
        is_proxy = os.environ.get("IS_PROXY", "false").lower() == "true"
        if is_proxy:
            print(f"🔗 未配置 NODE_LINK，沿用 IS_PROXY 旧逻辑: {PROXY_LOCAL}")
            sb_kwargs["proxy"] = PROXY_LOCAL
        else:
            print("🌐 未配置 NODE_LINK 代理，直连访问")

    if not ACCOUNTS:
        print("❌ 未配置任何账号（LUNES_EMAIL/LUNES_PASSWORD 与 LUNES_COOKIE 均为空），退出。")
        return

    print(f"📋 共配置 {len(ACCOUNTS)} 个账号，依次执行。")

    results = []
    for idx, acc in enumerate(ACCOUNTS):
        node, label = assign_node(nodes, idx)   # 🆕 每个账号领自己的节点
        ok = run_account(sb_kwargs, acc, node, label)
        results.append((acc["name"], ok))
        if idx < len(ACCOUNTS) - 1:
            wait_seconds = random.randint(60, 180)
            print(f"\n⏳ 随机等待 {wait_seconds} 秒（约 {wait_seconds / 60:.1f} 分钟）后执行下一账号，避免多账号行为过于规律...")
            time.sleep(wait_seconds)

    print("\n" + "=" * 40)
    print("📊 全部账号执行完毕：")
    for name, ok in results:
        print(f"  {'✅' if ok else '❌'} {name}")
    print("=" * 40)

if __name__ == "__main__":
    main()
