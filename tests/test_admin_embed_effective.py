"""后台向量状态：页面按后端配置自适应展示，并允许在本机 / 远程云端后端间切换。"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from deck import settings
from deck.kb import embed, local_bge
from deck.web import admin as admin_mod


def _patch_range(monkeypatch, *, active=True, model="runtime-remote-model",
                 base="https://embed.example/v1", key_source="env",
                 base_source="default", signature="runtime-remote-fp"):
    monkeypatch.setattr(admin_mod.settings, "embed_on", lambda: active)
    monkeypatch.setattr(admin_mod.settings, "embed_model", lambda: model)
    monkeypatch.setattr(admin_mod.settings, "embed_base_url", lambda: base)
    monkeypatch.setattr(admin_mod.settings, "embed_key_source", lambda: key_source)
    monkeypatch.setattr(admin_mod.settings, "embed_base_source", lambda: base_source)
    monkeypatch.setattr(embed, "signature", lambda: signature)


def _patch_backend(monkeypatch, *, backend="local", local_available=True, preference="",
                   switch=None):
    monkeypatch.setattr(admin_mod.settings, "embed_backend", lambda: backend)
    monkeypatch.setattr(admin_mod.settings, "embed_local_available", lambda: local_available)
    monkeypatch.setattr(admin_mod.settings, "embed_backend_pref", lambda: preference)
    monkeypatch.setattr(admin_mod.settings, "embed_switch", lambda: switch)


def test_本机后端的展示值随运行配置变化(monkeypatch):
    monkeypatch.setattr(local_bge, "MODEL", "runtime-local-model")
    monkeypatch.setattr(local_bge, "BGE_URL", "http://127.0.0.1:12345/v1/embeddings")
    monkeypatch.setattr(local_bge, "DIM", 768)
    monkeypatch.setattr(local_bge, "signature", lambda: "runtime-local-fingerprint")
    _patch_range(monkeypatch, active=False, model="", base="", signature="")
    _patch_backend(monkeypatch, backend="local", local_available=True, preference="local")

    view = admin_mod._embed_effective_view()

    assert view["backend"] == "local"
    assert view["active"] is True
    assert view["switch"] is None
    assert view["selected"] == "local"
    assert view["editable"] is False
    assert view["local_available"] is True
    assert view["model"] == "runtime-local-model"
    assert view["base_url"] == "http://127.0.0.1:12345/v1/embeddings"
    assert view["dimension"] == 768
    assert view["fingerprint"] == "runtime-local-fingerprint"
    assert view["local"] == {
        "available": True,
        "model": "runtime-local-model",
        "base_url": "http://127.0.0.1:12345/v1/embeddings",
        "dimension": 768,
        "fingerprint": "runtime-local-fingerprint",
    }
    assert "key_source" not in view["local"]
    assert not any("token" in key.lower() for key in view)


def test_远程后端的展示值来自当前设置且保留本机配置(monkeypatch):
    monkeypatch.setattr(local_bge, "MODEL", "runtime-local-model")
    monkeypatch.setattr(local_bge, "BGE_URL", "http://127.0.0.1:12345/v1/embeddings")
    monkeypatch.setattr(local_bge, "DIM", 768)
    monkeypatch.setattr(local_bge, "signature", lambda: "runtime-local-fingerprint")
    _patch_range(monkeypatch, active=True, model="runtime-remote-model",
                 base="https://embed.example/v1", key_source="admin",
                 base_source="admin", signature="runtime-remote-fp")
    _patch_backend(monkeypatch, backend="remote", local_available=True, preference="remote")

    view = admin_mod._embed_effective_view()

    assert view["backend"] == "remote"
    assert view["active"] is True
    assert view["switch"] is None
    assert view["selected"] == "remote"
    assert view["editable"] is True
    assert view["local_available"] is True
    assert view["model"] == "runtime-remote-model"
    assert view["base_url"] == "https://embed.example/v1"
    assert view["dimension"] == admin_mod.EMBED_DIM
    assert view["fingerprint"] == "runtime-remote-fp"
    assert view["key_source"] == "admin"
    assert view["source"] == "admin"
    assert view["local"]["model"] == "runtime-local-model"
    assert view["remote"]["active"] is True
    assert view["remote"]["model"] == "runtime-remote-model"


def test_远程配置未启用时展示未启用但可编辑(monkeypatch):
    _patch_range(monkeypatch, active=False, model="", base="", signature="")
    _patch_backend(monkeypatch, backend="remote", local_available=True, preference="")

    view = admin_mod._embed_effective_view()

    assert view["backend"] == "remote"
    assert view["active"] is False
    assert view["switch"] is None
    assert view["selected"] == "remote"
    assert view["editable"] is True
    assert view["model"] == ""
    assert view["base_url"] == ""
    assert view["fingerprint"] == ""
    assert view["dimension"] == admin_mod.EMBED_DIM


def test_本机未配置时不能切到本机后端(monkeypatch):
    _patch_range(monkeypatch, active=False, model="", base="", signature="")
    _patch_backend(monkeypatch, backend="local", local_available=False, preference="local")

    view = admin_mod._embed_effective_view()

    assert view["backend"] == "local"
    assert view["active"] is False
    assert view["switch"] is None
    assert view["selected"] == "local"
    assert view["local_available"] is False
    assert view["model"] == ""
    assert view["local"]["available"] is False


def test_关闭总开关时本机后端显示未启用(monkeypatch):
    monkeypatch.setattr(local_bge, "MODEL", "runtime-local-model")
    monkeypatch.setattr(local_bge, "BGE_URL", "http://127.0.0.1:12345/v1/embeddings")
    monkeypatch.setattr(local_bge, "DIM", 768)
    monkeypatch.setattr(local_bge, "signature", lambda: "runtime-local-fingerprint")
    _patch_range(monkeypatch, active=False, model="", base="", signature="")
    _patch_backend(monkeypatch, backend="local", local_available=True,
                   preference="local", switch=False)

    view = admin_mod._embed_effective_view()

    assert view["backend"] == "local"
    assert view["active"] is False
    assert view["switch"] is False
    assert view["local_available"] is True
    assert view["model"] == "runtime-local-model"
    assert view["local"]["model"] == "runtime-local-model"


def test_保存可切到远程并同时保存远程配置(monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    monkeypatch.setattr(admin_mod, "_state", lambda: {"ok": True})
    monkeypatch.setattr(admin_mod.settings, "embed_local_available", lambda: True)
    saved = {}
    monkeypatch.setattr(admin_mod.settings, "set_embed_backend",
                        lambda value: saved.__setitem__("backend", value))
    monkeypatch.setattr(admin_mod.settings, "update_embed",
                        lambda model, base, key: saved.update(model=model, base=base, key=key))
    monkeypatch.setattr(admin_mod.settings, "set_embed_enabled",
                        lambda value: saved.__setitem__("enabled", value))
    monkeypatch.setattr(admin_mod.settings, "set_embed_max_tokens",
                        lambda value: saved.__setitem__("max_tokens", value))
    req = admin_mod.EmbedRequest(
        embed_backend="remote",
        embed_model="cloud-model",
        embed_base_url="https://cloud.example/v1",
        embed_key="test-key",
        embed_enabled=True,
    )

    result = admin_mod.save_embed(req, SimpleNamespace())

    assert result == {"ok": True}
    assert saved == {
        "backend": "remote",
        "enabled": True,
        "model": "cloud-model",
        "base": "https://cloud.example/v1",
        "key": "test-key",
    }


def test_保存切回本机时只切换后端不碰远程字段(monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    monkeypatch.setattr(admin_mod, "_state", lambda: {"ok": True})
    monkeypatch.setattr(admin_mod.settings, "embed_local_available", lambda: True)
    touched = []
    monkeypatch.setattr(admin_mod.settings, "set_embed_backend", lambda value: touched.append(("backend", value)))
    monkeypatch.setattr(admin_mod.settings, "update_embed", lambda *a: touched.append(("update", a)))
    monkeypatch.setattr(admin_mod.settings, "set_embed_enabled", lambda value: touched.append(("enabled", value)))
    monkeypatch.setattr(admin_mod.settings, "set_embed_max_tokens", lambda value: touched.append(("max", value)))

    result = admin_mod.save_embed(admin_mod.EmbedRequest(embed_backend="local"), SimpleNamespace())

    assert result == {"ok": True}
    assert touched == [("backend", "local")]


def test_本机未配置时保存切到本机被拒(monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    monkeypatch.setattr(admin_mod.settings, "embed_local_available", lambda: False)
    touched = []
    monkeypatch.setattr(admin_mod.settings, "set_embed_backend", lambda value: touched.append(value))

    with pytest.raises(HTTPException) as exc:
        admin_mod.save_embed(admin_mod.EmbedRequest(embed_backend="local"), SimpleNamespace())

    assert exc.value.status_code == 400
    assert "本机向量服务" in exc.value.detail
    assert touched == []


def test_本机模式下关闭总开关会持久化(monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)
    monkeypatch.setattr(admin_mod, "_state", lambda: {"ok": True})
    monkeypatch.setattr(admin_mod.settings, "embed_local_available", lambda: True)
    touched = {}
    monkeypatch.setattr(admin_mod.settings, "set_embed_backend",
                        lambda value: touched.__setitem__("backend", value))
    monkeypatch.setattr(admin_mod.settings, "set_embed_enabled",
                        lambda value: touched.__setitem__("enabled", value))
    monkeypatch.setattr(admin_mod.settings, "update_embed",
                        lambda *a: touched.__setitem__("update", a))

    result = admin_mod.save_embed(
        admin_mod.EmbedRequest(embed_backend="local", embed_enabled=False),
        SimpleNamespace(),
    )

    assert result == {"ok": True}
    assert touched == {"enabled": False, "backend": "local"}


def test_非法向量后端被拒(monkeypatch):
    monkeypatch.setattr(admin_mod, "_require", lambda request: None)

    with pytest.raises(HTTPException) as exc:
        admin_mod.save_embed(admin_mod.EmbedRequest(embed_backend="bogus"), SimpleNamespace())

    assert exc.value.status_code == 400


def test_后台选择持久化并影响后端选择(monkeypatch, tmp_path):
    path = tmp_path / "admin.json"
    monkeypatch.setattr(settings, "SETTINGS_PATH", str(path))
    monkeypatch.setattr(settings, "_cache", None)
    monkeypatch.setenv("TAFFY_KB_BGE_DB", str(tmp_path / "vectors.sqlite"))

    assert settings.embed_backend_pref() == ""
    assert settings.embed_backend() == "local"

    settings.set_embed_backend("remote")
    assert settings.embed_backend_pref() == "remote"
    assert settings.embed_backend() == "remote"

    settings.set_embed_backend("local")
    assert settings.embed_backend() == "local"

    with pytest.raises(ValueError):
        settings.set_embed_backend("bogus")


def test_后台状态对外包含生效向量信息(monkeypatch):
    sentinel = {"backend": "local", "active": True}
    monkeypatch.setattr(admin_mod, "_embed_effective_view", lambda: sentinel)

    state = admin_mod._state()

    assert state["embed_effective"] is sentinel
