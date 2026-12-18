#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import functools
import json
import os
import time
from datetime import datetime, timedelta, timezone

import requests
from seleniumbase import SB

# 强制所有 print 实时刷新缓冲区，防止退出卡住时日志停留在中间行
print = functools.partial(print, flush=True)

# ===== 配置 =====
EMAIL        = os.environ.get("KATABUMP_EMAIL", "").strip()
PASSWORD     = os.environ.get("KATABUMP_PASSWORD", "")
TG_CHAT_ID   = os.environ.get("TG_CHAT_ID", "").strip()
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()

IS_PROXY     = os.environ.get("IS_PROXY", "false").lower() == "true"
PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1081"

BASE_URL = "https://dashboard.katabump.com"
BJ_TZ = timezone(timedelta(hours=8))

# ===== 页面注入脚本 =====
_EXPAND_TS_JS = """
(() => {
    const ts = document.querySelector('input[name="cf-turnstile-response"]');
    if (!ts) return 'no-turnstile';
    let el = ts;
    for (let i = 0; i < 20 && (el = el.parentElement); i++) {
        const s = getComputedStyle(el);
        if ([s.overflow, s.overflowX, s.overflowY].includes('hidden')) {
            el.style.overflow = 'visible';
        }
        el.style.minWidth = 'max-content';
    }
    document.querySelectorAll('iframe[src*="challenges.cloudflare.com"]').forEach(f => {
        Object.assign(f.style, {
            width: '300px', height: '65px', minWidth: '300px',
            visibility: 'visible', opacity: '1'
        });
    });
    return 'done';
})()
"""

_TS_EXISTS_JS = """
(() => document.querySelector('input[name="cf-turnstile-response"]') !== null)()
"""

_TS_SOLVED_JS = """
(() => {
    const el = document.querySelector('input[name="cf-turnstile-response"]');
    return !!(el && el.value && el.value.length > 20);
})()
"""


# ===== 通知模块 =====
def _mask_email(email: str) -> str:
    if "@" not in email:
        return f"{email[:2]}****"
    name, domain = email.split("@", 1)
    return f"{name[:2]}****{name[-2:]}@{domain}" if len(name) > 4 else f"{name}@{domain}"


def send_tg_message(status_icon: str, status_text: str, detail: str = ""):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("ℹ️ 未配置 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过 Telegram 推送。")
        return

    now_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    text = (
        f"🇫🇷 katabump 续期通知\n\n"
        f"{status_icon} {status_text}\n"
        f"👤 续期账户: {_mask_email(EMAIL)}\n"
        f"⏱️ 续期时间: {now_str}"
    )
    if detail:
        text += f"\n📝 页面提示: {detail}"

    proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER} if IS_PROXY else None
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={"chat_id": TG_CHAT_ID, "text": text}, proxies=proxies, timeout=10)
        if r.status_code == 200:
            print("📩 Telegram 通知发送成功！")
        else:
            print(f"⚠️ Telegram 通知发送失败: {r.text}")
    except Exception as e:
        print(f"⚠️ Telegram 通知发送异常: {e}")


# ===== 通用辅助 =====
def js_fill_input(sb, selector: str, text: str):
    sb.execute_script(f"""
        (() => {{
            const el = document.querySelector({json.dumps(selector)});
            if (!el) return;
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
            setter ? setter.call(el, {json.dumps(text)}) : (el.value = {json.dumps(text)});
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
        }})()
    """)


def _read_alerts(sb) -> list[str]:
    try:
        return [
            txt for el in sb.find_elements("div.alert")
            if (txt := (el.text or "").strip())
            and "changing the server type" not in txt.lower()
        ]
    except Exception:
        return []


def _is_logged_in(sb) -> bool:
    cur_url = sb.get_current_url().split("?")[0].lower()
    title = (sb.get_title() or "").lower()
    return cur_url.startswith(f"{BASE_URL}/dashboard") or "dashboard | katabump" in title


# ===== Turnstile 处理 =====
def handle_turnstile(sb) -> bool:
    print("🔍 处理 Cloudflare Turnstile 验证...")
    time.sleep(2)

    if sb.execute_script(_TS_SOLVED_JS):
        print("✅ 已静默通过")
        return True

    for _ in range(3):
        try:
            sb.execute_script(_EXPAND_TS_JS)
        except Exception:
            pass
        time.sleep(0.5)

    for attempt in range(1, 7):
        print(f"🖱️ 第 {attempt} 次调用 uc_gui_click_captcha...")
        try:
            sb.uc_gui_click_captcha()
        except Exception as e:
            print(f"⚠️ uc_gui_click_captcha 调用异常: {e}")

        for _ in range(16):
            time.sleep(0.5)
            if sb.execute_script(_TS_SOLVED_JS):
                print(f"✅ Turnstile 通过（第 {attempt} 次尝试）")
                return True

        print(f"⚠️ 第 {attempt} 次未通过，重试...")

    print("❌ Turnstile 6 次均失败")
    return False


# ===== 登录流程 =====
def login(sb) -> bool:
    print(f"🌐 打开登录页面: {BASE_URL}/auth/login")
    sb.uc_open_with_reconnect(f"{BASE_URL}/auth/login", reconnect_time=8)
    time.sleep(3)

    print("⏳ 等待 Cloudflare 验证通过...")
    for i in range(1, 31):
        src = (sb.get_page_source() or "").lower()
        if 'name="email"' in src or 'type="email"' in src:
            print(f"✅ Cloudflare 验证已通过（{i}s）")
            break
        time.sleep(1)
    else:
        print("⚠️ Cloudflare 验证可能未通过，继续尝试...")

    try:
        sb.wait_for_element('input[type="email"], input[name="email"]', timeout=15)
    except Exception:
        print(f"❌ 页面未加载出登录表单 (URL: {sb.get_current_url()}, Title: {sb.get_title()})")
        sb.save_screenshot("login_load_fail.png")
        return False

    try:
        for btn in sb.find_elements("button"):
            if "Accept" in (btn.text or ""):
                btn.click()
                time.sleep(0.5)
                break
    except Exception:
        pass

    print("📧 填写账号密码...")
    js_fill_input(sb, 'input[type="email"], input[name="email"]', EMAIL)
    time.sleep(1)
    js_fill_input(sb, 'input[type="password"]', PASSWORD)
    time.sleep(3)

    print("⏳ 等待 Turnstile 验证框出现...")
    ts_found = False
    for i in range(1, 11):
        if sb.execute_script(_TS_EXISTS_JS):
            ts_found = True
            print(f"✅ 检测到 Turnstile（{i}s）")
            break
        time.sleep(1)

    if ts_found and not handle_turnstile(sb):
        print("❌ 登录界面的 Turnstile 验证失败")
        sb.save_screenshot("login_turnstile_fail.png")
        return False
    if not ts_found:
        print("ℹ️ 未检测到 Turnstile")

    print("🖱️ 敲击回车提交表单...")
    sb.press_keys('input[name="password"]', "\n")

    print("⏳ 等待登录跳转...")
    for _ in range(12):
        time.sleep(1)
        if _is_logged_in(sb):
            print(f"✅ 登录成功！(URL: {sb.get_current_url()}, Title: {sb.get_title()})")
            return True

    print(f"❌ 登录失败，页面未跳转。(URL: {sb.get_current_url()}, Title: {sb.get_title()})")
    sb.save_screenshot("login_failed.png")
    return False


# ===== 自动续期流程 =====
def _goto_server_detail(sb) -> bool:
    print("\n🖥️ 正在进入服务器续期页...")
    time.sleep(5)

    for alert_text in _read_alerts(sb):
        if "can't renew" in alert_text.lower() or "未到续期" in alert_text:
            print(f"ℹ️ 页面顶部提示: {alert_text}")
            send_tg_message("ℹ️", "未到续期时间", alert_text)
            return False

    selectors = (
        'a[href*="/servers/edit?id="]',
        'td a[href*="/servers/edit"]',
        'table a[href*="/servers/edit"]',
        'table td a',
    )
    see_link = None
    for sel in selectors:
        try:
            see_link = sb.find_element(sel, timeout=8)
            print(f"✅ 通过选择器找到链接: {sel}")
            break
        except Exception:
            continue

    if see_link is None:
        print("⚠️ 选择器未命中，尝试文本匹配...")
        for a in sb.find_elements("a"):
            if (a.text or "").strip().lower() in ("see", "查看"):
                see_link = a
                print("✅ 通过文本 'See/查看' 找到链接")
                break

    if see_link is None:
        print(f"❌ 未找到 'See' 链接 (URL: {sb.get_current_url()}, Title: {sb.get_title()})")
        sb.save_screenshot("servers_page_fail.png")
        return False

    print("🖱️ 点击 'See' 进入服务器详情页...")
    see_link.click()
    time.sleep(5)
    print(f"📄 当前页面: {sb.get_current_url()}")
    return True


def _open_renew_modal(sb) -> bool:
    print("\n🔄 查找 Renew 按钮...")
    btn_sel = 'button[data-bs-target="#renew-modal"], button.btn.btn-outline-primary'
    try:
        renew_btn = sb.find_element(btn_sel, timeout=10)
    except Exception:
        print("❌ 未找到 Renew 按钮")
        return False

    sb.execute_script(f"""
        (() => {{
            const btn = document.querySelector({json.dumps(btn_sel)});
            if (btn) btn.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
        }})()
    """)
    time.sleep(0.8)
    renew_btn.click()
    print("🖱️ 已点击 Renew 按钮，等待确认框...")
    time.sleep(3)

    try:
        sb.find_element("div.modal.show", timeout=5)
        print("✅ Renew 模态框已弹出")
        return True
    except Exception:
        print("⚠️ 模态框未弹出")
        sb.save_screenshot("renew_modal_fail.png")
        return False


def _submit_renew(sb, timeout: int = 60) -> bool:
    print("🖱️ 点击模态框中的 Renew 按钮...")
    try:
        submit = sb.find_element("div.modal.show button.btn.btn-primary", timeout=10)
        if "verifying" not in (submit.text or "").lower():
            submit.click()
        else:
            print("⏳ 按钮已在验证中，跳过重复点击...")
    except Exception:
        sb.execute_script("""
            (() => {
                const m = document.querySelector('div.modal.show');
                if (!m) return;
                for (const b of m.querySelectorAll('button')) {
                    const t = (b.textContent || '').trim().toLowerCase();
                    if (/renew|续期/.test(t) && !t.includes('verifying')) {
                        b.click();
                        break;
                    }
                }
            })()
        """)

    print(f"⏳ 等待验证与提交完成（最多 {timeout}s）...")
    last_btn_text = ""
    for i in range(1, timeout + 1):
        time.sleep(1)

        if _read_alerts(sb):
            print(f"✅ 检测到页面提示（{i}s）")
            return True

        if not sb.execute_script("(() => document.querySelector('div.modal.show') !== null)()"):
            print(f"✅ Renew 模态框已关闭（{i}s），等待结果提示...")
            time.sleep(3)
            return True

        cur_text = sb.execute_script("""
            (() => {
                const b = document.querySelector('div.modal.show button.btn.btn-primary');
                return b ? (b.textContent || '').trim() : '';
            })()
        """) or ""
        if cur_text and (cur_text != last_btn_text or i % 5 == 0):
            print(f"   [{i}s] 按钮状态: {cur_text}")
            last_btn_text = cur_text

    print("⚠️ 等待超时，模态框仍未关闭")
    return False


def _check_renew_result(sb):
    print("\n📋 检查续期结果...")
    alerts = _read_alerts(sb)
    if not alerts:
        time.sleep(3)
        alerts = _read_alerts(sb)

    if alerts:
        alert_text = " | ".join(alerts)
        print(f"📩 有效页面提示: {alert_text}")
        low = alert_text.lower()
        if any(kw in low for kw in ("can't renew", "unable", "未到")):
            send_tg_message("⏳", "未到续期时间", alert_text)
        elif any(kw in low for kw in ("renewed", "success", "extended", "成功", "已续期")):
            send_tg_message("✅", "续期成功", alert_text)
        else:
            send_tg_message("ℹ️", "续期操作已执行", alert_text)
    else:
        print("ℹ️ 未检测到续期相关的有效提示框（已保存截图 renew_result_check.png）")
        sb.save_screenshot("renew_result_check.png")
        send_tg_message("ℹ️", "续期操作已执行", "未检测到明确提示")


def renew_server(sb):
    print("\n" + "#" * 25 + "\n  开始自动续期流程\n" + "#" * 25)
    if _goto_server_detail(sb) and _open_renew_modal(sb):
        _submit_renew(sb, timeout=60)
        _check_renew_result(sb)


# ===== 入口 =====
def main():
    print("#" * 25 + "\n   katabump 自动登录续期\n" + "#" * 25)
    if not EMAIL or not PASSWORD:
        print("❌ 未设置 KATABUMP_EMAIL 或 KATABUMP_PASSWORD 环境变量。")
        return

    sb_kwargs = {"uc": True, "headless": False}
    if IS_PROXY:
        print(f"🔗 挂载代理: {PROXY_SERVER}")
        sb_kwargs["proxy"] = PROXY_SERVER
    else:
        print("🌐 未使用代理，直连访问")

    print("🚀 启动浏览器...")
    with SB(**sb_kwargs) as sb:
        try:
            sb.open("https://api.ip.sb/ip")
            print(f"📍 当前出口IP: {sb.get_text('body')}")
        except Exception:
            pass

        if login(sb):
            renew_server(sb)
        else:
            print("\n❌ 登录失败，终止后续续期操作。")
            send_tg_message("❌", "登录失败", "未知")

        print("🧹 任务结束，正在关闭浏览器...")

    print("✅ 脚本执行完毕。")


if __name__ == "__main__":
    main()
