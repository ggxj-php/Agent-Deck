"""技能生命周期策略：这一轮到底该不该用技能、用哪个。

core.ask_stream 只按这里的结论去加载 / 注入 / 通知；技能怎么发现仍在 skills.py，
怎么按触发词打分仍在 skill_router.py。把「清除 / 恢复 / 粘滞 / 续问 / 旧历史回填 /
图片二次路由」的判定集中在这里，是为了：

1. 规则只有一份，core 里不再散落一堆 if/else；
2. 可以单独单测，不依赖数据库和模型。

和用户确认过的口径：
- 用户明确禁用 / 清除技能时优先级最高：这一轮的文字、图片、旧历史都不能让技能
  重新生效；之后也不能从旧历史回填，图片摘要同样不能把技能带回来（禁用态下
  allow_image_route 恒为 False）。只有用户**新提出**的明确任务（本轮文字命中路由）
  才重新启用。
- 用户明确要求恢复技能时解除禁用（source=resume），这一轮不主动装技能，之后
  重新按正常规则匹配。
- 会话里记住的技能（sticky）只服务于真正的续问；普通新话题不仅不注入，还要释放
  sticky，免得「数据库 → 晚饭 → 继续」把旧技能复活。长句续问只要带清晰指代
  （上面 / 刚才 / 这题 / 接着 …）就不算新话题、不切断。
- 旧历史回填只用于「明显续问 + 紧邻的这一轮还是技能任务」的老会话，不做无条件
  全量回填，避免陈旧历史误恢复。
- 带图轮要等图片摘要出来再定技能、再发通知，同一轮只发一条，避免两条互相矛盾。
- 决策来源统一记在 source 里（route / resume / sticky / history / image / clear /
  drop / release / none），方便观测和排查。

清除和续问都不维护长词表：清除用「停用动词 + 可选副词 + 用/加载 + 技能」的
可组合正则，并在句子层面排除疑问、引述和反向要求；续问只用少量通用标记，
不按技能名硬编码。
"""

import re

# 会话状态键：active_skills 兼容旧数据；skills_disabled 记「用户已经明确清除过」。
ACTIVE_KEY = "active_skills"
DISABLED_KEY = "skills_disabled"

CLEAR_NOTICE = "已清除技能，后续按普通对话处理。"
RESUME_NOTICE = "已恢复技能自动加载，之后按正常规则匹配技能。"

# ---------- 清除：可组合正则，替代长长的固定说法表 ----------
# 结构：「停用动词 + 可选副词 + 用/加载… +（限定词）+ 技能」，或「技能 + … + 停用」。
# 这样「别再自动加载技能」「别加载任何技能」「把技能关掉」都能覆盖，不必逐条枚举。
_SKILL_WORD = r"(?:技能|skills?)"
_SKILL_MOD = r"(?:的|这个|那个|这些|那些|任何|所有|别的|其它|其他)?"
_ADVERB = r"(?:再|自动|继续|一直|总是|老是|随便|乱)*"
_USE_WORD = r"(?:使用|加载|添加|套用|启用|启动|套|加|用|开)"
_POST_STOP = (
    r"(?:禁用|停用|关闭|关掉|关了|关一下|清除|清掉|取消|去掉|撤掉"
    r"|停止|别用|不要用|不用|别使?用)"
)

_CLEAR_RE = re.compile(
    # 「禁用技能 / 停止使用技能 / 关闭自动加载技能」
    r"(?:禁用|停用|关闭|关掉|清除|清掉|取消|去掉|撤掉|停止|禁止)"
    + _ADVERB
    + r"(?:使用|加载|添加|套用|启用|启动)?"
    + _SKILL_MOD
    + _SKILL_WORD
    # 「别用技能 / 别再自动加载技能 / 别加载任何技能」
    + r"|(?:别|不要|不想|甭)"
    + _ADVERB
    + _USE_WORD
    + _SKILL_MOD
    + _SKILL_WORD
    # 「不用技能 / 不再使用技能 / 不需要技能」
    + r"|(?:不用|不再需要|不再|不需要)"
    + _ADVERB
    + r"(?:" + _USE_WORD + r")?"
    + _SKILL_MOD
    + _SKILL_WORD
    # 「把技能关掉 / 技能先禁用 / 所有技能都清掉」
    + r"|"
    + _SKILL_WORD
    + r"(?:也|都|就|全|全部|通通|先)?"
    + _POST_STOP
)

# 「别 / 不要 + 关闭 / 禁用」否定的是停用动作本身，不是清除请求。
_KEEP_RE = re.compile(r"(?:别|不要|不用|不需要|不想|甭)(?:再|把|去|给我)?$")

# ---------- 恢复：明确要求把技能自动加载重新打开 ----------
_RESUME_RE = re.compile(
    r"(?:恢复|重新启用|重新开启|重新打开|重新起用|启用)"
    r"(?:一下|使用|用|自动|加载|回来)?"
    + _SKILL_WORD
    + r"|"
    + _SKILL_WORD
    + r"(?:也|都|就|全|全部|通通)?"
    r"(?:恢复|重新启用|重新开启|重新打开|重新起用|启用)"
)

# ---------- 句子层面的排除：疑问 / 引述 / 商量语气 ----------
# 带这些词的句子是在问，不是在要求；「因为什么」里的「为什么」不算（前面是「因」）。
_QUESTION_RE = re.compile(
    r"(?<!因)为什么|为何|怎么|怎样|如何|是否|能否|能不能|可不可以"
    r"|要不要|该不该|有没有|吗|呢|是什么意思|什么意思|啥意思|是什么"
)
# 转述 / 引用的动词：出现在匹配位置前面时，说明用户只是在提这句话。
_MENTION_RE = re.compile(r"(?:说|问|写|搜|查|输入|提到|引用|翻译|解释|举例|测试|意思是)")
# 句末商量式语气词不算疑问：「别用技能了，好吗」仍是明确要求。
_SOFT_TAG_RE = re.compile(r"(?:好吗|行吗|可以吗|好么|行么|成吗|可以么|行不行|好不好|成不成)")
_QUOTE_RE = re.compile(r"\"[^\"]*\"|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|'[^']*'")
# 分句：逗号也断句——逗号后面的疑问词（「别用技能，怎么做这道题？」）不能
# 掩盖前面已经说出口的明确要求。
_CLAUSE_SPLIT_RE = re.compile(r"[。！？!?；;，,\n]+")

# ---------- 续问：短句看标记，长句只认清晰指代 ----------
# 指向上一轮 / 重做动作的通用标记，不按技能名硬编码。
_CONTINUATION_RE = re.compile(
    r"(?:第\s*[0-9一二三四五六七八九十]+\s*(?:个)?(?:小?问|题)"
    r"|再(?:写|画|做|生成|算|试|改|修|补|来一次|来一遍)"
    r"|(?:重写|重画|重新|重做|改写|修改|改成|换成|换一个|调整|完善)"
    r"|(?:继续|接着|续写|补充|补上|说完|讲完)"
    r"|(?:上面|上述|刚才|先前|前面|之前|上一|这题|这个图|这张图|这段|这份)"
    r")"
)
_CONTINUATION_MAX_LEN = 60

# 长句（超过上面这个长度）只有明确指向上一轮，才算续问；否则按新话题处理。
_REFERENCE_RE = re.compile(
    r"(?:上面|上述|刚才|先前|前面|之前|上一|前一|这题|本题|该题"
    r"|这个图|这张图|这段|这篇|这份|该文档|继续|接着|续写)"
)


def _strip_noise(text):
    """去掉引号里的转述和句末商量语气词，避免把「他说别用技能」当成要求。"""
    text = _QUOTE_RE.sub("", str(text or ""))
    return _SOFT_TAG_RE.sub("", text)


def _clauses(text):
    return [part for part in _CLAUSE_SPLIT_RE.split(text) if part.strip()]


def _match_clear(clause):
    """这一句里有没有真正的清除请求（排除「不要关闭技能」这类反向要求）。"""
    for match in _CLEAR_RE.finditer(clause):
        head = clause[max(0, match.start() - 8) : match.start()]
        if _KEEP_RE.search(head) or _MENTION_RE.search(head[-12:]):
            continue
        return True
    return False


def is_clear_request(text) -> bool:
    """用户这句话是不是明确要求禁用 / 清除技能（疑问、引述不算）。"""
    for clause in _clauses(_strip_noise(text)):
        if _QUESTION_RE.search(clause):
            continue
        if _match_clear(clause):
            return True
    return False


def is_resume_request(text) -> bool:
    """用户这句话是不是明确要求恢复技能自动加载（疑问、引述、否定恢复都不算）。"""
    for clause in _clauses(_strip_noise(text)):
        if _QUESTION_RE.search(clause):
            continue
        for match in _RESUME_RE.finditer(clause):
            head = clause[max(0, match.start() - 8) : match.start()]
            # 「不要恢复技能」「先别重新启用技能」是在拒绝恢复，不是要求恢复。
            if _KEEP_RE.search(head) or _MENTION_RE.search(head[-12:]):
                continue
            return True
    return False


def is_continuation(text) -> bool:
    """短句里出现「接着上一轮」的标记就认为在续问；长句必须带清晰指代。"""
    cleaned = "".join(str(text or "").split())
    if not cleaned:
        return False
    if len(cleaned) <= _CONTINUATION_MAX_LEN:
        return bool(_CONTINUATION_RE.search(cleaned))
    return bool(_REFERENCE_RE.search(cleaned))


def _call(fn, arg, default=None):
    """调外部注入的 route / load，异常一律当「没有」，别让技能拖垮整轮。"""
    if fn is None:
        return default
    try:
        return fn(arg)
    except Exception:  # noqa: BLE001
        return default


def _loaded(load, name, source):
    """按名字加载技能正文，拼成 core 认识的 skill dict；失败返回 None。"""
    if not name or load is None:
        return None
    loaded = _call(load, name)
    if not loaded:
        return None
    if isinstance(loaded, dict):
        skill = dict(loaded)
    else:
        try:
            skill = {"name": loaded[0], "text": loaded[1], "path": loaded[2]}
        except (TypeError, IndexError):
            return None
    skill.setdefault("name", name)
    skill.setdefault("text", "")
    skill.setdefault("hits", [source])
    skill.setdefault("clipped", False)
    return skill


def _blank(user_input, sticky, disabled):
    return {
        "skill": None,
        "name": "",
        "source": "none",
        "notice": "",
        "defer_notice": False,
        "sticky": list(sticky or []),
        "disabled": bool(disabled),
        "cleared": False,
        "allow_image_route": False,
    }


def start_turn(
    user_input,
    *,
    sticky=None,
    disabled=False,
    has_image=False,
    history_text="",
    route=None,
    load=None,
):
    """一次用户请求开始时的技能决策。

    参数：
      user_input   用户这轮原话
      sticky       会话里记住的技能名（active_skills）
      disabled     会话是否被用户明确清除过技能（skills_disabled）
      has_image    本轮是否带图
      history_text 最近几轮的旧消息文本，只用于没有 sticky 的旧会话回填
      route        路由函数：text -> skill dict / None
      load         按名字加载技能的函数：name -> skill dict / None

    判定顺序：明确清除 → 本轮文字命中路由 → 明确恢复 → 曾被清除 → sticky →
    旧历史回填。返回 dict：skill / name / source / notice / defer_notice / sticky /
    disabled / cleared / allow_image_route。source 取值 route / resume / sticky /
    history / image / clear / drop / release / none。
    """
    text = str(user_input or "")
    sticky_names = [str(name) for name in (sticky or []) if name]
    decision = _blank(text, sticky_names, disabled)

    # 1) 明确清除 / 禁用：最高优先级，这一轮不看文字路由、不看粘滞、不扫旧历史。
    if is_clear_request(text):
        decision.update(
            skill=None,
            name="",
            source="clear",
            notice=CLEAR_NOTICE,
            sticky=[],
            disabled=True,
            cleared=True,
            defer_notice=False,
            allow_image_route=False,
        )
        return decision

    # 2) 本轮文字明确命中技能：就是用户新提出的任务，重新启用（清除过也认）。
    routed = _call(route, text)
    if routed and str((routed or {}).get("name") or ""):
        name = str(routed["name"])
        decision.update(
            skill=routed,
            name=name,
            source="route",
            sticky=[name],
            disabled=False,
            notice=f"已自动加载技能：{name}，本轮按它来做。",
            # 带图轮的通知要等图片摘要，避免先发一条再改口。
            defer_notice=bool(has_image),
            allow_image_route=bool(has_image),
        )
        return decision

    # 3) 明确恢复：解除禁用，但这一轮不主动装技能；图片摘要也不再补路由。
    if is_resume_request(text):
        decision.update(
            skill=None,
            name="",
            source="resume",
            notice=RESUME_NOTICE,
            sticky=[],
            disabled=False,
            cleared=False,
            defer_notice=False,
            allow_image_route=False,
        )
        return decision

    # 4) 用户之前明确清除过：不粘滞、不扫旧历史；图片摘要也不能让它重启
    #    （带图轮禁止二次路由，只有本轮文字新任务能重新启用，见第 2 步）。
    if decision["disabled"]:
        decision["allow_image_route"] = False
        return decision

    # 5) 会话里记住过技能：只服务真正的续问，普通新话题不盲目注入。
    if sticky_names:
        if is_continuation(text):
            skill = _loaded(load, sticky_names[0], "sticky")
            if skill is not None:
                name = str(skill.get("name") or sticky_names[0])
                decision.update(
                    skill=skill,
                    name=name,
                    source="sticky",
                    sticky=[name],
                    notice=f"本会话继续使用技能：{name}。",
                    defer_notice=bool(has_image),
                    allow_image_route=bool(has_image),
                )
                return decision
            # 技能已经被卸载 / 删了：把残留的粘滞状态丢掉。
            decision.update(source="drop", sticky=[])
            return decision
        # 普通新话题：不注入，同时释放 sticky，避免之后一句「继续」把旧技能复活。
        decision.update(source="release", sticky=[], allow_image_route=bool(has_image))
        return decision

    # 6) 老会话没有 sticky：只有明显续问、且紧邻的这一轮还是技能任务时才按历史回填。
    #    被明确清除过的在第 4 步已经返回，不会走到这里。
    if history_text and not has_image and is_continuation(text):
        hit = _call(route, str(history_text))
        if hit and str((hit or {}).get("name") or ""):
            name = str(hit["name"])
            skill = hit if hit.get("text") else _loaded(load, name, "history")
            if skill:
                decision.update(
                    skill=skill,
                    name=name,
                    source="history",
                    sticky=[name],
                    disabled=False,
                    notice=f"已根据本会话内容启用技能：{name}。",
                )
                return decision

    decision["allow_image_route"] = bool(has_image)
    return decision


def apply_image_route(decision, image_skill):
    """图片摘要出来后的二次决策。

    返回这一轮**唯一**要发给用户的通知（可能为空）：
    - 本轮已被明确清除 / 会话处于禁用态：图片也不能让技能重启，返回空；
    - 摘要命中同一技能：把之前压着没发的通知补上，不重复；
    - 摘要命中别的技能：以摘要为准（更具体），只发一条新通知。
    """
    if not decision:
        return ""
    if decision.get("cleared") or decision.get("disabled"):
        return ""
    deferred = decision.get("notice") if decision.get("defer_notice") else ""
    if not decision.get("allow_image_route") or not image_skill:
        decision["defer_notice"] = False
        return deferred or ""

    image_name = str((image_skill or {}).get("name") or "")
    current_name = str((decision.get("skill") or {}).get("name") or "")
    if not image_name or image_name == current_name:
        decision["defer_notice"] = False
        return deferred or ""

    notice = f"已自动加载技能：{image_name}，本轮按它来做。"
    decision.update(
        skill=image_skill,
        name=image_name,
        source="image",
        sticky=[image_name],
        disabled=False,
        notice=notice,
        defer_notice=False,
        allow_image_route=False,
    )
    return notice


def allow_read_reroute(decision) -> bool:
    """工具读到内容后能不能补路由：明确清除 / 禁用时不重启，已有技能不再补。"""
    if not decision:
        return True
    if decision.get("cleared") or decision.get("disabled"):
        return False
    return not decision.get("skill")


def apply_read_reroute(decision, found):
    """工具结果里的内容命中技能时补加载，返回要发的通知；不允许时返回空。"""
    if not allow_read_reroute(decision) or not found:
        return ""
    name = str((found or {}).get("name") or "")
    if not name:
        return ""
    notice = f"已自动加载技能：{name}，本轮按它来做。"
    decision.update(
        skill=found,
        name=name,
        source="route",
        sticky=[name],
        disabled=False,
        notice=notice,
    )
    return notice
