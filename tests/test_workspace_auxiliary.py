from deck import git_actions, git_store, sandbox
from deck.tools import browser, download


def test_independent_browser_and_git_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(git_actions, 'remote_store_root', lambda: str(tmp_path))
    monkeypatch.setattr(download, 'current_owner', lambda: 12)
    monkeypatch.setattr(sandbox, 'current_owner', lambda: 12)
    keys = []
    for sid in ('first', 'second', 'first'):
        monkeypatch.setattr(sandbox, 'current_session', lambda sid=sid: sid)
        keys.append((browser._owner(), git_store._project_path('repo'),
                     git_actions.origin_record_path(12, 'repo')))
    assert keys[0] == keys[2]
    assert all(a != b for a, b in zip(keys[0], keys[1]))
