"""邮件发送与身份卡模板：不联网，用 sink 目录检查真实生成的邮件内容。"""
import json
import re
from email.header import decode_header, make_header
from email.utils import parseaddr

import pytest

from deck import mailer


def _brand(monkeypatch, name="大肥鱼", theme="#5b6b8c"):
    monkeypatch.setattr(
        mailer.persona,
        "public",
        lambda: {
            "name": name,
            "theme": theme,
            "avatar": "/api/persona/avatar?pid=taffy",
        },
    )


def _sink(tmp_path, monkeypatch):
    folder = tmp_path / "mail_sink"
    monkeypatch.setenv("TAFFY_EMAIL_SINK_DIR", str(folder))
    monkeypatch.setenv("TAFFY_PUBLIC_ORIGIN", "https://www.taffy.icu")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    _brand(monkeypatch)
    return folder


def _read_mail(folder):
    files = sorted(folder.glob("*.json"))
    assert len(files) == 1
    return json.loads(files[0].read_text(encoding="utf-8"))


def test_发件人显示名跟随身份卡且地址固定(tmp_path, monkeypatch):
    monkeypatch.setenv("TAFFY_EMAIL_ADDRESS", "noreply@mail.taffy.icu")
    _brand(monkeypatch, "大肥鱼")
    raw = mailer.build_from_header()
    display, address = parseaddr(raw)
    assert str(make_header(decode_header(display))) == "大肥鱼"
    assert address == "noreply@mail.taffy.icu"

    _brand(monkeypatch, "小鲸鱼")
    raw2 = mailer.build_from_header()
    display2, address2 = parseaddr(raw2)
    assert str(make_header(decode_header(display2))) == "小鲸鱼"
    assert address2 == "noreply@mail.taffy.icu"


def test_身份卡名字里的换行和尖括号不能注入邮件头(monkeypatch):
    _brand(monkeypatch, "大肥鱼\r\nBcc: x@example.com<script>")
    brand = mailer.current_brand()
    assert "\n" not in brand["name"] and "\r" not in brand["name"]
    assert "<" not in brand["name"] and ">" not in brand["name"]
    assert "大肥鱼" in brand["name"]


def test_验证码邮件是HTML且跟随身份卡主题(tmp_path, monkeypatch):
    folder = _sink(tmp_path, monkeypatch)
    brand = mailer.current_brand()
    result = mailer.send_verification_code("u@example.com", "482916", "register")
    mail = _read_mail(folder)

    assert result["id"].startswith("sink-")
    assert mail["to"] == ["u@example.com"]
    assert "大肥鱼" in mail["subject"]
    assert "482916" in mail["html"]
    assert "10 分钟" in mail["html"]
    assert brand["theme"] in mail["html"]
    assert "u@example.com" not in mail["html"]        # 验证码邮件不暴露收件邮箱
    assert "https://www.taffy.icu/api/persona/avatar" in mail["html"]
    assert "<html" in mail["html"].lower()


def test_改密码邮件包含15分钟链接且链接出现在按钮与纯文本(tmp_path, monkeypatch):
    folder = _sink(tmp_path, monkeypatch)
    url = "https://www.taffy.icu/reset-password?token=abc123"
    mailer.send_password_reset("u@example.com", url, name="大肥鱼")
    mail = _read_mail(folder)
    assert "重置" in mail["subject"]
    assert "15 分钟" in mail["html"]
    assert url in mail["html"]
    assert url in mail["text"]
    assert "大肥鱼" in mail["html"]


def test_改密码按钮背景使用行内样式兼容QQ邮箱(tmp_path, monkeypatch):
    folder = _sink(tmp_path, monkeypatch)
    url = "https://www.taffy.icu/reset-password#token=abc123"
    mailer.send_password_reset("u@example.com", url, name="大肥鱼")
    page = _read_mail(folder)["html"]

    anchor = re.search(r'<a[^>]*>设置新密码</a>', page)
    assert anchor is not None
    assert "background-color:" in anchor.group(0)
    assert "color:#ffffff" in anchor.group(0)
    assert 'style="background-color:' in page


def test_后台群发邮件会转义管理员输入并保留段落(tmp_path, monkeypatch):
    folder = _sink(tmp_path, monkeypatch)
    mailer.send_admin_email(
        "u@example.com",
        "维护通知",
        "第一段 <script>alert(1)</script>\n\n第二段 & 结束",
    )
    mail = _read_mail(folder)
    assert "维护通知" in mail["subject"]
    assert "<script>" not in mail["html"]
    assert "&lt;script&gt;" in mail["html"]
    assert "第二段 &amp; 结束" in mail["html"]
    assert "大肥鱼" in mail["html"]


def test_没有配置key也没有sink时明确报错(tmp_path, monkeypatch):
    monkeypatch.delenv("TAFFY_EMAIL_SINK_DIR", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    with pytest.raises(mailer.MailError, match="邮件服务未配置"):
        mailer.send_email("u@example.com", "主题", "<p>hi</p>")


def test_邮箱地址不会跟着身份卡改变(tmp_path, monkeypatch):
    folder = _sink(tmp_path, monkeypatch)
    monkeypatch.setenv("TAFFY_EMAIL_ADDRESS", "custom@mail.taffy.icu")
    _brand(monkeypatch, "大肥鱼")
    mailer.send_verification_code("u@example.com", "123456", "bind")
    mail = _read_mail(folder)
    assert "custom@mail.taffy.icu" in mail["from"]
    display, address = parseaddr(mail["from"])
    assert str(make_header(decode_header(display))) == "大肥鱼"
    assert address == "custom@mail.taffy.icu"
