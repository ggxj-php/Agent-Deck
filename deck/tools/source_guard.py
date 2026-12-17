"""source_clauses 冻结：首次成功编译后只允许追加，禁止删除。

两阶段提交：
  - peek(): 只读校验，不写 state；
  - commit(): 编译通过后才登记，保证失败的一次尝试不会污染清单。
"""

from .. import state_store

_KIND = "source_clauses"


def _norm(items):
    out = []
    seen = set()
    for x in items or []:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _sid(source_id):
    return str(source_id or "default").strip() or "default"


def _same(a, b):
    """包含关系按等价处理：模型把长句改短/加前缀时不报 SRC001。"""
    return a == b or a in b or b in a


def _read_state():
    current = state_store.get(_KIND) or {}
    return current if isinstance(current, dict) else {}


def peek(source_id, clauses):
    """只读校验。返回 (effective_clauses, diagnostics)，不写库。"""
    sid = _sid(source_id)
    submitted = _norm(clauses)
    current = _read_state()
    old = _norm(current.get(sid) or [])
    if not old:
        return submitted, []
    if not submitted:
        # 不传来源时沿用冻结清单
        return old, []
    missing = [x for x in old if not any(_same(x, y) for y in submitted)]
    if missing:
        return old, [
            {
                "code": "SRC001",
                "severity": "error",
                "message": "source_clauses 只允许追加，禁止删除；缺少：" + "；".join(missing[:8]),
            }
        ]
    added = [x for x in submitted if x not in old]
    return old + added, []


def commit(source_id, clauses):
    """编译通过后登记：只追加，重复提交幂等。"""
    sid = _sid(source_id)
    submitted = _norm(clauses)
    current = _read_state()
    old = _norm(current.get(sid) or [])
    effective = old + [x for x in submitted if x not in old]
    if effective != old or sid not in current:
        current[sid] = effective
        state_store.set(_KIND, current)
    return effective


def lock(source_id, clauses):
    """兼容旧接口：校验通过就登记（peek + commit）。"""
    effective, diagnostics = peek(source_id, clauses)
    if not diagnostics:
        commit(source_id, effective)
    return effective, diagnostics
