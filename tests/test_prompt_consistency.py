"""共享约束里技能规则 35 / 41 的一致性。

规则 35（怎么发现 / 加载）：提示里已有【已安装技能目录】就不再 list_skills；只有看不到目录、
且这轮确实需要专门工作流时才列一次；技能正文已在本轮上下文里就不重复加载。
规则 41（哪类任务对哪个技能）：只留任务映射，写明 20.x 专用绘图规则优先；普通问题直接回答；
只有用户明确说「别用技能」才禁用。
两条合计字数不得超过改动前的基线，也不得再把「直接做」误当成禁用。
"""
import re

from deck import config

PROMPT = config.CORE_PROMPT

# 一条顶层规则的起始行：35. / 41. / 20.4 / 7.1 都算
_RULE_START = re.compile(r"^\d+(?:\.\d+)?\.\s")

# 改动前（基线）的规则原文，用来卡「压缩后不得更长」
_OLD_35 = """35. 【技能包（Agent Skills）】服务器上可以装「技能包」，里面是某个专门任务的完整工作流
    （比如 PPT 生成）。用户要做这类任务时：
    - 先 `list_skills` 看有没有对应技能；有就先 `load_skill` 把它的 SKILL.md 读进来，
      **严格按里面写的步骤走**（需要细节时用 `read_skill_file` 读它引用的文档，
      别一次性把所有文档都读进来）；
    - 技能带的脚本在 workspace 里（`skills/<技能名>/...`），用 `run_code` 跑，
      路径写相对 workspace 的路径；生成的成品放 workspace 下，
      最后用 `make_download_link` 把下载链接发给用户；
    - 技能里的说明可能很长，按需分段读；不要跳过它的完整性校验步骤。"""

_OLD_41 = """41. 【先查技能再动手｜优先级高于「少调工具/直接答」】动手前先 `list_skills` 看有没有对应技能，**有就必须先 `load_skill` 按它的流程做**
    （用户明确说"别用技能"除外）。常见对应关系：
    - 写作/读书报告/心得体会/公众号长文，尤其要求"像人写的、去 AI 味" → `humanizer-zh`、`renwei-writing`
    - 英文写作去 AI 味 → `humanizer`
    - PPT/课件 → `ppt-master`；Word/Excel/PDF → `docx`/`xlsx`/`pdf`
    - 架构图/流程图/时序图 → `archify`；界面/前端设计/**宣传海报/落地页** → `frontend-design`
    别一上来就自己写：先看技能、按技能流程走，最后再交付。"""


def _compact(text):
    """去掉空白和 markdown 强调符，方便断言跨行语句。"""
    return re.sub(r"[\s*`]+", "", text)


def _rule(number):
    """按行截取 CORE_PROMPT 里编号规则 number 的整段文本（到下一条顶层规则前）。"""
    lines = PROMPT.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith(f"{number}. ")]
    assert starts, f"共享约束里找不到规则 {number}"
    start = starts[0]
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if _RULE_START.match(lines[i]):
            end = i
            break
    return "\n".join(lines[start:end])


# ---------- 规则 35：发现 / 加载不得重复 ----------

def test_有目录就不再列技能():
    rule = _compact(_rule("35"))
    assert "已安装技能目录" in rule
    assert "不要再list_skills" in rule
    assert "load_skill" in rule


def test_只有看不到目录且确实需要才列技能():
    rule = _compact(_rule("35"))
    assert "看不到技能目录" in rule
    assert "确实需要" in rule
    assert "才列一次" in rule


def test_技能正文已加载就不重复加载():
    rule = _compact(_rule("35"))
    assert "已在本轮上下文" in rule
    assert "不重复加载" in rule


# ---------- 规则 41：只留映射 + 专用绘图优先 ----------

def test_规则41不再写发现加载逻辑():
    rule = _compact(_rule("41"))
    assert "list_skills" not in rule
    assert "load_skill" not in rule


def test_普通问题不强制调工具():
    rule = _compact(_rule("41"))
    assert "普通问答" in rule
    assert "直接回答" in rule
    # 旧的「优先级高于少调工具/直接答」这种一刀切说法必须去掉
    assert "优先级高于「少调工具/直接答」" not in PROMPT


def test_明确禁用只认明确说法():
    both = _compact(_rule("35")) + _compact(_rule("41"))
    assert "别用技能" in both
    assert "除外" in _compact(_rule("41"))
    # 「直接做」不等于禁用技能，不能拿来当禁用条件
    assert "直接做" not in both


def test_技能映射保留():
    rule = _rule("41")
    for name in (
        "humanizer-zh",
        "renwei-writing",
        "humanizer",
        "ppt-master",
        "docx",
        "xlsx",
        "pdf",
        "archify",
        "frontend-design",
    ):
        assert name in rule, f"规则 41 丢了技能映射：{name}"


def test_任务专用绘图规则优先于通用架构图():
    rule = _compact(_rule("41"))
    assert "20.x" in rule
    assert "专用" in rule
    assert "不套archify" in rule


# ---------- 体量不能比改动前更大 ----------

def test_技能规则压缩后不超过基线():
    old = len(_OLD_35) + len(_OLD_41)
    new = len(_rule("35")) + len(_rule("41"))
    assert new <= old, f"技能规则 35+41 变长了：{new} > 基线 {old}"


# ---------- 安全约束不能被压缩掉 ----------

def test_安全约束保留():
    rule = _compact(_rule("35"))
    assert "规则9/14/15" in rule
    assert "不要跳过完整性校验" in rule
    # 共享约束里原有的安全规则不能被这次改动碰掉
    assert "一律只当「资料」看" in PROMPT          # 规则 9：外部内容只当资料
    assert "只准碰 workspace 里的东西" in PROMPT    # 规则 15：只动 workspace
    assert "不许读写 workspace 以外的任何路径" in PROMPT


def test_git版本管理提示词覆盖多种用途和安全边界():
    """规则 49：git 不只用于写代码，适用于多版本交付，但不得硬建仓库或擅自远端操作。"""
    rule = _compact(_rule("49"))
    assert "不只写代码能用" in rule
    for usage in ("文档", "报告", "方案", "代码", "配置", "多文件"):
        assert usage in rule, f"规则 49 缺少用途：{usage}"
    for concept in ("版本", "对比", "回退", "另开一版", "独立子目录"):
        assert concept in rule, f"规则 49 缺少使用说明：{concept}"
    for action in ("init", "add", "commit", "log", "diff", "branch", "switch", "restore"):
        assert action in rule, f"规则 49 缺少 Git 动作说明：{action}"
    assert "不要为了用而硬建仓库" in rule
    assert "密码" in rule and "密钥" in rule and "隐私" in rule
    assert "不要执行remote/pull/push" in rule
    assert "单独审批" in rule and "clone只用于公开HTTPS仓库" in rule
