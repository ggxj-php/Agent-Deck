import pytest

from deck import core, sandbox, state_store


@pytest.fixture(autouse=True)
def _restore_sandbox():
    old_owner = sandbox.current_owner()
    old_session = sandbox.current_session()
    try:
        state_store.delete("task_manifest")
    except Exception:  # noqa: BLE001
        pass
    yield
    try:
        state_store.delete("task_manifest")
    except Exception:  # noqa: BLE001
        pass
    sandbox.set_owner(old_owner)
    sandbox.set_session(old_session)


def _reset():
    sandbox.set_owner("deliverable_policy_test")
    sandbox.set_session("s")




def _reset():
    sandbox.set_owner("deliverable_policy_test")
    sandbox.set_session("s")
    state_store.delete("task_manifest")


def test_no_manifest_keeps_model_flag():
    _reset()
    assert core._artifact_is_deliverable({"deliverable": True, "saved_path": "figs/a.png"}) is True
    assert core._artifact_is_deliverable({"deliverable": False, "saved_path": "figs/a.png"}) is False


def test_manifest_deliverables_override_intermediate_flag():
    _reset()
    state_store.set("task_manifest", {"deliverables": [
        {"type": "docx", "path": "out/final.docx"},
    ]})
    assert core._artifact_is_deliverable({"deliverable": True, "saved_path": "figs/q1.png"}) is False
    assert core._artifact_is_deliverable({"deliverable": False, "saved_path": "out/final.docx"}) is True
    state_store.delete("task_manifest")
