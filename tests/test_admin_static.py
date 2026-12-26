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


def test_后台向量页使用统一接口表单():
    """本机与云端都按 OpenAI 兼容接口填写，不再有后端类型选择框。"""
    html = _read("deck", "web", "static", "admin.html")
    js = _read("deck", "web", "static", "admin.js")
    for element_id in (
        "embed-enabled",
        "embed-switch-state",
        "embed-effective",
        "embed-effective-state",
        "embed-effective-note",
        "embed-model",
        "embed-base",
        "embed-key",
        "embed-max-tokens",
        "embed-local-hint",
        "save-embed",
        "kb-status",
    ):
        assert f'id="{element_id}"' in html, element_id
    assert 'id="embed-backend"' not in html
    assert "embed-backend-row" not in html
    assert "embed-local-fields" not in html and "embed-remote-fields" not in html
    assert "embed_effective" in js
    assert "paintEmbedEffective" in js
    assert "data.embed_effective" in js
    assert "embedBackendEl" not in js
    assert "embed-backend" not in js
    # 自适应展示：模型名 / 本机地址不在页面代码里写死
    for hard_coded in ("bge-small-zh-v1.5", "127.0.0.1:18765"):
        assert hard_coded not in html
        assert hard_coded not in js
    assert "/static/admin.js?v=" in html


def test_后台长期记忆配置页():
    """长期记忆有独立配置页：功能开关 + 一套 OpenAI 兼容接口表单，不写死本机值。"""
    html = _read("deck", "web", "static", "admin.html")
    js = _read("deck", "web", "static", "admin.js")
    assert 'data-view="memory"' in html
    for element_id in (
        "memory-feature",
        "memory-feature-state",
        "memory-vector-state",
        "memory-model",
        "memory-base",
        "memory-key",
        "memory-dim",
        "save-memory",
        "memory-save-state",
    ):
        assert f'id="{element_id}"' in html, element_id
    assert "renderMemory" in js
    assert "/api/admin/memory" in js
    # 通用部署：页面不写死本机向量地址或本机模型名
    section = html.split('<section class="view" data-view="memory"', 1)[1].split(
        "<!-- ----------", 1
    )[0]
    for hard_coded in ("bge-small-zh-v1.5", "127.0.0.1:18765"):
        assert hard_coded not in section


def test_后台长期记忆有清key和仅关键词选项():
    """后台必须能清掉已保存的 Key、能单独关语义向量（只按关键词），都不回显 Key。"""
    html = _read("deck", "web", "static", "admin.html")
    js = _read("deck", "web", "static", "admin.js")
    for element_id in (
        "memory-semantic",
        "clear-memory-key",
    ):
        assert f'id="{element_id}"' in html, element_id
    # 前端提交的字段名和后台请求体一致
    assert "memory_semantic_enabled" in js
    assert "memory_key_clear" in js
    # 页面说明「仅关键词 / 清 Key」这两个动作
    section = html.split('<section class="view" data-view="memory"', 1)[1].split(
        "<!-- ----------", 1
    )[0]
    assert "仅关键词" in section
    assert "清除" in section
    # 改过前端脚本就要换缓存版本号，免得用户拿到旧的 admin.js
    assert "/static/admin.js?v=20261226-memory-model" in html


def test_后台长期记忆有独立模型配置卡():
    """独立记忆分析模型在长期记忆页有紧凑配置卡；说明复用、清除与重置，不写死默认值。"""
    html = _read("deck", "web", "static", "admin.html")
    js = _read("deck", "web", "static", "admin.js")
    for element_id in (
        "memory-llm-card",
        "memory-llm-state",
        "memory-llm-model",
        "memory-llm-base",
        "memory-llm-key",
        "memory-llm-thinking",
        "save-memory-llm",
        "clear-memory-llm-key",
        "reset-memory-llm",
        "memory-llm-save-state",
    ):
        assert f'id="{element_id}"' in html, element_id
    assert "renderMemoryModel" in js
    assert "renderMemoryModel(state.memory_model)" in js
    assert "/api/admin/memory-model" in js
    assert "clear_key" in js
    assert "reset: true" in js
    # 卡片在长期记忆页里，和记忆向量配置在一起；原来的表单还在
    section = html.split('<section class="view" data-view="memory"', 1)[1].split(
        "<!-- ----------", 1
    )[0]
    assert 'id="memory-llm-card"' in section
    assert 'id="memory-model"' in section
    # 页面明确说明复用、清除与重置机制
    for word in ("复用", "清除独立 Key", "恢复默认", "不回退", "enable_thinking"):
        assert word in section, word
    # 通用部署：不写死默认模型名或 Key 示例
    for hard_coded in ("deepseek-v4.1-flash", "sk-"):
        assert hard_coded not in section
