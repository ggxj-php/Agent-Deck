"""轻量 use case 编译器：spec -> 规范化模型 + 诊断。

不靠视觉判断；用代码检查 actor/usecase/relation 的结构、
来源覆盖和 include/extend 语义。单次工具调用，链路短。
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

from .. import diagram_execution
from . import source_guard


@dataclass
class Diagnostic:
    code: str
    severity: str
    message: str


@dataclass
class UseCaseModel:
    goal: str = ""
    actors: dict[str, dict] = field(default_factory=dict)
    usecases: dict[str, dict] = field(default_factory=dict)
    relations: list[dict] = field(default_factory=list)
    coverage: list[dict] = field(default_factory=list)
    source_clauses: list[str] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)

    def error(self, code, msg):
        self.diagnostics.append(Diagnostic(code, "error", msg))

    def warn(self, code, msg):
        self.diagnostics.append(Diagnostic(code, "warning", msg))


def _label(item, fallback):
    return str(item.get("label") or item.get("name") or item.get("id") or fallback).strip()


def _normalize(spec):
    if not isinstance(spec, dict):
        raise ValueError("spec 必须是对象")
    m = UseCaseModel(goal=str(spec.get("goal") or "").strip())
    raw_actors = spec.get("actors") or []
    raw_cases = spec.get("use_cases") or spec.get("usecases") or []
    raw_rels = spec.get("relations") or []
    raw_cov = spec.get("coverage") or []
    raw_clauses = spec.get("source_clauses") or []

    if not m.goal:
        m.error("UC000", "spec.goal 为空，先用一句话明确建模目标")

    for i, a in enumerate(raw_actors):
        if isinstance(a, str):
            a = {"id": a, "label": a}
        if not isinstance(a, dict):
            m.error("UC001", f"actors[{i}] 不是对象")
            continue
        aid = str(a.get("id") or a.get("label") or "").strip()
        label = _label(a, f"actor{i + 1}")
        if not aid:
            m.error("UC001", f"actors[{i}] 缺少 id")
            continue
        if aid in m.actors:
            m.error("UC002", f"actor id 重复：{aid}")
            continue
        m.actors[aid] = {
            "id": aid,
            "label": label,
            "evidence": [str(x) for x in (a.get("evidence") or []) if str(x).strip()],
        }

    for i, u in enumerate(raw_cases):
        if isinstance(u, str):
            u = {"id": _label({"label": u}, f"uc{i + 1}"), "label": u}
        if not isinstance(u, dict):
            m.error("UC003", f"use_cases[{i}] 不是对象")
            continue
        uid = str(u.get("id") or "").strip()
        label = _label(u, f"uc{i + 1}")
        if not uid:
            # 允许用 label 作 id，但要求唯一
            uid = label
        if uid in m.usecases:
            m.error("UC004", f"usecase id 重复：{uid}")
            continue
        m.usecases[uid] = {
            "id": uid,
            "label": label,
            "evidence": [str(x) for x in (u.get("evidence") or []) if str(x).strip()],
        }

    seen = set()
    for i, r in enumerate(raw_rels):
        if not isinstance(r, dict):
            m.error("UC005", f"relations[{i}] 不是对象")
            continue
        kind = str(r.get("type") or r.get("kind") or "association").strip().lower()
        kind = {
            "association": "association",
            "关联": "association",
            "include": "include",
            "包含": "include",
            "extend": "extend",
            "扩展": "extend",
            "generalization": "generalization",
            "泛化": "generalization",
        }.get(kind, kind)
        if kind not in ("association", "include", "extend", "generalization"):
            m.error("UC006", f"关系类型非法：{kind}")
            continue
        a = str(r.get("from") or r.get("source") or "").strip()
        b = str(r.get("to") or r.get("target") or "").strip()
        key = (kind, a, b)
        if key in seen:
            m.warn("UC007", f"关系重复：{kind} {a} -> {b}")
            continue
        seen.add(key)
        m.relations.append(
            {
                "type": kind,
                "from": a,
                "to": b,
                "evidence": [str(x) for x in (r.get("evidence") or []) if str(x).strip()],
            }
        )

    for i, c in enumerate(raw_cov):
        if isinstance(c, str):
            c = {"source": c, "target": ""}
        if not isinstance(c, dict):
            m.error("UC008", f"coverage[{i}] 不是对象")
            continue
        src = c.get("source")
        if src is None:
            src = c.get("clause")
        if src is None:
            src = c.get("source_clause")
        if src is None:
            src = c.get("text")
        if isinstance(src, int) and 0 <= src < len(m.source_clauses):
            src = m.source_clauses[src]
        targets = c.get("targets") or c.get("nodes") or c.get("covered_by") or c.get("target")
        if isinstance(targets, (str, int)):
            targets = [targets]
        if not isinstance(targets, list):
            targets = []
        if not targets:
            m.coverage.append({"source": str(src or "").strip(), "target": ""})
        else:
            for t in targets:
                m.coverage.append({"source": str(src or "").strip(), "target": str(t).strip()})
    m.source_clauses = [str(x).strip() for x in raw_clauses if str(x).strip()]
    return m


def _norm_uc_label(label):
    return re.sub(r"[\s：:。.;；、,，]+", "", str(label or "")).casefold()


def _check_duplicate_usecases(m):
    """通用重复检查：相同标签报错；高相似标签要求合并或说明区别。

    不内置业务同义词表，也不自动改语义；由模型根据告警处理。
    """
    from difflib import SequenceMatcher

    ids = list(m.usecases)
    for i, a in enumerate(ids):
        for b in ids[i + 1 :]:
            la = m.usecases[a]["label"]
            lb = m.usecases[b]["label"]
            na, nb = _norm_uc_label(la), _norm_uc_label(lb)
            if not na or not nb:
                continue
            if na == nb:
                m.error("UC022", f"重复用例：{la} / {lb}（同标签，合并为一个）")
                continue
            ratio = SequenceMatcher(None, na, nb).ratio()
            if ratio >= 0.78:
                m.warn(
                    "UC023",
                    f"疑似同义/重复用例：{la} / {lb}（相似度 {ratio:.2f}）；"
                    "建议合并成一个，或在标签/证据里说明区别",
                )
    return m


def _validate(m):
    # actor 必须至少有一个 association
    assoc_actors = set()
    for r in m.relations:
        if r["type"] == "association":
            a, b = r["from"], r["to"]
            if a in m.actors and b in m.usecases:
                assoc_actors.add(a)
            elif b in m.actors and a in m.usecases:
                r["from"], r["to"] = b, a
                assoc_actors.add(b)
            else:
                m.error("UC010", f"association 必须有 actor + usecase：{a} -> {b}")
    # 子参与者可以继承父参与者的关联；只要祖先有 association 即可
    parent = {}
    for r in m.relations:
        if r["type"] == "generalization" and r["from"] in m.actors and r["to"] in m.actors:
            parent[r["from"]] = r["to"]

    def has_assoc_inherited(aid, seen=None):
        if aid in assoc_actors:
            return True
        seen = seen or set()
        if aid in seen:
            return False
        seen.add(aid)
        p = parent.get(aid)
        return bool(p and has_assoc_inherited(p, seen))

    for aid in m.actors:
        if not has_assoc_inherited(aid):
            m.error("UC011", f"actor {aid} 没有任何 association（含继承）")

    # 关系端点 / 方向
    for r in m.relations:
        kind, a, b = r["type"], r["from"], r["to"]
        if kind == "association":
            continue
        if kind == "generalization":
            # actor -> actor 或 usecase -> usecase 都合法，但两端类型必须一致
            if (a in m.actors) == (b in m.actors):
                continue
            m.error("UC012", f"泛化两端类型必须一致：{a} -> {b}")
            continue
        if a not in m.usecases or b not in m.usecases:
            m.error("UC012", f"{kind} 端点必须是 usecase：{a} -> {b}")
            continue
        if kind in ("include", "extend"):
            if a == b:
                m.error("UC013", f"{kind} 不能自指：{a}")

    # usecase 要么 actor-facing，要么被 include；不能孤立
    used = set()
    for r in m.relations:
        if r["type"] == "association":
            used.add(r["to"])
        elif r["type"] in ("include", "extend", "generalization"):
            used.add(r["from"])
            used.add(r["to"])
    for uid in m.usecases:
        if uid not in used:
            m.error("UC014", f"usecase {uid} 是孤立节点")

    # include 不能成环
    graph = {uid: [] for uid in m.usecases}
    for r in m.relations:
        if r["type"] == "include" and r["from"] in graph and r["to"] in graph:
            graph[r["from"]].append(r["to"])
    state = {}

    def dfs(u):
        state[u] = 1
        for v in graph.get(u, []):
            if state.get(v) == 1:
                return True
            if state.get(v, 0) == 0 and dfs(v):
                return True
        state[u] = 2
        return False

    for uid in graph:
        if state.get(uid, 0) == 0 and dfs(uid):
            m.error("UC015", "include 关系存在环")
            break

    # extend / generalization 不能成环
    for rel_kind, code in (("extend", "UC024"), ("generalization", "UC025")):
        g = {}
        for r in m.relations:
            if r["type"] == rel_kind:
                g.setdefault(r["from"], []).append(r["to"])
        mark = {}

        def cyc(u):
            mark[u] = 1
            for v in g.get(u, []):
                if mark.get(v) == 1:
                    return True
                if mark.get(v, 0) == 0 and cyc(v):
                    return True
            mark[u] = 2
            return False

        if any(mark.get(u, 0) == 0 and cyc(u) for u in list(g)):
            m.error(code, f"{rel_kind} 关系存在环")

    # 公共用例被滥用检查：登录/权限这类用例同时被多个参与者直连、又被多个用例 include，
    # 画出来一定很乱；轻度（1 个参与者 + 1 个 include）只告警，重度（>=3）直接报错。
    assoc_actor_count = {}
    for r in m.relations:
        if r["type"] == "association" and r["to"] in m.usecases:
            assoc_actor_count[r["to"]] = assoc_actor_count.get(r["to"], 0) + 1
    inc_srcs = {}
    for r in m.relations:
        if r["type"] in ("include", "extend") and r["from"] in m.usecases and r["to"] in m.usecases:
            inc_srcs.setdefault(r["to"], []).append(r["from"])
    for uid in m.usecases:
        label = m.usecases[uid]["label"]
        n_inc = len(inc_srcs.get(uid, []))
        n_actor = assoc_actor_count.get(uid, 0)
        if n_inc and n_actor:
            msg = (
                f"用例「{label}」被 {n_actor} 个参与者直接关联，又被 {n_inc} 个用例 include/扩展："
                "参与者应关联发起用例；公共行为（登录、权限校验等）一般独立成一个用例由参与者直连，"
                "不要大量被其它用例 include。"
            )
            if n_inc >= 3 or n_actor >= 3:
                m.error("UC026", msg)
            else:
                m.warn("UC026", msg)

    # 覆盖表
    target_ids = (
        set(m.actors)
        | set(m.usecases)
        | {f"{r['type']}:{r['from']}->{r['to']}" for r in m.relations}
    )
    covered = set()
    for c in m.coverage:
        src, tgt = c["source"], c["target"]
        if not src:
            m.error("UC016", "coverage.source 为空")
            continue
        if not tgt:
            m.error("UC017", f"原题句子没有映射目标：{src[:40]}")
            continue
        if tgt not in target_ids:
            m.error("UC018", f"coverage 目标不存在：{src[:30]} -> {tgt}")
        covered.add(src)
    # 去重重复原题
    if len(covered) != len([c for c in m.coverage if c["source"]]):
        m.warn("UC019", "coverage 里有重复原题句子")

    # 原题句子必须全部有映射；这是“少一个用例”的主要防线
    for clause in m.source_clauses:
        if not any(
            c["source"] and (c["source"] in clause or clause in c["source"]) for c in m.coverage
        ):
            m.error("UC020", f"原题句子没有被覆盖：{clause[:60]}")

    return m


def _c_str(text):
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _c_check_text(c_check):
    """把 C 结构校验的 stderr 翻译成给模型看的中文说明。"""
    raw = str(c_check.get("error") or c_check.get("stderr") or "").strip()
    cases, actors, others = [], [], []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("CUSE "):
            cases.append(line[len("CUSE ") :].strip())
        elif line.startswith("CACTOR "):
            actors.append(line[len("CACTOR ") :].strip())
        else:
            others.append(line)
    parts = []
    if cases:
        parts.append(
            "用例图里有这些用例没有任何关系（没连参与者，也没有 include/extend/泛化）："
            + "、".join("「%s」" % x for x in cases)
            + "。修法：把它们关联到参与者，或与相关用例建立 include/extend/泛化；确实不需要的用例就删掉。"
        )
    if actors:
        parts.append(
            "这些参与者没有关联任何用例："
            + "、".join("「%s」" % x for x in actors)
            + "。修法：给参与者加 association，或与其它参与者建立泛化。"
        )
    if others:
        text = "；".join(others)[:500]
        parts.append("其它 C 校验信息：%s" % text)
    return "；".join(parts) if parts else raw[:500]


def _c_check(m):
    """把模型生成 C 结构，gcc 编译并运行结构断言。

    部署显式打开隔离后只走 ``deck/diagram_execution.py``（服务端生成的 C 字符串 +
    固定编译选项，受限临时单元里编译执行，不复制用户工作区、无技能挂载、不回写）。
    适配器自己 fail closed，这里**绝不回退宿主 gcc**；关闭开关时保留旧开发行为。
    """
    actors = list(m.actors)
    cases = list(m.usecases)
    ai = {x: i for i, x in enumerate(actors)}
    ui = {x: i for i, x in enumerate(cases)}
    rels = []
    for r in m.relations:
        a = ai.get(r["from"])
        b = ui.get(r["to"])
        if r["type"] == "association" and a is not None and b is not None:
            rels.append((0, a, b))
        elif (
            r["type"] in ("include", "extend", "generalization")
            and r["from"] in ui
            and r["to"] in ui
        ):
            if r["type"] == "include":
                rels.append((1, ui[r["from"]], ui[r["to"]]))
            elif r["type"] == "extend":
                rels.append((2, ui[r["from"]], ui[r["to"]]))
            else:
                # 用例之间的泛化同样是图上的一条有效关系
                rels.append((3, ui[r["from"]], ui[r["to"]]))
    body = []
    body.append("#include <stdio.h>")
    body.append("#include <stddef.h>")
    body.append(f"enum {{ ACTOR_COUNT = {max(1, len(actors))}, UC_COUNT = {max(1, len(cases))} }};")
    actor_lits = ", ".join(_c_str(a) for a in actors) or '""'
    uc_lits = ", ".join(_c_str(u) for u in cases) or '""'
    body.append(f"static const char *ACTORS[] = {{{actor_lits}}};")
    body.append(f"static const char *UCS[] = {{{uc_lits}}};")
    actor_gen = []
    for r in m.relations:
        if r["type"] == "generalization" and r["from"] in ai and r["to"] in ai:
            actor_gen.append((ai[r["from"]], ai[r["to"]]))
    gen_lits = ", ".join("{%d,%d}" % x for x in actor_gen) or "{0,0}"
    body.append("typedef struct { int type; int from; int to; } Rel;")
    body.append(
        f"static const Rel RELS[] = {{{', '.join('{%d,%d,%d}' % x for x in rels) or '{0,0,0}'}}};"
    )
    body.append(f"static const size_t REL_COUNT = {len(rels)};")
    body.append(f"static const int GEN[][2] = {{{gen_lits}}};")
    body.append(f"static const size_t GEN_COUNT = {len(actor_gen)};")
    body.append("int main(void) {")
    body.append(
        "  int actor_edge[ACTOR_COUNT] = {0}, uc_edge[UC_COUNT] = {0}, has_gen[ACTOR_COUNT] = {0};"
    )
    body.append("  for (size_t i = 0; i < GEN_COUNT; i++) has_gen[GEN[i][0]] = 1;")
    body.append("  for (size_t i = 0; i < REL_COUNT; i++) {")
    body.append("    if (RELS[i].type == 0) {")
    body.append(
        "      if (RELS[i].from < 0 || RELS[i].from >= ACTOR_COUNT || RELS[i].to < 0 || RELS[i].to >= UC_COUNT) return 2;"
    )
    body.append("      actor_edge[RELS[i].from] = 1; uc_edge[RELS[i].to] = 1;")
    body.append("    } else {")
    body.append(
        "      if (RELS[i].from < 0 || RELS[i].from >= UC_COUNT || RELS[i].to < 0 || RELS[i].to >= UC_COUNT) return 3;"
    )
    body.append("      uc_edge[RELS[i].from] = 1; uc_edge[RELS[i].to] = 1;")
    body.append("    }")
    body.append("  }")
    body.append("  int failed = 0;")
    body.append(
        '  for (int i = 0; i < ACTOR_COUNT; i++) if (!actor_edge[i] && !has_gen[i]) { fprintf(stderr, "CACTOR %s\\n", ACTORS[i]); failed = 1; }'
    )
    body.append(
        '  for (int i = 0; i < UC_COUNT; i++) if (!uc_edge[i]) { fprintf(stderr, "CUSE %s\\n", UCS[i]); failed = 1; }'
    )
    body.append("  return failed ? 1 : 0;")
    body.append("}")
    code = "\n".join(body) + "\n"
    if diagram_execution.isolation_enabled():
        return diagram_execution.run_c_check(code, mode="usecase")
    gcc = shutil_which("gcc")
    if not gcc:
        return {"ok": True, "skipped": True, "reason": "gcc 不可用"}
    try:
        with tempfile.TemporaryDirectory(prefix="usecase-c-") as tmp:
            src = os.path.join(tmp, "model.c")
            exe = os.path.join(tmp, "model")
            with open(src, "w", encoding="utf-8") as f:
                f.write(code)
            cp = subprocess.run(
                [gcc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O0", src, "-o", exe],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if cp.returncode != 0:
                return {
                    "ok": False,
                    "compiled": False,
                    "error": (cp.stderr or cp.stdout or "gcc compile failed")[-2000:],
                }
            rp = subprocess.run([exe], capture_output=True, text=True, timeout=5)
            return {
                "ok": rp.returncode == 0,
                "compiled": True,
                "run_code": rp.returncode,
                "stdout": (rp.stdout or "")[-1000:],
                "stderr": (rp.stderr or "")[-2000:],
            }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "compiled": False, "error": str(exc)}


def shutil_which(name):
    from shutil import which

    return which(name)


def _auto_source_id(spec):
    basis = str(spec.get("goal") or "").strip()
    if not basis:
        basis = "|".join(str(x).strip() for x in (spec.get("source_clauses") or [])[:3])
    return "auto:" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:12]


def compile_usecase(spec: dict):
    """编译并返回规范化模型、诊断和渲染数据。"""
    if not isinstance(spec, dict):
        return json.dumps({"ok": False, "error": "spec 必须是对象"}, ensure_ascii=False)
    spec = dict(spec)
    parsed_source_id = spec.get("source_id") or _auto_source_id(spec)
    effective, source_diags = source_guard.peek(parsed_source_id, spec.get("source_clauses"))
    if source_diags:
        return json.dumps(
            {"ok": False, "error": source_diags[0]["message"], "diagnostics": source_diags},
            ensure_ascii=False,
        )
    spec["source_clauses"] = effective
    try:
        m = _check_duplicate_usecases(_normalize(spec))
        m = _validate(m)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
    c_check = _c_check(m)
    if not c_check.get("ok", False):
        m.error("C001", "用例图结构校验失败：" + _c_check_text(c_check))
    errors = [{"code": d.code, "severity": d.severity, "message": d.message} for d in m.diagnostics]
    ok = not any(d.severity == "error" for d in m.diagnostics)
    if ok:
        source_guard.commit(parsed_source_id, effective)
    diagram = {
        "actors": [{"id": a["id"], "label": a["label"]} for a in m.actors.values()],
        "usecases": [{"id": u["id"], "label": u["label"]} for u in m.usecases.values()],
        "relations": [{"type": r["type"], "from": r["from"], "to": r["to"]} for r in m.relations],
    }
    return json.dumps(
        {
            "ok": ok,
            "summary": {
                "actors": len(m.actors),
                "usecases": len(m.usecases),
                "relations": len(m.relations),
                "coverage": len(m.coverage),
                "errors": sum(1 for d in m.diagnostics if d.severity == "error"),
                "warnings": sum(1 for d in m.diagnostics if d.severity == "warning"),
            },
            "model": {
                "goal": m.goal,
                "actors": list(m.actors.values()),
                "use_cases": list(m.usecases.values()),
                "relations": m.relations,
                "coverage": m.coverage,
            },
            "diagram": diagram,
            "diagnostics": errors,
            "c_check": c_check,
        },
        ensure_ascii=False,
    )


def usecase_model(spec: dict):
    """工具入口：注册名必须和函数名一致。"""
    return compile_usecase(spec)


SPECS = [
    {
        "type": "function",
        "function": {
            "name": "usecase_model",
            "description": (
                "编译/校验 UML 用例模型。输入 goal、actors、use_cases、relations、coverage，"
                "返回规范化模型、可直接给 draw_diagram 的 diagram 数据、C 结构校验结果和错误码。"
                "关系填 association/include/extend；coverage 把原题句子映射到 actor/usecase/关系。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "spec": {
                        "type": "object",
                        "properties": {
                            "source_id": {
                                "type": "string",
                                "description": "来源集合 id；同一 id 的 source_clauses 只能追加，不能删除",
                            },
                            "goal": {"type": "string"},
                            "actors": {"type": "array", "items": {"type": "object"}},
                            "use_cases": {"type": "array", "items": {"type": "object"}},
                            "relations": {"type": "array", "items": {"type": "object"}},
                            "coverage": {"type": "array", "items": {"type": "object"}},
                            "source_clauses": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["goal", "source_clauses", "actors", "use_cases", "relations"],
                    },
                },
                "required": ["spec"],
            },
        },
    }
]
