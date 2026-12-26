"""邮箱相关页面静态断言：关键入口/表单/步骤都在，且没有重复的改密码监听。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "deck" / "web" / "static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


def test_登录页有邮箱登录注册和两步忘记密码():
    html = read("login.html")
    for needle in (
        'id="login-name"', '用户名 / 邮箱', 'id="forgot-open"',
        'id="forgot-id"', 'id="forgot-step1"', 'id="forgot-step2"',
        'id="forgot-masked"', 'id="forgot-email"', 'id="forgot-submit"',
        'id="tab-reg-email"', 'id="reg-email"', 'id="reg-send-code"',
        'id="tab-reg-invite"', 'id="reg-invite"', 'id="reg-captcha"',
    ):
        assert needle in html, needle
    assert "还没有绑定邮箱" in html
    assert "没有找到这个用户名" in html
    assert "identifier" in html and "purpose: 'register'" in html


def test_重置密码页和路由在():
    html = read("reset-password.html")
    for needle in ('id="reset-form"', 'id="reset-password"', 'id="reset-confirm"',
                   'id="reset-submit"', "/api/auth/password/reset"):
        assert needle in html, needle
    app = (ROOT / "deck" / "web" / "app.py").read_text(encoding="utf-8")
    assert '@app.get("/reset-password"' in app
    assert '"/reset-password"' in app
    assert "/api/auth/password/reset/hint" in app


def test_首页有绑定邮箱入口和多邮箱用户中心且无重复改密码监听():
    html = read("index.html")
    js = read("app.js")
    for needle in ('id="side-bind-email"', 'id="user-email-list"',
                   'id="bind-form"', 'id="bind-send-code"',
                   'id="user-reset-form"', 'id="user-reset-email"'):
        assert needle in html, needle
    for needle in ("function renderUserEmails", "function openBindForm",
                   "function startEmailCountdown", "/api/auth/email/bind",
                   "/api/auth/password/reset/request"):
        assert needle in js, needle
    # 之前同一表单挂了两个 submit 监听，提交一次会发两次改密码请求；保持只挂一次
    assert js.count("document.getElementById('pass-form').addEventListener") == 1
    assert js.count("function closePassModal") == 0


def test_后台有精简用户表_详细弹层和发邮件页():
    html = read("admin.html")
    js = read("admin.js")
    for needle in ('id="user-detail-modal"', 'id="user-detail-body"',
                   'data-view="email"', 'id="email-subject"', 'id="email-body"',
                   'id="email-send"', 'id="email-recipient-list"'):
        assert needle in html, needle
    assert "showUserDetail" in js and "loadEmailPage" in js
    assert "function paintEmailResult" in js
    assert "/api/admin/email/send" in js and "/api/admin/email/recipients" in js
    table_head = html.split('<tbody id="user-rows">', 1)[0].split("<thead>", 1)[-1]
    assert "IP 归属地" not in table_head


def test_fragment_cleared_before_submit():
    html = read('reset-password.html')
    assert html.index('location.hash') < html.index('history.replaceState') < html.index('fetch(')


def test_admin_job_resume():
    js = read('admin.js')
    assert '/api/admin/email/jobs/' in js and 'latest_job' in js
    assert '请不要关闭页面' not in js[js.index('async function loadEmailPage'):js.index('let personaList')]
    assert '单次最多 200 个邮箱' not in read('admin.html')
