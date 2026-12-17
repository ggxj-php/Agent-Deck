"""技能生命周期策略：清除 / 恢复 / 粘滞 / 续问 / 图片二次路由的行为用例。

只覆盖 deck/skill_policy.py 这一层，不碰数据库、模型和 core。
"""

import pytest

from deck import skill_policy


def _skill(name):
    return {"name": name, "text": f"{name} 技能正文", "hits": ["x"], "clipped": False}


def _route_ppt(text):
    return _skill("ppt-master") if "PPT" in str(text or "") else None


def _route_flow(text):
    return _skill("flow-skill") if "流程图" in str(text or "") else None


def _load(name):
    return _skill(name)


# 原有说法必须继续生效（长词表已换成可组合正则）。
ORIGINAL_CLEAR_PHRASES = (
    "别用技能",
    "不要用技能了",
    "不用技能，直接做",
    "清除技能",
    "禁用技能",
    "取消技能",
    "别再自动加载技能",
    "以后不用技能了",
    "别再使用技能",
    "不要加载技能",
    "别自动套技能",
    "别套用技能",
    "关掉技能",
    "关闭技能",
    "去掉技能",
    "停止使用技能",
    "不需要技能",
)


@pytest.mark.parametrize("text", ORIGINAL_CLEAR_PHRASES)
def test_原有清除说法仍然生效(text):
    assert skill_policy.is_clear_request(text) is True


@pytest.mark.parametrize(
    "text",
    (
        "把技能关掉",
        "不要再用技能了",
        "别加载任何技能",
        "别再自动加技能",
        "不再用技能",
        "技能先关掉",
        "禁用所有技能",
        "别用技能了，好吗？",
    ),
)
def test_清除说法支持常见语序(text):
    assert skill_policy.is_clear_request(text) is True


@pytest.mark.parametrize(
    "text",
    (
        "为什么要禁用技能？",
        "为什么不用技能也能做",
        "禁用技能是什么意思",
        "能不能不用技能",
        "他说「别用技能」",
        "「别用技能」是什么意思",
        "不要关闭技能",
        "别把技能关掉",
        "别关闭技能",
        "直接做吧",
        "帮我画个活动图",
        "技能挺好用的",
    ),
)
def test_疑问引用和反向要求不算清除(text):
    assert skill_policy.is_clear_request(text) is False


def test_清除优先级高于路由和粘滞():
    def _boom(_text):
        raise AssertionError("明确清除的这一轮不允许再走路由")

    decision = skill_policy.start_turn(
        "别用技能，直接回答我",
        sticky=["demo"],
        route=_boom,
        load=_load,
    )
    assert decision["source"] == "clear"
    assert decision["skill"] is None
    assert decision["disabled"] is True
    assert decision["sticky"] == []
    assert decision["allow_image_route"] is False


# ---------------- 图片：禁用后不能把技能带回来，通知只发一条 ----------------


def test_禁用态带图不再二次路由():
    decision = skill_policy.start_turn("看看这张图", disabled=True, has_image=True)
    assert decision["allow_image_route"] is False
    assert decision["skill"] is None
    assert decision["disabled"] is True
    assert skill_policy.apply_image_route(decision, _skill("db-calc-solver")) == ""
    assert decision["skill"] is None


def test_清除轮图片也不能重启技能():
    decision = skill_policy.start_turn(
        "别用技能，直接看图", has_image=True, route=lambda _text: _skill("demo")
    )
    assert decision["cleared"] is True
    assert skill_policy.apply_image_route(decision, _skill("usecase-skill")) == ""
    assert decision["skill"] is None


def test_带图轮技通知只发一次():
    decision = skill_policy.start_turn(
        "帮我做个PPT", has_image=True, route=_route_ppt, load=_load
    )
    assert decision["defer_notice"] is True
    notices = [
        skill_policy.apply_image_route(decision, _skill("ppt-master")),
        skill_policy.apply_image_route(decision, _skill("ppt-master")),
    ]
    assert sum(1 for item in notices if item) == 1
    assert "ppt-master" in notices[0]


def test_图片摘要可以换成更具体的技能但只通知一次():
    decision = skill_policy.start_turn(
        "帮我做个PPT", has_image=True, route=_route_ppt, load=_load
    )
    notice = skill_policy.apply_image_route(decision, _skill("archify"))
    assert notice and "archify" in notice
    assert decision["source"] == "image"
    assert skill_policy.apply_image_route(decision, _skill("archify")) == ""


# ---------------- 恢复 ----------------


@pytest.mark.parametrize(
    "text", ("恢复技能", "把技能恢复吧", "重新启用技能", "恢复技能好吗？", "启用技能")
)
def test_明确恢复解除禁用(text):
    decision = skill_policy.start_turn(text, disabled=True, load=_load)
    assert decision["source"] == "resume"
    assert decision["disabled"] is False
    assert decision["sticky"] == []
    assert decision["skill"] is None
    assert decision["notice"]
    assert decision["allow_image_route"] is False


@pytest.mark.parametrize("text", ("怎么恢复技能", "恢复原来的技能"))
def test_恢复只看明确要求(text):
    decision = skill_policy.start_turn(text, disabled=True)
    assert decision["source"] != "resume"
    assert decision["disabled"] is True


def test_恢复后新明确文字任务照常唤回():
    decision = skill_policy.start_turn(
        "恢复技能，然后帮我做个PPT", disabled=True, route=_route_ppt, load=_load
    )
    assert decision["source"] == "route"
    assert decision["disabled"] is False
    assert decision["sticky"] == ["ppt-master"]


# ---------------- 粘滞与续问 ----------------


def test_普通新话题释放粘滞():
    decision = skill_policy.start_turn("今晚吃什么", sticky=["db-calc-solver"], load=_load)
    assert decision["source"] == "release"
    assert decision["sticky"] == []


@pytest.mark.parametrize("text", ("第六小问再写一次", "继续", "把上面那段改成英文"))
def test_短续问保留技能(text):
    decision = skill_policy.start_turn(text, sticky=["db-calc-solver"], load=_load)
    assert decision["source"] == "sticky"
    assert decision["skill"]["name"] == "db-calc-solver"


def test_长续问有清晰指代不切断():
    text = "接着刚才那个数据库第三小问，" + "把投影再写一次并按题目要求核对每个属性名，" * 3
    assert len("".join(text.split())) > skill_policy._CONTINUATION_MAX_LEN
    decision = skill_policy.start_turn(text, sticky=["db-calc-solver"], load=_load)
    assert decision["source"] == "sticky"
    assert decision["skill"]["name"] == "db-calc-solver"


def test_长新话题不误接旧技能():
    text = (
        "帮我写一份关于数据库索引优化的汇报材料，"
        + "要有背景、现状、问题分析和改进方案，" * 2
        + "篇幅三千字，风格正式一点。"
    )
    assert len("".join(text.split())) > skill_policy._CONTINUATION_MAX_LEN
    decision = skill_policy.start_turn(text, sticky=["db-calc-solver"], load=_load)
    assert decision["source"] == "release"
    assert decision["sticky"] == []


def test_续问判定不把普通句子算进来():
    assert skill_policy.is_continuation("第六小问再写一次")
    assert skill_policy.is_continuation("继续")
    assert skill_policy.is_continuation("把上面那段改成英文")
    assert not skill_policy.is_continuation("今天天气怎么样")
    assert not skill_policy.is_continuation("再来个笑话")


def test_粘滞技能加载失败就丢掉():
    decision = skill_policy.start_turn(
        "继续", sticky=["gone"], load=lambda _name: None
    )
    assert decision["source"] == "drop"
    assert decision["sticky"] == []


# ---------------- 旧历史回填与工具补路由 ----------------


def test_明显续问可按旧历史回填():
    decision = skill_policy.start_turn(
        "把刚才的图再画一遍", history_text="帮我画个流程图", route=_route_flow, load=_load
    )
    assert decision["source"] == "history"
    assert decision["skill"]["name"] == "flow-skill"


def test_普通新话题不按旧历史回填():
    decision = skill_policy.start_turn(
        "今晚吃什么", history_text="帮我画个流程图", route=_route_flow, load=_load
    )
    assert decision["source"] == "none"
    assert decision["skill"] is None


def test_禁用后工具结果不再补路由():
    cleared = skill_policy.start_turn("别用技能")
    assert skill_policy.allow_read_reroute(cleared) is False
    assert skill_policy.apply_read_reroute(cleared, _skill("diagram")) == ""
    disabled = skill_policy.start_turn("你好", disabled=True)
    assert skill_policy.allow_read_reroute(disabled) is False


def test_清除后新明确任务可以重新命中():
    decision = skill_policy.start_turn(
        "画个活动图", disabled=True, route=lambda _text: _skill("diagram"), load=_load
    )
    assert decision["source"] == "route"
    assert decision["disabled"] is False
    assert decision["sticky"] == ["diagram"]


# ---------------- 否定恢复 / 复合句（回归） ----------------


@pytest.mark.parametrize(
    "text",
    ("不要恢复技能", "先别重新启用技能", "别把技能恢复", "不用恢复技能", "千万别恢复技能"),
)
def test_否定恢复不唤醒(text):
    assert skill_policy.is_resume_request(text) is False
    decision = skill_policy.start_turn(text, disabled=True)
    assert decision["source"] != "resume"
    assert decision["disabled"] is True


@pytest.mark.parametrize("text", ("请恢复技能", "以后恢复技能", "把技能恢复了再继续"))
def test_肯定恢复仍然生效(text):
    assert skill_policy.is_resume_request(text) is True


@pytest.mark.parametrize(
    "text",
    (
        "别用技能，怎么做这道题？",
        "禁用技能，这道题怎么解",
        "不用技能，帮我看看这段代码",
    ),
)
def test_逗号后的疑问不掩盖禁用(text):
    assert skill_policy.is_clear_request(text) is True


def test_复合句禁用走清除分支():
    decision = skill_policy.start_turn("别用技能，怎么做这道题？", has_image=False)
    assert decision["source"] == "clear"
    assert decision["disabled"] is True
    assert decision["allow_image_route"] is False


@pytest.mark.parametrize("text", ("为什么要禁用技能？", "禁用技能是什么意思", "能不能不用技能"))
def test_整句疑问仍不算禁用(text):
    assert skill_policy.is_clear_request(text) is False


def test_反向要求不受分句影响():
    assert skill_policy.is_clear_request("不要关闭技能，谢谢") is False
    assert skill_policy.is_clear_request("别把技能关掉，我还要用") is False
