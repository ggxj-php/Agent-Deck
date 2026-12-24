"""图片卸载双预算与 _trim_history 的压力/回归测试。

全部在内存里构造消息，不联网、不调用真实模型。

当前预算口径（见 deck/config.py）：
  数量上限 600 张、数量量子 20；
  字节上限 128MiB、字节量子 1。
字节量子取 1（与 DSH pi-ai 默认一致）而不是 DSH Files 档的 64MiB：本产品每次
请求都从完整历史重新算投影、不持久化“已卸载”事件；量子取 1 才能只删够超出量，
避免跨请求多卸。

覆盖点：
1. 默认配置断言；52 张约 70KB 小图（真实 52 页任务规模）不卸载。
2. 数量量子：极小载荷下 601/620/621 张的卸载量与剩余量，且不意外触发字节预算。
3. 字节边界：byteQuantum=1 时只逐张删够超出量，剩余 ≤ 128MiB，原始 messages 不变。
4. 跨请求回归：卸载不持久化、旧图仍在历史里时，追加新图后的累计卸载量与一次性
   计算一致，不能因为旧图仍在历史里而多卸。
5. _trim_history：当前轮追加 internal 图片不裁当前轮工具结果；跨真实用户轮次仍裁旧轮。
6. 请求投影可重复（确定性），且追加新图时已卸载前缀保持稳定。
"""
import copy

from deck import config, context
from deck.core import TRIM_KEEP_TOOL, _trim_history

PREFIX = "pages/img"

# 当前默认预算（与 deck/config.py 的默认值一致）。
MAX_IMAGES = 600
MAX_BYTES = 128 * 1024 * 1024  # 134,217,728
COUNT_QUANTUM = 20
BYTE_QUANTUM = 1

# 真实 52 页任务规模：每张约 70KB 小图。
SMALL_PAYLOAD = 70_000

# 数量/量子用例必须用极小载荷，避免字节预算先触发。
TINY_PAYLOAD = 1_000

MIB = 1024 * 1024
# 字节用例：每张约 1MiB。
MI_PAYLOAD = MIB
# 每张 1MiB + 4KiB：刚好超预算、只需卸 1 张的边界。
NEAR_MIB_PAYLOAD = MIB + 4 * 1024


def _image_messages(count, chars=SMALL_PAYLOAD, path_prefix=PREFIX, start_index=0):
    """构造 count 条 internal 图片消息（模拟工具读图后自动附加的资料图）。

    所有消息复用同一个 URL 字符串以节省内存；每张图的原图路径写在正文里，
    卸载后的占位文本应保留这个路径。start_index 用于在追加新图时保持路径序号连续。
    """
    url = "data:image/jpeg;base64," + "A" * chars
    messages = []
    for index in range(start_index, start_index + count):
        path = f"{path_prefix}{index}.jpg"
        messages.append(
            {
                "role": "user",
                "internal": True,
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"[系统自动附加图片] {path}。"
                            "这是工具读取的资料图片，不是用户新发的消息；"
                            "请直接结合图片回答。"
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            }
        )
    return messages


def _image_parts(message):
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        part
        for part in content
        if isinstance(part, dict) and part.get("type") == "image_url"
    ]


def _omitted_texts(message):
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        str(part.get("text") or "")
        for part in content
        if isinstance(part, dict)
        and part.get("type") == "text"
        and "image omitted" in str(part.get("text") or "")
    ]


def _assert_offloaded_prefix(projected, removed, path_prefix=PREFIX):
    """最老 removed 张变成带原图路径的文本占位，其余图片仍保持 image_url。"""
    for index in range(removed):
        omitted = _omitted_texts(projected[index])
        assert len(omitted) == 1, f"第 {index} 条消息应恰好有一个图片占位文本"
        text = omitted[0]
        path = f"{path_prefix}{index}.jpg"
        assert "image omitted to fit request image limits" in text
        assert path in text, f"占位文本必须保留原图路径 {path}"
        assert not _image_parts(projected[index]), f"第 {index} 张图应已卸载"
    for index in range(removed, len(projected)):
        assert len(_image_parts(projected[index])) == 1, f"第 {index} 张图不应被卸载"


def _assert_within_budget(messages):
    assert context.count_images(messages) <= MAX_IMAGES
    assert sum(context._image_request_lengths(messages)) <= MAX_BYTES


def _tool_round(round_id):
    """一轮工具调用：1 条 assistant(tool_calls) + 2 条对应 tool 结果。"""
    call_ids = [f"c{round_id}-a", f"c{round_id}-b"]
    assistant = {
        "role": "assistant",
        "content": f"第{round_id}轮",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": "read_img", "arguments": '{"path":"pages/img.jpg"}'},
            }
            for call_id in call_ids
        ],
    }
    tools = [
        {"role": "tool", "tool_call_id": call_id, "content": f"工具结果 {call_id}"}
        for call_id in call_ids
    ]
    return [assistant, *tools]


def _internal_image_message(tag):
    path = f"{PREFIX}{tag}.jpg"
    return {
        "role": "user",
        "internal": True,
        "content": [
            {
                "type": "text",
                "text": (
                    f"[系统自动附加图片] {path}。"
                    "这是工具读取的资料图片，不是用户新发的消息；"
                    "请直接结合图片回答。"
                ),
            },
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,AA{tag}"},
            },
        ],
    }


def _assert_tool_pairs_intact(messages):
    """assistant.tool_calls 与紧随其后的 tool 结果必须成对，不能有孤儿 tool。"""
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            want = [call.get("id") for call in message["tool_calls"]]
            got = []
            cursor = index + 1
            while cursor < len(messages) and messages[cursor].get("role") == "tool":
                got.append(messages[cursor].get("tool_call_id"))
                cursor += 1
            assert got == want, f"assistant/tool 配对断裂：{want} vs {got}"
            index = cursor
        elif message.get("role") == "tool":
            raise AssertionError(f"出现孤儿 tool 消息：{message.get('tool_call_id')}")
        else:
            index += 1


def test_default_budget_matches_deepseek_route_and_keeps_52_small_images():
    """默认 600 张 / 128MiB / 数量量子 20 / 字节量子 1；52 张 70KB 小图不卸载。"""
    assert config.IMAGE_OFFLOAD_MAX == MAX_IMAGES == 600
    assert config.IMAGE_OFFLOAD_MAX_BYTES == MAX_BYTES == 128 * 1024 * 1024
    assert config.IMAGE_OFFLOAD_COUNT_QUANTUM == COUNT_QUANTUM == 20
    assert config.IMAGE_OFFLOAD_BYTE_QUANTUM == BYTE_QUANTUM == 1

    messages = _image_messages(52, chars=SMALL_PAYLOAD)
    assert context.count_images(messages) == 52
    initial_payload = sum(context._image_request_lengths(messages))
    assert initial_payload == 52 * SMALL_PAYLOAD
    assert initial_payload < MAX_BYTES
    before = copy.deepcopy(messages)

    projected, removed = context.apply_image_budget(messages)

    assert removed == 0
    assert projected is messages  # 预算内不复制、不替换
    assert context.count_images(projected) == 52
    _assert_offloaded_prefix(projected, 0)
    _assert_within_budget(projected)
    assert messages == before


def test_realistic_52_page_turn_keeps_images_and_current_turn_tools():
    """真实 52 页任务：一轮 52 次读图 + 工具结果，图片不卸载、当前轮工具不裁。"""
    image_messages = _image_messages(52, chars=SMALL_PAYLOAD)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "把这 52 页都读一遍，最后汇总"},
    ]
    expected_tool_ids = []
    for index, image_message in enumerate(image_messages):
        messages += _tool_round(index)
        expected_tool_ids += [f"c{index}-a", f"c{index}-b"]
        messages.append(image_message)

    trimmed = _trim_history(messages)

    assert [m.get("tool_call_id") for m in trimmed if m.get("role") == "tool"] == expected_tool_ids
    assert len(trimmed) == len(messages), "当前轮内不应裁剪任何消息"
    _assert_tool_pairs_intact(trimmed)

    projected, removed = context.apply_image_budget(trimmed)
    assert removed == 0
    assert projected is trimmed
    assert context.count_images(projected) == 52
    _assert_within_budget(projected)


def test_count_quantum_boundary_600_601_620_621():
    """极小载荷只触发数量预算：卸载量按 20 张量子整批，剩余不超过 600。"""
    cases = {
        600: (0, 600),
        601: (20, 581),
        620: (20, 600),
        621: (40, 581),
        640: (40, 600),
        641: (60, 581),
    }
    for total, (want_removed, want_remaining) in cases.items():
        messages = _image_messages(total, chars=TINY_PAYLOAD)
        initial_payload = sum(context._image_request_lengths(messages))
        assert context.count_images(messages) == total
        assert initial_payload == total * TINY_PAYLOAD
        assert initial_payload < MAX_BYTES, "数量用例不应触发字节预算"
        before = copy.deepcopy(messages)

        projected, removed = context.apply_image_budget(messages)

        assert removed == want_removed, f"{total} 张应卸 {want_removed} 张，实际 {removed}"
        assert removed % COUNT_QUANTUM == 0, "数量超限应按 20 张的量子整批卸载"
        assert context.count_images(projected) == want_remaining
        assert want_remaining <= MAX_IMAGES
        assert len(projected) == total
        _assert_offloaded_prefix(projected, want_removed)
        _assert_within_budget(projected)
        assert messages == before, f"{total} 张场景下原始 messages 被原地改动"


def _check_byte_boundary_case(total_images, chars, expected_removed):
    """byteQuantum=1：总载荷超 128MiB 时逐张删够超出量，不按 20 张整批。"""
    messages = _image_messages(total_images, chars=chars)
    initial_payload = sum(context._image_request_lengths(messages))
    assert initial_payload == total_images * chars
    assert total_images <= MAX_IMAGES, "字节用例不应触发数量预算"
    assert initial_payload > MAX_BYTES, "总载荷必须超过 128MiB"
    assert config.IMAGE_OFFLOAD_BYTE_QUANTUM == BYTE_QUANTUM == 1
    excess = initial_payload - MAX_BYTES
    before = copy.deepcopy(messages)

    projected, removed = context.apply_image_budget(messages)

    assert removed == expected_removed
    assert context.count_images(projected) == total_images - expected_removed
    assert len(projected) == total_images

    remaining_payload = sum(context._image_request_lengths(projected))
    assert remaining_payload <= MAX_BYTES, "卸载后总载荷必须落回 128MiB 预算内"
    removed_payload = initial_payload - remaining_payload
    assert removed_payload >= excess, "至少要卸够超出的字节"
    # 量子为 1：少卸一张就覆盖不了超出量，说明只删够了超出量，没有多卸。
    assert removed_payload - chars < excess

    _assert_offloaded_prefix(projected, expected_removed)
    assert len(_image_parts(projected[-1])) == 1, "最新的图必须保留"
    assert messages == before, "apply_image_budget 不应原地改动原始 messages"


def test_byte_quantum_one_removes_only_enough_to_fit_128mib():
    # 128 张 × (1MiB+4KiB)：只超 0.5MiB，只需卸最老 1 张；
    # 数量没超 600，不能按 countQuantum=20 整批卸 20 张。
    assert 128 * NEAR_MIB_PAYLOAD - MAX_BYTES == 524_288
    _check_byte_boundary_case(128, NEAR_MIB_PAYLOAD, expected_removed=1)

    # 150 张 × 1MiB：超 22MiB，逐张卸 22 张（不是 20 的整数倍），剩余正好 128MiB。
    assert 150 * MI_PAYLOAD - MAX_BYTES == 22 * MI_PAYLOAD
    assert 22 % COUNT_QUANTUM != 0
    _check_byte_boundary_case(150, MI_PAYLOAD, expected_removed=22)


def test_cross_request_projection_does_not_over_offload_when_history_keeps_old_images():
    """审查回归：卸载不持久化、旧图仍在历史里时，跨请求累计卸载量与一次性计算一致。

    真实流程每轮都从完整原始历史重新投影（旧图片仍在历史里、旧占位不落库）。
    第一轮 130 张 × 1MiB 只该卸 2 张；追加 63 张后第二轮最多只该卸 65 张，
    不能把第一轮卸过的 2 张再叠加成 67 张，也不能把 65 张新图全卸掉。
    """
    history = _image_messages(130, chars=MI_PAYLOAD)  # 130MiB
    initial_payload = sum(context._image_request_lengths(history))
    assert initial_payload == 130 * MI_PAYLOAD > MAX_BYTES
    before_first = copy.deepcopy(history)

    # 第一轮投影：128MiB 预算，只卸掉多出的 2MiB → 最老 2 张，保留 128 张 = 128MiB。
    projected1, removed1 = context.apply_image_budget(history)
    assert removed1 == 2
    assert context.count_images(projected1) == 128
    assert sum(context._image_request_lengths(projected1)) == 128 * MI_PAYLOAD == MAX_BYTES
    _assert_offloaded_prefix(projected1, 2)
    # 卸载只作用于请求投影：原始历史仍保留全部 130 张原图。
    assert context.count_images(history) == 130
    assert history == before_first

    # 第二轮：真实流程从完整原始历史重新投影，并已追加 63 张新图（共 193 张 = 193MiB）。
    new_images = _image_messages(63, chars=MI_PAYLOAD, start_index=130)
    history += new_images
    before_second = copy.deepcopy(history)
    assert context.count_images(history) == 193
    assert history == _image_messages(193, chars=MI_PAYLOAD)

    projected2, removed2 = context.apply_image_budget(history)

    # 193 张超 128MiB 共 65MiB：只卸最老 65 张，剩 128 张 = 128MiB。
    # 旧的 2 张已经包含在这 65 张里，累计去重卸载量就是 65，不是 2 + 65 = 67。
    assert removed2 == 65
    assert context.count_images(projected2) == 128
    assert len(projected2) == 193
    payload2 = sum(context._image_request_lengths(projected2))
    assert payload2 == 128 * MI_PAYLOAD == MAX_BYTES
    # 少卸一张（保留 129 张）就会超预算，证明确实没有过度卸载。
    assert payload2 + MI_PAYLOAD > MAX_BYTES
    _assert_offloaded_prefix(projected2, 65)
    assert history == before_second, "第二次投影不能原地改动原始历史"

    # 一次性对 193 张计算，结果必须与跨请求的第二次投影完全一致。
    one_shot, one_shot_removed = context.apply_image_budget(
        _image_messages(193, chars=MI_PAYLOAD)
    )
    assert one_shot_removed == removed2 == 65
    assert one_shot == projected2

    # 对照：若上一轮卸载真的持久化（历史只剩第一次投影的 128 张），再追加 63 张后
    # 共 191 张，第二轮只需再卸 63 张；累计 2 + 63 = 65，与一次性计算一致。
    persisted_history = list(projected1) + new_images
    assert context.count_images(persisted_history) == 191
    persisted, persisted_removed = context.apply_image_budget(persisted_history)
    assert persisted_removed == 63
    assert removed1 + persisted_removed == removed2 == one_shot_removed
    assert persisted == projected2
    assert context.count_images(persisted) == 128


def test_current_turn_tool_results_survive_internal_image_appends():
    """同一轮里不断追加 internal 图片消息：当前轮全部工具结果都必须保留。"""
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "把这几页图都读一遍"},
    ]
    expected_tool_ids = []
    out = messages
    for round_id in range(8):
        messages += _tool_round(round_id)
        expected_tool_ids += [f"c{round_id}-a", f"c{round_id}-b"]
        # 一次工具结果后追加两条内部图片消息，模拟一次 read_img 读多张图
        messages.append(_internal_image_message(f"{round_id}x1"))
        messages.append(_internal_image_message(f"{round_id}x2"))

        out = _trim_history(messages)
        kept = [m.get("tool_call_id") for m in out if m.get("role") == "tool"]
        assert kept == expected_tool_ids, f"第 {round_id} 轮后当前轮工具结果被裁掉"
        assert len(out) == len(messages), "当前轮内不应裁剪任何消息"
        _assert_tool_pairs_intact(out)

    assert sum(1 for m in out if m.get("internal")) == 16
    assert sum(
        1 for m in out if m.get("role") == "user" and not m.get("internal")
    ) == 1


def test_real_user_turn_trims_old_tool_rounds_but_keeps_current_turn():
    """跨真实用户轮次：旧轮工具按 TRIM_KEEP_TOOL 裁剪，当前轮全部保留。"""
    old_rounds = TRIM_KEEP_TOOL + 3
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "旧问题"},
    ]
    old_tool_ids = []
    for round_id in range(old_rounds):
        messages += _tool_round(round_id)
        old_tool_ids += [f"c{round_id}-a", f"c{round_id}-b"]
        messages.append(_internal_image_message(f"old{round_id}"))
    messages.append({"role": "assistant", "content": "旧轮结束"})

    # 真实用户的新一轮（不是 internal 图片消息）
    messages.append({"role": "user", "content": "新问题"})
    current_tool_ids = []
    for round_id in range(100, 103):
        messages += _tool_round(round_id)
        current_tool_ids += [f"c{round_id}-a", f"c{round_id}-b"]
        messages.append(_internal_image_message(f"new{round_id}"))

    out = _trim_history(messages)

    kept_ids = [m.get("tool_call_id") for m in out if m.get("role") == "tool"]
    kept_old_ids = old_tool_ids[2 * (old_rounds - TRIM_KEEP_TOOL):]
    assert kept_ids == kept_old_ids + current_tool_ids
    assert len(kept_old_ids) == 2 * TRIM_KEEP_TOOL

    # 被裁掉的旧轮：assistant(tool_calls) 与其 tool 结果成对消失
    dropped_round_ids = set()
    for round_id in range(old_rounds - TRIM_KEEP_TOOL):
        dropped_round_ids.update({f"c{round_id}-a", f"c{round_id}-b"})
    kept_assistant_ids = {
        call.get("id")
        for message in out
        if message.get("role") == "assistant"
        for call in (message.get("tool_calls") or [])
    }
    assert not (kept_assistant_ids & dropped_round_ids)
    assert not (set(kept_ids) & dropped_round_ids)
    _assert_tool_pairs_intact(out)

    # 当前轮 3 轮工具结果全部保留；当前轮内部图片没有被当成新一轮
    assert [
        m.get("tool_call_id") for m in out if m.get("role") == "tool"
    ][-len(current_tool_ids):] == current_tool_ids


def test_apply_image_budget_projection_is_deterministic():
    """同一输入多次投影结果完全一致，且原 messages 每次都不被改动。"""
    messages = _image_messages(605, chars=TINY_PAYLOAD)  # 605 张：超 5 张，按量子卸 20 张
    before = copy.deepcopy(messages)

    first, first_removed = context.apply_image_budget(messages)
    assert first_removed == 20
    assert context.count_images(first) == 585

    for _ in range(4):
        projected, removed = context.apply_image_budget(messages)
        assert removed == first_removed
        assert projected == first
        assert projected is not messages
        assert messages == before

    # 对已经卸载过的投影再投影是幂等的：仍在预算内，不再改动
    again, again_removed = context.apply_image_budget(first)
    assert again_removed == 0
    assert again is first


def test_projection_prefix_stays_stable_when_new_images_append():
    """尾部追加新图时，已卸载的最老图片占位文本保持稳定（保护前缀缓存）。"""
    base = _image_messages(601, chars=TINY_PAYLOAD)  # 卸 20，剩 581
    grown = _image_messages(602, chars=TINY_PAYLOAD)  # 仍卸 20，剩 582
    projected_base, removed_base = context.apply_image_budget(base)
    projected_grown, removed_grown = context.apply_image_budget(grown)

    assert removed_base == removed_grown == 20
    assert context.count_images(projected_base) == 581
    assert context.count_images(projected_grown) == 582
    assert projected_base[:20] == projected_grown[:20]
    assert projected_base[20:601] == projected_grown[20:601]
    assert len(_image_parts(projected_grown[-1])) == 1
