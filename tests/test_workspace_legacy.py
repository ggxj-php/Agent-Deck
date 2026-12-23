import json
from pathlib import Path

import pytest

from deck import sandbox, uploads


@pytest.fixture
def old(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, 'WORKSPACE', str(tmp_path))
    monkeypatch.setattr(sandbox, 'current_owner', lambda: 100)
    monkeypatch.setattr(sandbox, 'current_session', lambda: 'other')
    monkeypatch.setattr(uploads, 'INDEX_PATH', str(tmp_path / 'index.json'))
    monkeypatch.setattr(uploads, 'STAGING_DIR', str(tmp_path / 'staging'))
    path = Path(sandbox.user_container(100)) / 'uploads'
    path.mkdir()
    (path / 'legacy.jpg').write_bytes(b'old')
    Path(uploads.INDEX_PATH).write_text(json.dumps({
        'legacy': {'owner': 100, 'file': 'legacy.jpg', 'mime': 'image/jpeg'},
        'oldfile': {'owner': 100, 'file': 'oldfile.doc', 'kind': 'file'},
    }))
    return path


def test_legacy_index_survives_and_is_not_model_input(old):
    uploads.sweep()
    assert uploads.owner_of('legacy') == 100
    assert not uploads.data_url('legacy', owner=100)
    assert uploads.data_url('legacy', owner=100, account_wide=True).endswith('b2xk')
    assert not uploads.data_url('legacy', owner=101, account_wide=True)
    assert not uploads.file_info('oldfile', owner=100)
    assert not uploads.bind_file('oldfile', 100, 'other')
    assert (old / 'legacy.jpg').read_bytes() == b'old'


def test_bind_does_not_replace_existing_file(old):
    meta, err = uploads.save_file('a.txt', 'data:text/plain;base64,dHdv', owner=100, staging=True)
    assert not err
    dst = Path(sandbox.user_workspace()) / 'uploads' / (meta['id'] + '.txt')
    dst.parent.mkdir(exist_ok=True)
    dst.write_bytes(b'one')
    assert not uploads.bind_file(meta['id'], 100, 'other')
    assert dst.read_bytes() == b'one'
