from deck.tools import usecase_review


def _raw():
    return {
        "model": {
            "actors": [{"id": "a", "label": "用户"}],
            "use_cases": [{"id": "u", "label": "选择时间"}],
            "relations": [{"type": "association", "from": "a", "to": "u"}],
        }
    }


def test_subflow_high_confidence_blocks(monkeypatch):
    monkeypatch.setattr(
        usecase_review.llm,
        "complete",
        lambda *args, **kwargs: (
            '{"items":[{"id":"u","verdict":"subflow","confidence":0.9,"reason":"流程步骤"}]}'
        ),
    )
    out = usecase_review.review_usecase_granularity(
        {"source_clauses": ["用户挂号时选择时间"]}, _raw()
    )
    assert any(d["code"] == "UC030" and d["severity"] == "warning" for d in out["diagnostics"])


def test_review_failure_is_warning(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("api down")

    monkeypatch.setattr(usecase_review.llm, "complete", boom)
    out = usecase_review.review_usecase_granularity(
        {"source_clauses": ["另一道题的用户操作"]}, _raw()
    )
    assert any(d["code"] == "UC_REVIEW_SKIPPED" for d in out["diagnostics"])
    assert not any(d["severity"] == "error" for d in out["diagnostics"])


def test_missing_goal_high_confidence_blocks(monkeypatch):
    monkeypatch.setattr(
        usecase_review.llm,
        "complete",
        lambda *args, **kwargs: (
            '{"items":[],"missing_goals":[{"actor":"用户","goal":"生成预约号","confidence":0.9,"reason":"原题明确"}],"wrong_relations":[]}'
        ),
    )
    out = usecase_review.review_usecase_granularity(
        {"source_clauses": ["预约成功后生成预约号"]}, _raw()
    )
    assert any(d["code"] == "UC031" and d["severity"] == "warning" for d in out["diagnostics"])


def test_wrong_relation_high_confidence_blocks(monkeypatch):
    monkeypatch.setattr(
        usecase_review.llm,
        "complete",
        lambda *args, **kwargs: (
            '{"items":[],"missing_goals":[],"wrong_relations":[{"from":"审核","to":"注册","expected":"extend","confidence":0.9,"reason":"审核通过后注册"}]}'
        ),
    )
    out = usecase_review.review_usecase_granularity(
        {"source_clauses": ["审核通过后成为注册用户"]}, _raw()
    )
    assert any(d["code"] == "UC032" and d["severity"] == "warning" for d in out["diagnostics"])
