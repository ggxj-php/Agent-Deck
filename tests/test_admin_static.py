"""后台静态资源守卫：用户分析必须是 Markdown 渲染的容器，别退回纯文本。"""
import os


def _read(*parts):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, *parts), encoding="utf-8") as fp:
        return fp.read()


def test_分析结果容器是markdown渲染():
    html = _read("deck", "web", "static", "admin.html")
    assert 'class="analysis-md"' in html
    assert 'id="user-analysis-box"' in html
    js = _read("deck", "web", "static", "admin.js")
    assert "function renderMarkdown(" in js
    assert "box.innerHTML = renderMarkdown(" in js
    css = _read("deck", "web", "static", "style.css")
    assert ".analysis-md table" in css


def test_后台向量页按生效配置自适应展示():
    """当前向量后端由接口返回，页面不写死本机模型 / 地址 / 状态。"""
    html = _read("deck", "web", "static", "admin.html")
    js = _read("deck", "web", "static", "admin.js")
    for element_id in (
        "embed-effective",
        "embed-effective-state",
        "embed-effective-note",
        "embed-eff-backend",
        "embed-eff-model",
        "embed-eff-base",
        "embed-eff-dim",
        "embed-eff-fingerprint",
        "embed-backend",
        "embed-backend-state",
        "embed-local-fields",
        "embed-local-model",
        "embed-local-base",
        "embed-local-dim",
        "embed-local-fingerprint",
        "embed-remote-fields",
        "kb-status",
    ):
        assert f'id="{element_id}"' in html, element_id
    # 旧的远程配置控件保留，非本地模式下仍可编辑
    for element_id in ("embed-enabled", "embed-model", "embed-base", "save-embed"):
        assert f'id="{element_id}"' in html, element_id
    assert "embed_effective" in js
    assert "paintEmbedEffective" in js
    assert "data.embed_effective" in js
    assert "embed_backend" in js
    assert "onEmbedBackendChange" in js
    # 自适应展示：模型名 / 本机地址不在页面代码里写死
    for hard_coded in ("bge-small-zh-v1.5", "127.0.0.1:18765"):
        assert hard_coded not in html
        assert hard_coded not in js
    assert "/static/admin.js?v=" in html
