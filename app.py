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
import seleniumbase
from seleniumbase import SB

# 从环境变量获取账号密码和 TG 配置
EMAIL        = os.environ.get("LUNES_EMAIL") or ""     # 登录邮箱（账号1）
PASSWORD     = os.environ.get("LUNES_PASSWORD") or ""  # 登录密码（账号1）
TG_CHAT_ID   = os.environ.get("TG_CHAT_ID") or ""      # chat id,可选
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""    # bot token,可选

# 账号2 环境变量（可选；不配置时自动跳过，行为与单账号版一致）
EMAIL1       = os.environ.get("LUNES_EMAIL1") or ""    # 登录邮箱（账号2）
PASSWORD1    = os.environ.get("LUNES_PASSWORD1") or "" # 登录密码（账号2）

# Cookie 会话（可选，强烈推荐）：手动登录后从浏览器复制的整串 Cookie 请求头。
# 配置后优先用 Cookie 直接访问服务器页续期，完全绕开 Turnstile；
# Cookie 过期则回退浏览器登录。Cookie 等同登录凭证，只放 GitHub Secrets。
COOKIE       = os.environ.get("LUNES_COOKIE") or ""    # 账号1 Cookie（整串，含 session 与 cf_clearance）
COOKIE1      = os.environ.get("LUNES_COOKIE1") or ""   # 账号2 Cookie
# cf_clearance 绑定签发时的浏览器 UA，脚本 UA 必须和手动登录时一致；
# 从浏览器请求头里复制 User-Agent 整串填到 LUNES_UA / LUNES_UA1（可选但推荐）
COOKIE_UA    = os.environ.get("LUNES_UA") or ""
COOKIE_UA1   = os.environ.get("LUNES_UA1") or ""

# 账号列表——只收集「邮箱+密码都齐全」的账号，main 里依次执行
ACCOUNTS = []
if EMAIL and PASSWORD:
    ACCOUNTS.append({"name": "账号1", "email": EMAIL,  "password": PASSWORD,  "shot": "acc1", "flag": "🇺🇸", "cookie": COOKIE, "ua": COOKIE_UA})
if EMAIL1 and PASSWORD1:
    ACCOUNTS.append({"name": "账号2", "email": EMAIL1, "password": PASSWORD1, "shot": "acc2", "flag": "🇩🇪", "cookie": COOKIE1, "ua": COOKIE_UA1})

LOGIN_URL = "https://betadash.lunes.host/login?next=/"

PROXY_LOCAL  = "http://127.0.0.1:1081"   # sing-box 本地监听地址（requests 用）
PROXY_SB     = "127.0.0.1:1081"          # SB proxy 参数用 host:port 格式，不要带 http:// 前缀
EXIT_TZ      = ""                        # verify_proxy() 查到的出口时区，启动浏览器前对齐 TZ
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

def _mask_ip(ip: str) -> str:
    parts = ip.split(".")
    if len(parts) == 4:
        return ".".join(parts[:2] + ["*", "*"])
    return ip[:12] + "…"

# 🆕 修复：旧版用 api.ip.sb 可能拿到 IPv6，和浏览器实际 IPv4 出口对不上，
#           日志看着像代理没生效（账号1 实测 v6、浏览器 v4；账号2 两个 v4 还不一样）。
#           改用 IPv4-only 接口采样 3 次，顺带发现节点出口轮换：
#           Turnstile 挑战与登录提交若落在不同 IP，600010 概率大增。
#           仓库是公开的，Actions 日志谁都能看，出口 IP 打码再打印。
def verify_proxy() -> bool:
    ips = []
    for i in range(3):
        try:
            r = requests.get("https://api.ipify.org",
                             proxies={"http": PROXY_LOCAL, "https": PROXY_LOCAL},
                             timeout=15)
            if r.status_code == 200 and r.text.strip():
                ips.append(r.text.strip())
        except Exception as e:
            print(f"⚠️ 代理实测第 {i + 1} 次失败: {e}")
        if i < 2:
            time.sleep(1)
    if not ips:
        try:
            r = requests.get("https://api.ip.sb/ip",
                             proxies={"http": PROXY_LOCAL, "https": PROXY_LOCAL},
                             timeout=15)
            if r.status_code == 200:
                print(f"✅ 代理实测可用（ipify 不通，退回 ip.sb），出口: {_mask_ip(r.text.strip())}")
                return True
            print(f"⚠️ 代理实测返回 HTTP {r.status_code}")
        except Exception as e:
            print(f"⚠️ 代理实测失败: {e}")
        return False
    uniq = sorted(set(ips))
    print(f"✅ 代理实测可用，出口 IPv4: {', '.join(_mask_ip(x) for x in uniq)}")
    # 查出口时区：浏览器 TZ 默认是 runner 的 UTC，和出口 IP 地理时区对不上是
    # CF 的指纹信号之一。查到后 run_account 启动浏览器前把 TZ 环境变量对齐。
    global EXIT_TZ
    try:
        r = requests.get("http://ip-api.com/json/?fields=status,timezone",
                         proxies={"http": PROXY_LOCAL, "https": PROXY_LOCAL},
                         timeout=10)
        tz = (r.json() or {}).get("timezone") or ""
        if tz:
            EXIT_TZ = tz
            print(f"🕐 出口时区: {tz}（浏览器 TZ 将对齐）")
    except Exception:
        pass
    if len(uniq) > 1:
        print("⚠️ 节点出口在轮换！Turnstile 挑战与登录提交可能落在不同 IP，"
              "600010 概率大增，建议换固定出口的节点。")
    return True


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

# ============ Turnstile 处理（CDP Mode 原生流程）============
# 2026-12-30 修复（600010：两账号、两节点 8/8 全挂）：
# 600010 是 CF 的通用挑战失败（判定自动化行为），不是 sitekey/配置错误。
# 旧流程在挑战评估期间持续暴露信号：JS 灌账密（无键盘/焦点事件）、
# _EXPAND_JS 改 Turnstile 容器与 iframe 尺寸、每 0.5s execute_script 轮询 token、
# 手写 disconnect+xdotool 点击。且新版 SeleniumBase 打开 URL 后本就切到
# CDP Mode，手写 disconnect/reconnect 会和它自己的模式切换打架。
# 改为全程 CDP Mode + 官方 sb.solve_captcha()（Linux 官方推荐），
# 不行再 gui_click_captcha（PyAutoGUI 真实鼠标）作第二机制，
# 最后清 cookie 重开一次拿全新挑战。最多 3 次点击，不再同页连点 4 次烧 IP 信誉。

def _ts_token_len(sb) -> int:
    try:
        n = sb.evaluate(
            "(function(){var i=document.querySelector('input[name=\"cf-turnstile-response\"]');"
            "var v=i?(i.value||''):'';"
            "if(window.turnstile&&window.turnstile.getResponse){"
            "var r=window.turnstile.getResponse()||'';if(r.length>v.length)v=r;}"
            "return v.length;})()")
        return int(n or 0)
    except Exception:
        return 0

def _ts_exists(sb) -> bool:
    try:
        return bool(sb.evaluate(
            "!!document.querySelector('input[name=\"cf-turnstile-response\"]')"))
    except Exception:
        return False

def _wait_token(sb, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _ts_token_len(sb) > 20:
            return True
        time.sleep(2)
    return _ts_token_len(sb) > 20

def _install_ts_watcher(sb):
    """监听 Turnstile postMessage 事件并带时间戳记录，区分点击前/点击后失败。"""
    try:
        sb.evaluate(
            "(function(){if(window.__tslog)return 1;window.__tslog=[];"
            "window.addEventListener('message',function(e){try{var d=e.data;"
            "if(d&&d.source==='cloudflare-challenge'&&"
            "(d.event==='fail'||d.event==='complete'||d.event==='interactiveTimeout')){"
            "window.__tslog.push(new Date().toISOString().slice(11,19)+' '+d.event+"
            "(d.code?'('+d.code+')':''));}}catch(x){}},true);return 1;})()")
    except Exception:
        pass

def _ts_log_tail(sb) -> str:
    try:
        return str(sb.evaluate("(window.__tslog||[]).slice(-8).join(' , ')") or "")
    except Exception:
        return ""

def _save_shot(sb, name: str):
    """截图前清空账密框：仓库公开，Actions artifact 谁都能下，别把邮箱发出去。"""
    try:
        sb.evaluate(
            "(function(){document.querySelectorAll("
            "'input[name=\"email\"],input[name=\"password\"]')"
            ".forEach(function(e){e.value='';});return 1;})()")
    except Exception:
        pass
    try:
        sb.save_screenshot(name)
        print(f"📸 已保存截图 {name}（账密框已清空）")
    except Exception as e:
        print(f"⚠️ 截图失败: {e}")

def _fill(sb, selector: str, text: str, label: str):
    """真实键盘输入（CDP），不用 JS 灌值；输入后核对长度，丢字则 set_value 补齐。"""
    try:
        sb.type(selector, text)
    except Exception as e:
        print(f"⚠️ {label}键盘输入异常（{e}），改用 set_value")
        sb.set_value(selector, text)
        return
    time.sleep(random.uniform(0.3, 0.8))
    try:
        n = sb.evaluate(
            f"(function(){{var e=document.querySelector('{selector}');"
            f"return e?(e.value||'').length:-1;}})()")
    except Exception:
        n = -1
    if n != len(text):
        print(f"⚠️ {label}输入长度不符（{n}/{len(text)}），改用 set_value 补齐")
        sb.set_value(selector, text)

def _gui_click_captcha(sb):
    """PyAutoGUI 真实鼠标点击。注意方法在 sb.cdp 下，sb.gui_click_captcha 不存在
    （v2 写错了，第二机制根本没跑到，日志里是 AttributeError）。"""
    cdp = getattr(sb, "cdp", None)
    fn = getattr(cdp, "gui_click_captcha", None) if cdp else None
    if fn is None:
        fn = getattr(sb, "uc_gui_click_captcha", None)
    if fn is None:
        raise AttributeError("gui_click_captcha 不可用（sb.cdp 与 uc_ 都没有）")
    fn()

def handle_turnstile(sb) -> bool:
    print("🔍 处理 Cloudflare Turnstile 验证（CDP Mode，先验证后填账密）...")
    # 点击前停留一会儿：给 widget 收集信号的时间，也像真人先看页面；
    # 期间可能静默通过。v2 是填完账密立刻点，太急。
    settle = random.uniform(6, 10)
    print(f"⏳ 停留 {settle:.0f} 秒等 widget 就绪...")
    if _wait_token(sb, settle):
        print("✅ 已静默通过")
        return True

    # 真实鼠标优先：solve_captcha 是 CDP 合成鼠标事件（无 OS 层移动轨迹），
    # 2026-12-30 实测仍被 600010 拒；gui 是 PyAutoGUI 真实移动+点击。
    mechanisms = [
        ("gui_click_captcha(真实鼠标)", lambda: _gui_click_captcha(sb)),
        ("solve_captcha(CDP点击)", lambda: sb.solve_captcha()),
    ]
    for label, act in mechanisms:
        tail = _ts_log_tail(sb)
        if tail:
            print(f"  ℹ️ 点击前 TS 事件: {tail}")
        print(f"🖱️ 尝试 {label} ...")
        try:
            act()
        except Exception as e:
            print(f"  ⚠️ {label} 异常: {e}")
            continue
        if _wait_token(sb, 12):
            print(f"✅ Turnstile 通过（{label}）")
            return True
        print(f"  ⚠️ {label} 未通过 [TS事件: {_ts_log_tail(sb) or '无'}]")
        time.sleep(random.uniform(2, 4))

    # 最后一次：清 cookie 重开登录页，拿一个全新挑战再试真实鼠标
    print("🔄 清 cookie 重开登录页，再试一次 gui_click_captcha ...")
    try:
        sb.clear_cookies()
    except Exception:
        pass
    try:
        sb.goto(LOGIN_URL)
        sb.wait_for_element('input[name="email"]', timeout=20)
        _install_ts_watcher(sb)
        if _wait_token(sb, random.uniform(6, 10)):
            print("✅ 重开后静默通过")
            return True
        _gui_click_captcha(sb)
        if _wait_token(sb, 12):
            print("✅ Turnstile 通过（重开后 gui_click_captcha）")
            return True
        print(f"  ⚠️ 重开后仍未通过 [TS事件: {_ts_log_tail(sb) or '无'}]")
    except Exception as e:
        print(f"  ⚠️ 重开登录页失败: {e}")
    return False

def login(sb, email: str, password: str, shot: str) -> bool:
    print(f"🌐 打开登录页面（CDP Mode）: {LOGIN_URL}")
    sb.activate_cdp_mode(LOGIN_URL)
    try:
        sb.wait_for_element('input[name="email"]', timeout=25)
    except Exception:
        print("❌ 页面未加载出登录表单（Cloudflare 拦截页或页面改版）")
        try:
            print(f"  当前 URL: {sb.get_current_url()} 标题: {sb.get_title()}")
        except Exception:
            pass
        _save_shot(sb, f"login_load_fail_{shot}.png")
        return False
    print("✅ 登录表单已加载")

    _install_ts_watcher(sb)

    # 指纹摘要（时区/语言/屏幕/核心数）：下轮若还挂，先看这里和出口对不对得上
    try:
        fp = sb.evaluate(
            "JSON.stringify({tz:Intl.DateTimeFormat().resolvedOptions().timeZone,"
            "lang:navigator.language,screen:screen.width+'x'+screen.height,"
            "dpr:window.devicePixelRatio,cores:navigator.hardwareConcurrency})")
        print(f"🧭 指纹: {fp}")
    except Exception:
        pass

    try:
        sb.click_if_visible('button:contains("Accept")', timeout=2)
        time.sleep(0.5)
    except Exception:
        pass

    # 先过 Turnstile 再填账密（官方 GitLab 示例就是这个顺序；
    # token 有效期 300 秒，填表几秒钟不耽误）
    if _ts_exists(sb):
        if not handle_turnstile(sb):
            print("❌ 登录界面的 Turnstile 验证失败")
            _save_shot(sb, f"login_turnstile_fail_{shot}.png")
            return False
    else:
        print("ℹ️ 未检测到 Turnstile")

    print("📧 填写邮箱...")
    _fill(sb, 'input[name="email"]', email, "邮箱")
    print("🔑 填写密码...")
    _fill(sb, 'input[name="password"]', password, "密码")

    print("🖱️ 点击登录按钮提交登录...")
    sb.click('button[type="submit"]')

    for _ in range(15):
        time.sleep(1)
        try:
            cur = (sb.get_current_url() or "").split('?')[0].lower()
            title = sb.get_title() or ""
        except Exception:
            continue
        if "login" not in cur:
            print(f"✅ 登录成功！(URL: {cur}, Title: {title})")
            return True

    print(f"❌ 登录失败，页面未跳转。(URL: {sb.get_current_url()}, Title: {sb.get_title()})")
    _save_shot(sb, f"login_failed_{shot}.png")
    return False


# ============ Cookie 会话续期（免 Turnstile）============
# 2026-12-30 v3 实测：指纹对齐后真实鼠标/CDP 点击仍 600010，
# 判定为节点 IP 信誉/机房属性问题，点击方式已无可改。
# 改走会话复用：手动登录一次拿 Cookie，脚本带 Cookie 访问服务器页完成续期动作，
# 和浏览器登录后 visit_server 做的是同一件事，只是不再过 Turnstile。
def cookie_renew(cookie: str, use_proxy: bool, ua: str = ""):
    """返回 (status, info)：status = ok / expired / error。
    Cookie 必须整串：session（登录态）+ cf_clearance（CF 放行凭证）缺一不可。
    cf_clearance 绑定签发时的 IP 与 UA，UA 不一致会被 CF 重新挑战。"""
    # 格式清洗：用户可能把整行 "Cookie: xxx" 或带引号/换行的文本粘进 Secret
    cookie = cookie.strip().strip('"').strip("'").strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie.split(":", 1)[1].strip()
    cookie = cookie.replace("\r", "").replace("\n", "")
    pairs = [p.strip() for p in cookie.split(";") if "=" in p]
    names = [p.split("=", 1)[0].strip() for p in pairs]
    lens = [len(p.split("=", 1)[1].strip()) for p in pairs]
    print(f"🍪 Cookie 组成: {', '.join(f'{n}(值长{l})' for n, l in zip(names, lens)) or '（解析不出，格式可能不对）'}")
    if "cf_clearance" not in names:
        print("⚠️ Cookie 里没有 cf_clearance，请求大概率被 Cloudflare 挑战拦下；"
              "请复制整串 Cookie 请求头，不要只填 session")
    if not any("session" in n.lower() for n in names):
        print("⚠️ Cookie 里没有 session 类字段，可能没有登录态")
    headers = {
        "User-Agent": ua.strip() or ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"),
        "Cookie": cookie,
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/avif,image/webp,*/*;q=0.8"),
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }
    proxies = {"http": PROXY_LOCAL, "https": PROXY_LOCAL} if use_proxy else None
    s = requests.Session()

    def _get(url):
        cur = url
        for _ in range(6):
            resp = s.get(cur, headers=headers, proxies=proxies, timeout=25,
                         allow_redirects=False)
            loc = (getattr(resp, "headers", None) or {}).get("Location", "")
            sc = [c.split("=", 1)[0].strip() for c in
                  (getattr(resp, "headers", None) or {}).get("Set-Cookie", "").split(",")
                  if "=" in c]
            print(f"  ↪ {resp.status_code} {cur.split('?')[0]}"
                  + (f" → {loc.split('?')[0]}" if loc else "")
                  + (f" [Set-Cookie: {', '.join(sc)}]" if sc else ""))
            if resp.status_code in (301, 302, 303, 307, 308) and loc:
                cur = loc if loc.startswith("http") else "https://betadash.lunes.host" + loc
                continue
            resp.url = cur
            return resp
        resp.url = cur
        return resp

    try:
        r = _get("https://betadash.lunes.host/")
    except Exception as e:
        return "error", {"error": f"Cookie 请求异常: {e}"}
    if "/login" in (r.url or ""):
        return "expired", {"error": "服务端不认该 Cookie（被重定向到登录页）：多半是 session 绑定签发 IP/UA，或复制格式不对，不是真过期"}
    if r.status_code != 200:
        return "error", {"error": f"首页 HTTP {r.status_code}（可能被 Cloudflare 拦）"}
    m = re.search(r'href="((?:https://betadash\.lunes\.host)?/servers/(\d+))"', r.text or "")
    if not m:
        if "Just a moment" in (r.text or "") or "challenges.cloudflare.com" in (r.text or ""):
            return "error", {"error": "首页撞上 Cloudflare 挑战页"}
        return "error", {"error": "首页未找到服务器卡片（Cookie 可能已失效或页面改版）"}
    server_path, server_id = m.group(1), m.group(2)
    if server_path.startswith("/"):
        server_path = "https://betadash.lunes.host" + server_path
    try:
        r2 = _get(server_path)
    except Exception as e:
        return "error", {"error": f"服务器页请求异常: {e}", "server_id": server_id}
    if "/login" in (r2.url or ""):
        return "expired", {"error": "Cookie 已过期（服务器页被重定向到登录页）",
                           "server_id": server_id}
    if r2.status_code != 200:
        return "error", {"error": f"服务器页 HTTP {r2.status_code}", "server_id": server_id}
    tm = re.search(r"<title>(.*?)</title>", r2.text or "", re.S)
    title = (tm.group(1).strip() if tm else "")
    server_name = title.split("Server ", 1)[-1].strip() if "Server " in title else f"ID {server_id}"
    return "ok", {"server_id": server_id, "server_name": server_name}

# 访问服务器页面
def visit_server(sb) -> (bool, dict):
    print("🔍 正在查找服务器卡片...")
    try:
        sb.wait_for_element('a.server-card', timeout=15)
    except Exception:
        print("❌ 未找到服务器卡片（可能没有服务器）")
        return False, {"error": "未找到服务器卡片，可能账户无服务器"}

    try:
        hrefs = sb.evaluate(
            "Array.from(document.querySelectorAll('a.server-card')).map(function(a){return a.href;})") or []
    except Exception:
        hrefs = []
    if not hrefs:
        return False, {"error": "未找到服务器卡片"}
    href = hrefs[0]

    match = re.search(r'/servers/(\d+)', href)
    if not match:
        return False, {"error": "无法从卡片 href 解析服务器 ID",
                       "error_tg": f"无法从 href 解析服务器 ID: {href}"}
    server_id = match.group(1)

    # 日志脱敏：Actions 日志不打印服务器 ID/名称，TG 推送仍带完整信息
    print("🖱️ 打开服务器页面")
    sb.goto(href)
    time.sleep(3)

    expected_url_prefix = f"https://betadash.lunes.host/servers/{server_id}"
    for _ in range(10):
        cur_url = (sb.get_current_url() or "").split('?')[0]
        if cur_url == expected_url_prefix:
            break
        time.sleep(1)
    else:
        return False, {"server_id": server_id,
                       "error": "跳转后 URL 不匹配",
                       "error_tg": f"跳转后 URL 不匹配，当前: {sb.get_current_url()}"}

    page_title = sb.get_title() or ""
    if "Server " in page_title:
        server_name = page_title.split("Server ", 1)[-1].strip()
    else:
        server_name = f"ID {server_id}"

    print("✅ 成功访问服务器")
    return True, {"server_id": server_id, "server_name": server_name}


# 🆕 修改：单账号流程新增 node_link / proxy_label 入参——
#           启动浏览器前先用本账号分到的节点重启 sing-box，结束后再杀掉
def run_account(base_kwargs, acc, node_link, proxy_label) -> bool:
    name = acc["name"]
    print("\n" + "#" * 25)
    print(f"   Lunes 自动登录续期 - {name}")
    print("#" * 25)

    sb_kwargs = dict(base_kwargs)   # 🆕 复制一份，避免代理配置串到其他账号

    # 按节点启动本账号专属代理；启动失败则降级直连
    proxy_ok = False
    if node_link:
        print(f"🌐 {name} 分配出口: {proxy_label}")
        if start_singbox(node_link):
            sb_kwargs["proxy"] = PROXY_SB
            proxy_ok = True
        else:
            proxy_label = f"{proxy_label}(启动失败,降级直连)"
            print(f"⚠️ {name} 代理启动失败，本账号走直连")
    else:
        print(f"🌐 {name} 未分配节点，直连访问")

    # Cookie 会话优先：成功直接完成续期，不开浏览器、不过 Turnstile
    cookie_note = ""
    if acc.get("cookie"):
        print("🍪 检测到 Cookie 配置，先试 Cookie 会话续期...")
        status, info = cookie_renew(acc["cookie"], use_proxy=proxy_ok, ua=acc.get("ua", ""))
        if status == "ok":
            print("✅ Cookie 会话续期成功（免 Turnstile）")
            extra = (f"服务器: {info['server_name']}\n"
                     f"ID: {info['server_id']}\n"
                     f"🌐 出口: {proxy_label}\n"
                     f"🍪 方式: Cookie 会话")
            send_tg_message("✅", "续期成功", extra, email=acc["email"], name=name, flag=acc["flag"])
            if node_link:
                stop_singbox()
            return True
        print(f"⚠️ Cookie 续期未成功（{status}）: {info.get('error', '')}，回退浏览器登录")
        if status == "expired":
            cookie_note = "\n🍪 Cookie 已过期，请手动重新登录并更新 GitHub Secret"
    else:
        print("ℹ️ 未配置 Cookie，走浏览器登录（需过 Turnstile）")

    # 浏览器时区对齐出口 IP 时区（verify_proxy 已查好 EXIT_TZ）
    if EXIT_TZ:
        os.environ["TZ"] = EXIT_TZ
        try:
            time.tzset()
        except Exception:
            pass
        print(f"🕐 浏览器 TZ 已设为 {EXIT_TZ}")

    try:
        with SB(**sb_kwargs) as sb:
            print("✅ 浏览器已启动")
            try:
                print(f"🧭 UA: {sb.get_user_agent()}")
            except Exception:
                pass
            # 不再登录前 sb.open(ip 查询站)：普通导航会把会话切进 CDP Mode，
            # 还多一次无谓的指纹暴露；出口已由 verify_proxy() 采样确认。

            if login(sb, acc["email"], acc["password"], acc["shot"]):
                success, info = visit_server(sb)
                if success:
                    extra = (f"服务器: {info['server_name']}\n"
                             f"ID: {info['server_id']}\n"
                             f"🌐 出口: {proxy_label}")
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
                send_tg_message("❌", "登录失败", f"🌐 出口: {proxy_label}{cookie_note}",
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
    print(f"🧭 SeleniumBase {seleniumbase.__version__}")
    # incognito：官方文档说部分站点不用会识别出自动化；
    # xvfb=True：SB 自带虚拟显示，workflow 不要再套 xvfb-run 双层显示
    # （旧日志窗口偏移 win=20,54 就是双层显示下几何对不齐的痕迹）。
    sb_kwargs = {"uc": True, "incognito": True, "locale": "en", "xvfb": True}

    # 🆕 修改：代理来源改为解析 NODE_LINK 多行节点（优先级最高）
    nodes = parse_node_links()
    if nodes:
        print(f"🔗 NODE_LINK 检测到 {len(nodes)} 个有效节点。")
    else:
        # 兼容旧逻辑：外部已自行在 1081 起好代理时，可用 IS_PROXY=true 挂载
        is_proxy = os.environ.get("IS_PROXY", "false").lower() == "true"
        if is_proxy:
            print(f"🔗 未配置 NODE_LINK，沿用 IS_PROXY 旧逻辑: {PROXY_LOCAL}")
            sb_kwargs["proxy"] = PROXY_SB
        else:
            print("🌐 未配置 NODE_LINK 代理，直连访问")

    if not ACCOUNTS:
        print("❌ 未配置任何账号（LUNES_EMAIL/LUNES_PASSWORD 均为空），退出。")
        return

    only = (os.environ.get("ONLY_ACCOUNT") or "").strip()
    accounts = ACCOUNTS
    if only in ("1", "2") and int(only) <= len(ACCOUNTS):
        accounts = [ACCOUNTS[int(only) - 1]]
        print(f"🎯 ONLY_ACCOUNT={only}，本次只跑{accounts[0]['name']}（测试模式）")
    print(f"📋 共配置 {len(ACCOUNTS)} 个账号，本次执行 {len(accounts)} 个。")

    results = []
    for idx, acc in enumerate(accounts):
        real_idx = ACCOUNTS.index(acc)          # 节点按账号原序号分配，单跑也不串
        node, label = assign_node(nodes, real_idx)
        ok = run_account(sb_kwargs, acc, node, label)
        results.append((acc["name"], ok))
        if idx < len(accounts) - 1:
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
