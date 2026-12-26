"""邮件发送：Resend + 本地 sink + 跟随当前身份卡的 HTML 模板。

设计：
- 发件人显示名、邮件标题/头像/主色都读当前身份卡（大肥鱼等）；
  邮箱地址固定为已验证域名下的地址，避免 SPF/DKIM 跟着身份卡乱变。
- RESEND_API_KEY 只从环境变量读，不进仓库、不写日志。
- 本地测试/端到端可用 TAFFY_EMAIL_SINK_DIR 把邮件落成 JSON，不真实外发。
"""
from __future__ import annotations

import html
import json
import os
import re
import time
import uuid
from email.utils import formataddr
from pathlib import Path

import requests

from . import persona

RESEND_ENDPOINT = "https://api.resend.com/emails"
DEFAULT_FROM_ADDRESS = "noreply@mail.taffy.icu"
DEFAULT_BRAND_NAME = "AgentDeck"
DEFAULT_THEME = "#5b6b8c"
_ADDRESS_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class MailError(RuntimeError):
    """发信失败/未配置。消息可以直接给管理员看，不含密钥。"""


class TemporaryMailError(MailError):
    """暂时失败，群发可带相同幂等键重试。"""


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def from_address() -> str:
    """发信地址：固定域名地址；可用 TAFFY_EMAIL_ADDRESS 覆盖。"""
    addr = _env("TAFFY_EMAIL_ADDRESS") or _env("TAFFY_EMAIL_FROM", DEFAULT_FROM_ADDRESS)
    # 兼容 "名称 <addr>" 写法；显示名仍由身份卡决定，地址只取尖括号里的
    match = re.search(r"<([^<>]+)>\s*$", addr)
    if match:
        addr = match.group(1).strip()
    if not _ADDRESS_RE.fullmatch(addr or ""):
        return DEFAULT_FROM_ADDRESS
    return addr


def public_origin() -> str:
    raw = _env("TAFFY_PUBLIC_ORIGIN")
    if not raw:
        return ""
    if not re.match(r"^https?://[^/\s]+$", raw):
        return ""
    return raw.rstrip("/")


def _clean_name(raw: str) -> str:
    """身份卡名字进邮件头/HTML 前去掉控制字符和尖括号，防止 header 注入。"""
    name = re.sub(r"[\x00-\x1f\x7f<>\"\\]", "", str(raw or "")).strip()
    name = re.sub(r"\s+", " ", name)
    return name[:48] or DEFAULT_BRAND_NAME


def current_brand() -> dict:
    """当前身份卡的品牌信息：显示名、主题色、可选绝对头像地址。"""
    info = {}
    try:
        info = persona.public() or {}
    except Exception:                    # noqa: BLE001
        info = {}
    theme = str(info.get("theme") or "").strip()
    if not _HEX_RE.fullmatch(theme):
        theme = DEFAULT_THEME
    avatar = str(info.get("avatar") or "").strip()
    origin = public_origin()
    avatar_url = f"{origin}{avatar}" if origin and avatar.startswith("/") else ""
    return {
        "name": _clean_name(info.get("name") or ""),
        "theme": theme,
        "avatar_url": avatar_url,
    }


def build_from_header(brand: dict | None = None) -> str:
    """From 头：显示名跟身份卡走，地址固定。"""
    brand = brand or current_brand()
    return formataddr((_clean_name(brand.get("name") or ""), from_address()))


def _mix(hex_color: str, target: str, ratio: float) -> str:
    """把主题色朝白/黑混一点，保证按钮和文字有足够对比度。"""
    value = hex_color.lstrip("#")
    num = int(value, 16)
    base = [(num >> 16) & 255, (num >> 8) & 255, num & 255]
    to = 255 if target == "white" else 0
    out = [round(v + (to - v) * ratio) for v in base]
    return "#" + "".join(f"{n:02x}" for n in out)


def _e(text: str) -> str:
    return html.escape(str(text or ""), quote=True)


def _layout(brand: dict, title: str, preheader: str, body_html: str,
            footer: str = "") -> str:
    """统一 HTML 邮件外壳：浅蓝灰底、卡片、身份卡头像/名字/主题色。"""
    name = _e(brand["name"])
    theme = brand["theme"]
    accent = _mix(theme, "black", 0.48)
    avatar = ""
    if brand.get("avatar_url"):
        avatar = (
            f'<img src="{_e(brand["avatar_url"])}" width="52" height="52" alt="{name}" '
            'style="display:block;border:0;border-radius:50%;width:52px;height:52px;'
            'object-fit:cover;margin:0 0 14px 0;">'
        )
    safe_footer = _e(footer or f"这封邮件由 {brand['name']} 自动发送，请勿直接回复。")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>{_e(title)}</title>
</head>
<body style="margin:0;padding:0;background:#f5f7fb;color:#2f3746;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei','Segoe UI',Roboto,Arial,sans-serif;-webkit-text-size-adjust:100%;">
<div style="display:none;font-size:1px;line-height:1px;color:#f5f7fb;max-height:0;max-width:0;opacity:0;overflow:hidden;">{_e(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#f5f7fb;padding:28px 12px;">
  <tr>
    <td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:560px;background:#ffffff;border:1px solid #e3e9f3;border-radius:18px;overflow:hidden;">
        <tr><td height="5" style="height:5px;line-height:5px;font-size:0;background:{theme};">&nbsp;</td></tr>
        <tr>
          <td style="padding:28px 32px 30px 32px;">
            {avatar}
            <div style="font-size:12px;line-height:1.4;font-weight:700;letter-spacing:1.6px;color:{accent};text-transform:uppercase;margin:0 0 8px 0;">{name}</div>
            <h1 style="margin:0 0 16px 0;font-size:23px;line-height:1.35;font-weight:700;color:#252c38;">{_e(title)}</h1>
            {body_html}
            <hr style="border:0;border-top:1px solid #e8edf5;margin:26px 0 16px 0;">
            <p style="margin:0;font-size:12px;line-height:1.7;color:#8b95a7;">{safe_footer}</p>
          </td>
        </tr>
      </table>
      <p style="margin:14px 0 0 0;font-size:11px;line-height:1.6;color:#9aa4b5;">请勿向任何人转发验证码或改密码链接。</p>
    </td>
  </tr>
</table>
</body>
</html>"""


def _code_html(brand: dict, code: str, purpose: str) -> tuple[str, str, str]:
    label = {"register": "注册", "bind": "绑定邮箱"}.get(purpose, "身份验证")
    accent = _mix(brand["theme"], "black", 0.48)
    pale = _mix(brand["theme"], "white", 0.88)
    name = _e(brand["name"])
    subject = f"【{brand['name']}】{label}验证码：{code}"
    intro = f"你正在{label} {name}，请在下方输入验证码完成验证。"
    body = f"""
<p style="margin:0 0 18px 0;font-size:15px;line-height:1.8;color:#4c5668;">{_e(intro)}</p>
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 18px 0;">
  <tr>
    <td align="center" style="background:{pale};border:1px solid {_mix(brand['theme'], 'black', 0.2)};border-radius:14px;padding:16px 24px;">
      <span style="font-size:34px;line-height:1.1;font-weight:700;letter-spacing:8px;color:{accent};font-family:'SFMono-Regular',Consolas,'Liberation Mono',Menlo,monospace;">{_e(code)}</span>
    </td>
  </tr>
</table>
<p style="margin:0 0 8px 0;font-size:14px;line-height:1.8;color:#4c5668;">验证码 <b>10 分钟</b>内有效，只能使用一次。</p>
<p style="margin:0;font-size:14px;line-height:1.8;color:#4c5668;">如果不是你本人操作，请忽略这封邮件；不要把它转发给任何人。</p>
"""
    text = (
        f"{brand['name']}\n\n{intro}\n\n验证码：{code}\n\n"
        "验证码 10 分钟内有效，只能使用一次。\n如果不是你本人操作，请忽略这封邮件。\n"
    )
    return subject, body, text


def _reset_html(brand: dict, reset_url: str, name: str = "") -> tuple[str, str, str]:
    accent = _mix(brand["theme"], "black", 0.48)
    pale = _mix(brand["theme"], "white", 0.88)
    greeting = f"{_e(name)}，你好：" if name else "你好："
    subject = f"【{brand['name']}】重置你的密码"
    body = f"""
<p style="margin:0 0 14px 0;font-size:15px;line-height:1.8;color:#4c5668;">{greeting}</p>
<p style="margin:0 0 18px 0;font-size:15px;line-height:1.8;color:#4c5668;">
  我们收到了重置 <b>{_e(brand['name'])}</b> 账号密码的请求。点击下面的按钮，就可以直接设置一个新密码。
</p>
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 18px 0;">
  <tr>
    <td align="center" bgcolor="{accent}" style="background-color:{accent};border-radius:10px;">
      <a href="{_e(reset_url)}" target="_blank" rel="noopener noreferrer" style="display:inline-block;padding:13px 28px;font-size:15px;line-height:1.4;font-weight:700;color:#ffffff;background-color:{accent};text-decoration:none;border-radius:10px;">设置新密码</a>
    </td>
  </tr>
</table>
<p style="margin:0 0 10px 0;font-size:13px;line-height:1.8;color:#6b7688;">按钮打不开的话，复制这个链接到浏览器：</p>
<p style="margin:0 0 18px 0;font-size:12px;line-height:1.8;color:{accent};word-break:break-all;background:{pale};border-radius:8px;padding:10px 12px;">{_e(reset_url)}</p>
<p style="margin:0 0 8px 0;font-size:14px;line-height:1.8;color:#4c5668;">链接 <b>15 分钟</b>内有效，只能使用一次；改完密码后，其他设备上的登录状态会全部失效。</p>
<p style="margin:0;font-size:14px;line-height:1.8;color:#4c5668;">如果不是你本人操作，请忽略这封邮件，你的密码不会被修改。</p>
"""
    text = (
        f"{brand['name']}\n\n{greeting}\n\n"
        "我们收到了重置账号密码的请求。打开下面的链接设置新密码：\n\n"
        f"{reset_url}\n\n链接 15 分钟内有效，只能使用一次。\n如果不是你本人操作，请忽略这封邮件。\n"
    )
    return subject, body, text


def _admin_html(brand: dict, subject: str, body: str) -> tuple[str, str, str]:
    # 管理员输入按纯文本处理：转义 HTML，保留空行分段和单个换行。
    blocks = [b.strip() for b in re.split(r"\n\s*\n", str(body or "").strip()) if b.strip()]
    paragraphs = "".join(
        f'<p style="margin:0 0 15px 0;font-size:15px;line-height:1.85;color:#3d4758;">'
        f'{_e(block).replace(chr(10), "<br>")}</p>'
        for block in blocks
    )
    text = f"{brand['name']}\n\n{subject}\n\n{body}\n"
    return subject, paragraphs, text


def _sink_enabled() -> bool:
    return bool(_env("TAFFY_EMAIL_SINK_DIR"))


def _sink_write(payload: dict) -> dict:
    folder = Path(_env("TAFFY_EMAIL_SINK_DIR"))
    folder.mkdir(parents=True, exist_ok=True)
    mail_id = f"sink-{uuid.uuid4().hex}"
    record = dict(payload)
    record["id"] = mail_id
    record["created_at"] = time.time()
    path = folder / f"{time.time_ns()}-{mail_id}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"id": mail_id}


def send_email(to: str, subject: str, html: str, text: str = "") -> dict:
    """发一封邮件。优先走 Resend；测试环境可落 sink。"""
    to = (to or "").strip()
    if not to:
        raise MailError("收件邮箱为空")
    from_header = build_from_header()
    payload = {
        "from": from_header,
        "to": [to],
        "subject": subject,
        "html": html,
    }
    if text:
        payload["text"] = text
    return deliver(payload)


def deliver(payload: dict, *, idempotency_key: str = "") -> dict:
    if _sink_enabled():
        return _sink_write(payload)

    key = _env("RESEND_API_KEY")
    if not key:
        raise MailError("邮件服务未配置（缺少 RESEND_API_KEY）")
    try:
        resp = requests.post(
            RESEND_ENDPOINT,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                **({"Idempotency-Key": idempotency_key} if idempotency_key else {}),
            },
            json=payload,
            timeout=15,
        )
    except requests.RequestException as exc:
        raise TemporaryMailError("邮件服务连接失败，请稍后再试") from exc
    if not resp.ok:
        temporary = resp.status_code in (408, 429) or resp.status_code >= 500
        error = TemporaryMailError if temporary else MailError
        raise error(f"邮件服务返回 {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return {"id": str(data.get("id") or "")}


def send_verification_code(to: str, code: str, purpose: str) -> dict:
    brand = current_brand()
    subject, body, text = _code_html(brand, code, purpose)
    preheader = f"{brand['name']} 验证码 {code}，10 分钟内有效"
    html = _layout(brand, "验证你的邮箱", preheader, body)
    return send_email(to, subject, html, text)


def send_password_reset(to: str, reset_url: str, name: str = "") -> dict:
    brand = current_brand()
    subject, body, text = _reset_html(brand, reset_url, name=name)
    preheader = "15 分钟内有效的一次性改密码链接"
    html = _layout(brand, "重置密码", preheader, body)
    return send_email(to, subject, html, text)


def admin_payload(subject: str, body: str) -> dict:
    brand = current_brand()
    subject2, paragraphs, text = _admin_html(brand, subject, body)
    html = _layout(brand, subject2, subject2, paragraphs,
                   footer=f"这封邮件由 {brand['name']} 管理员发送。")
    return {"from": build_from_header(brand), "subject": subject2, "html": html, "text": text}


def send_admin_email(to: str, subject: str, body: str) -> dict:
    if not to.strip():
        raise MailError("收件邮箱为空")
    return deliver({**admin_payload(subject, body), "to": [to.strip()]})
