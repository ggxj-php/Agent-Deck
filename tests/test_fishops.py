import json
import time
from types import SimpleNamespace

import pytest

from deck import auth, db, tools


def test_ops_web_binding_uses_only_same_origin_live_admin(monkeypatch):
    from deck.web import app as web

    captured = []

    def start(req, user, interactive):
        captured.append(user)
        return SimpleNamespace(id="test")

    monkeypatch.setattr(web.chat_queue, "start", start)
    monkeypatch.setattr(web, "_approval_origin", lambda r: "https://own.example")
    monkeypatch.setattr(web, "stream_turn", lambda *a: iter(()))
    req = web.ChatRequest(session_id="s", message="hello", _ops_hash="injected")
    request = SimpleNamespace(
        headers={"content-type": "application/json"},
        cookies={auth.COOKIE_NAME: "token"},
        state=SimpleNamespace(user={"id": 1, "is_admin": 1}),
    )
    web.chat(req, request)
    assert captured[-1]["_ops_hash"] == auth._token_hash("token")
    request.headers["origin"] = "https://not-ours.example"
    web.chat(req, request)
    assert "_ops_hash" not in captured[-1]
    request.state.user["is_admin"] = 0
    request.headers["origin"] = "https://own.example"
    web.chat(req, request)
    assert "_ops_hash" not in captured[-1]


def test_web_confirmation_does_not_require_model_to_repeat_action(ops, monkeypatch):
    import test_memory_flow as flow

    from deck import fishops as f

    flow.env.__wrapped__(monkeypatch)
    raw = json.dumps({"action": "user.ban", "params": {"user_id": 2, "minutes": 5}})
    agent, _, rec = flow._agent(
        monkeypatch,
        [{"role": "assistant", "content": "", "tool_calls": [flow._tool("admin", raw)]}],
        session_id="1a",
    )
    agent.fishops = ops
    events = list(agent.ask_stream("封禁用户2五分钟"))
    assert "待审批" in str(events) and not rec.executed and not auth.is_banned(auth.find_by_id(2))
    agent, llm, _ = flow._agent(monkeypatch, [], session_id="1a", memory_source=ops.confirmation)
    agent.fishops = f.Access(1, "1a", ops.token_hash, lambda: False)
    assert "成功" in str(list(agent.ask_stream(ops.confirmation)))
    assert not llm.calls and auth.is_banned(auth.find_by_id(2))


def test_logs_are_allowlisted_data_and_restarts_are_fixed(ops, monkeypatch):
    from deck import ops_actions as a

    calls = []

    def fixed(argv):
        calls.append(argv)
        return json.dumps(
            {
                "MESSAGE": "ERROR 502 password=secret-thing Bearer abcde12345 8.8.8.8 admin@example.org",
                "PRIORITY": "3",
                "__REALTIME_TIMESTAMP": "2000000",
            }
        )

    monkeypatch.setattr(a, "_fixed", fixed)
    text = run(ops, "logs.search", keyword="502")
    assert (
        "502" in text
        and "secret-thing" not in text
        and "8.8.8.8" not in text
        and "abcde12345" not in text
    )
    assert "502" not in str(calls)
    run(ops, "service.restart", service="taffy-agent")
    assert len(calls) == 1
    assert "尚未验证" in ops.respond(ops.confirmation)
    assert calls[-1][-3:] == ["/usr/bin/systemctl", "restart", "taffy-agent.service"]


def test_shell_fails_closed_and_unit_has_no_script_in_argv(monkeypatch):
    from deck import ops_shell

    argv = ops_shell._argv("fishops-unit.service", "/run/fishops-test", 10)
    for prop in [
        "DynamicUser=yes",
        "NoNewPrivileges=yes",
        "PrivateNetwork=yes",
        "CapabilityBoundingSet=",
        "RootDirectory=/run/fishops-test",
        "RuntimeMaxSec=10s",
    ]:
        assert "--property=" + prop in argv
    monkeypatch.setattr(ops_shell.os, "geteuid", lambda: 1001)
    monkeypatch.setattr(
        ops_shell.subprocess, "Popen", lambda *a, **k: pytest.fail("no host fallback")
    )
    with pytest.raises(RuntimeError):
        ops_shell.run("id", 5, lambda: False)


def test_shell_cancellation_and_expiry(ops, monkeypatch):
    from deck import fishops as f

    monkeypatch.setattr(f.ops_shell, "run", lambda *a: pytest.fail("must not run"))
    ops.invoke("admin_bash", '{"command":"id"}')
    assert "取消" in ops.respond(ops.confirmation.replace("确认", "取消"))
    assert "拒绝" in ops.respond(ops.confirmation)
    other = f.Access(1, "1a", ops.token_hash, lambda: False)
    other.invoke("admin_bash", '{"command":"id"}')
    monkeypatch.setattr(
        f, "time", SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + 301)
    )
    assert "拒绝" in other.respond(other.confirmation)


def test_host_process_summary_and_kb_exclude_args_and_errors(ops, monkeypatch):
    from deck import kb, ops_actions

    monkeypatch.setattr(
        ops_actions, "_fixed", lambda argv: " 123 4900 1.5 python3\n 44 1024 0.1 nginx\n"
    )
    assert "python3" in run(ops, "system.processes", limit=1) and "nginx" not in run(
        ops, "system.processes", limit=1
    )
    monkeypatch.setattr(
        kb, "stats", lambda: {"ready": True, "vectors": 207, "error": "hidden-token"}
    )
    status = run(ops, "kb.status")
    assert "207" in status and "hidden-token" not in status


@pytest.fixture
def ops(monkeypatch, tmp_path):
    from deck import fishops as f

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "ops.db"))
    monkeypatch.setattr(db, "_ready", False)
    monkeypatch.setattr(f, "_pending", {})
    with db.cursor() as c:
        for i in (1, 2):
            c.execute(
                "INSERT INTO users(id,name,password_hash,invite_code,created_at,is_admin) VALUES(?,?,?,?,1,?)",
                (i, str(i), "secret-hash", str(i), i == 1),
            )
            for suffix in "ab":
                c.execute(
                    "INSERT INTO sessions(id,user_id,created_at,updated_at) VALUES(?,?,1,1)",
                    (str(i) + suffix, i),
                )
            c.execute(
                "INSERT INTO auth_tokens(token_hash,user_id,created_at,expires_at) VALUES(?,?,1,?)",
                (auth._token_hash(str(i)), i, time.time() + 500),
            )
    return f.Access(1, "1a", auth._token_hash("1"), lambda: False)


def run(ops, action, **params):
    return ops.invoke("admin", json.dumps(dict(action=action, params=params)))


def test_tools_are_not_global_and_manual_is_discoverable(ops):
    from deck import fishops as f

    assert not set(f.NAMES).intersection(tools.TOOL_MAP)
    assert {x["function"]["name"] for x in ops.specs()} == {"admin", "admin_bash"}
    manual = ops.invoke("admin", '{"action":"help","help":"all"}')
    assert len(manual) > 4000 and "admin_bash" in manual and "logs.search" in manual
    assert "minutes" in run(ops, "describe", name="logs.search")
    assert "secret-hash" not in run(ops, "user.list")
    assert "拒绝" in run(ops, "user.list", password="abc")
    assert "拒绝" in run(ops, "logs.search", service="../../etc")
    assert "拒绝" in run(ops, "service.restart", service="sshd")
    assert "拒绝" in run(ops, "user.ban", user_id=1, minutes=10)
    assert "拒绝" in run(ops, "user.ban", user_id=True, minutes=10)
    assert "拒绝" in ops.invoke("admin_bash", '{"command":"id","timeout":999}')


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE users SET is_admin=0 WHERE id=1",
        "UPDATE users SET disabled=1 WHERE id=1",
        "DELETE FROM auth_tokens",
        "UPDATE auth_tokens SET expires_at=1",
        "DELETE FROM sessions",
    ],
)
def test_recheck_even_after_proposal(ops, change):
    from deck import fishops as f

    assert not f.Access(2, "2a", auth._token_hash("2"), lambda: False).specs()
    assert not f.Access(1, "2a", ops.token_hash, lambda: False).specs()
    assert not f.Access(1, "1a", auth._token_hash("2"), lambda: False).specs()
    run(ops, "user.ban", user_id=2, minutes=30)
    assert ops.question
    answer = ops.confirmation
    with db.cursor() as c:
        c.execute(change)
    assert not ops.specs() and "拒绝" in ops.respond(answer)
    assert "拒绝" in run(ops, "stats.overview")
    assert not auth.is_banned(auth.find_by_id(2))


def test_confirmation_bound_to_session_operation_and_one_use(ops):
    from deck import fishops as f

    run(ops, "user.ban", user_id=2, minutes=30)
    assert "user.ban" in ops.question and "30" in ops.question
    answer = ops.confirmation
    assert "拒绝" in f.Access(1, "1b", ops.token_hash, lambda: False).respond(answer)
    assert not auth.is_banned(auth.find_by_id(2))
    assert "成功" in ops.respond(answer)
    assert auth.is_banned(auth.find_by_id(2))
    assert "拒绝" in ops.respond(answer)
    assert "user.ban" in run(ops, "audit.list")
    ops = f.Access(1, "1a", ops.token_hash, lambda: False)
    run(ops, "user.unban", user_id=2)
    assert "成功" in ops.respond(ops.confirmation)
    assert not auth.is_banned(auth.find_by_id(2))


def test_shell_approval_exact_command_and_no_persistent_command(ops, monkeypatch):
    from deck import fishops as f

    calls = []
    monkeypatch.setattr(
        f.ops_shell,
        "run",
        lambda command, timeout, cancelled: (
            calls.append((command, timeout)) or {"stdout": "ok", "exit_code": 0}
        ),
    )
    raw = json.dumps({"command": "printf testing | wc -c", "timeout": 3})
    ops.invoke("admin_bash", raw)
    assert "printf testing | wc -c" in ops.question and not calls
    assert "拒绝" in ops.respond(ops.confirmation + "; whoami") and not calls
    answer = ops.confirmation
    assert "ok" in ops.respond(answer) and calls == [("printf testing | wc -c", 3)]
    assert "拒绝" in ops.respond(answer) and len(calls) == 1
    assert "printf testing" not in run(ops, "audit.list")


def test_web_session_tool_flow_and_no_delegation(ops, monkeypatch):
    import test_memory_flow as flow

    from deck import shoal

    flow.env.__wrapped__(monkeypatch)
    replies = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [flow._tool("admin", '{"action":"stats.overview"}')],
        },
        {"role": "assistant", "content": "汇总"},
    ]
    agent, llm, rec = flow._agent(monkeypatch, replies, session_id="1a")
    agent.fishops = ops
    events = list(agent.ask_stream("后台统计"))
    assert {"admin", "admin_bash"} <= set(flow._tool_names(llm)) and not rec.executed
    assert "users" in str(llm.calls[1]["messages"]) and "stats.overview" not in str(events)
    assert "stats.overview" not in str(agent.messages)
    seen = []
    monkeypatch.setattr(
        shoal._Fish, "run", lambda self, specs: seen.extend(specs) or {"state": "done"}
    )
    shoal.School(1, "1a", lambda: False).run(
        json.dumps({"tasks": [{"title": "a", "prompt": "b"}]}), ops.specs()
    )
    assert not seen


def test_forged_calls_never_reach_generic_executor(monkeypatch):
    import test_memory_flow as flow

    flow.env.__wrapped__(monkeypatch)
    agent, llm, rec = flow._agent(
        monkeypatch,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [flow._tool("admin_bash", '{"command":"hidden-raw"}')],
            },
            {"role": "assistant", "content": "结束"},
        ],
    )
    events = list(agent.ask_stream("你好"))
    assert "admin_bash" not in flow._tool_names(llm) and not rec.executed
    assert "hidden-raw" not in str(events) + str(agent.messages)


def test_independent_checks_do_not_trip_redacted_receipt_fuse(ops, monkeypatch):
    import test_memory_flow as flow

    from deck import core

    flow.env.__wrapped__(monkeypatch)
    monkeypatch.setattr(core, "SAME_RESULT_LIMIT", 2)
    replies = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [flow._tool("admin", json.dumps({"action": name}))],
        }
        for name in ["help", "stats.overview", "db.health"]
    ]
    agent, llm, _ = flow._agent(
        monkeypatch, [*replies, {"role": "assistant", "content": "结束"}], session_id="1a"
    )
    agent.fishops = ops
    list(agent.ask_stream("巡检"))
    assert "table_count" in str(llm.calls[-1]["messages"])


def test_proposal_and_shell_receipt_stay_out_of_model_history(ops, monkeypatch):
    import test_memory_flow as flow

    from deck import fishops as f

    flow.env.__wrapped__(monkeypatch)
    raw = json.dumps({"command": "echo private-command"})
    agent, _, _ = flow._agent(
        monkeypatch,
        [{"role": "assistant", "content": "", "tool_calls": [flow._tool("admin_bash", raw)]}],
        session_id="1a",
    )
    agent.fishops = ops
    events = list(agent.ask_stream("运行命令"))
    assert "private-command" in str(events) and "private-command" not in str(agent.messages)
    monkeypatch.setattr(f.ops_shell, "run", lambda *a: {"stdout": "private-output", "exit_code": 0})
    card = next(e for e in events if e["type"] == "await_user")
    assert not card["allow_custom"] and "private-command" in card["question"]
    assert events[-1]["awaiting"]
    answer = "我选择：" + card["options"][0]
    agent, llm, _ = flow._agent(
        monkeypatch,
        [{"role": "assistant", "content": "已分析完成"}],
        session_id="1a",
        memory_source=answer,
    )
    agent.fishops = f.Access(1, "1a", ops.token_hash, lambda: False)
    result = list(agent.ask_stream(answer))
    assert "已分析完成" in str(result) and "private-output" in str(llm.calls[0]["messages"])
    assert not flow._tool_names(llm)
    assert "private-command" in str(llm.calls[0]["messages"])
    assert "private-output" not in str(agent.messages) and "private-command" not in str(
        agent.messages
    )


def test_card_restore_cancel_and_session_binding(ops):
    from deck import fishops as f

    ops.invoke("admin_bash", '{"command":"echo hidden-arg"}')
    marker = ops.marker()
    assert "hidden-arg" not in marker
    assert not f.Access(1, "1b", ops.token_hash, lambda: False).restore(marker)
    card = ops.restore(marker)
    assert "hidden-arg" in card["question"] and len(card["options"]) == 2
    assert "取消" in ops.respond("我选择：" + card["options"][1])
    assert not ops.restore(marker)
    assert "拒绝" in ops.respond("我选择：" + card["options"][0])


def test_reload_history_recovers_only_current_admin_card(ops):
    from deck import store
    from deck.web import app as web

    ops.invoke("admin_bash", '{"command":"echo only-on-card"}')
    store.save_messages(
        "1a",
        [{"role": "user", "content": "看下系统"}, {"role": "assistant", "content": ops.marker()}],
        False,
    )
    request = SimpleNamespace(
        state=SimpleNamespace(user={"id": 1, "is_admin": 1}), cookies={auth.COOKIE_NAME: "1"}
    )
    item = web.session_messages("1a", request, with_context=False)["history"][-1]
    assert "only-on-card" in item["await_user"]["question"]
    assert "only-on-card" not in str(store.load_messages("1a", for_model=True))
    request.cookies[auth.COOKIE_NAME] = "another-login"
    assert (
        "await_user" not in web.session_messages("1a", request, with_context=False)["history"][-1]
    )


def test_snapshot_redacts_raw_logs_and_distinguishes_missing_files(monkeypatch, tmp_path):
    from deck import ops_snapshot as s

    monkeypatch.setattr(s, "NGINX", tmp_path)
    (tmp_path / "access.log").write_text(
        '198.51.100.4 - - [26/Dec/2026:15:30:00 +0800] "GET /.env?key=secret HTTP/1.1" 404 42 "-" "zgrab"\n198.51.100.4 - - [26/Dec/2026:15:30:01 +0800] "GET /private/secret HTTP/1.1" 200 44 "-" "secret"\n'
    )
    monkeypatch.setattr(
        s,
        "_host",
        lambda name: (
            {"matched_sample": [{"events": ["timeout"], "priority": 4, "time": 1}]}
            if name == "logs.search"
            else []
        ),
    )
    dest = tmp_path / "root"
    dest.mkdir()
    s.populate(dest)
    access = (dest / "var/log/nginx/access.log").read_text()
    assert (
        "198.51.100" not in access
        and "secret" not in access
        and ".env" in access
        and "404" in access
    )
    assert "timeout" in (dest / "var/log/taffy-agent.log").read_text()
    assert not (dest / "var/log/nginx/error.log").exists()
    assert "unavailable" in (dest / "ops/status.json").read_text()


def test_describe_examples_are_complete(ops):
    from deck import ops_actions as actions

    for name in [*actions.ACTIONS, "admin_bash"]:
        info = json.loads(run(ops, "describe", name=name))
        example = info["example"]
        params = example if name == "admin_bash" else example["params"]
        assert set(params) == set(info["params"])


def test_confirm_race_has_exactly_one_winner(ops, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from deck import fishops as f

    calls = []
    monkeypatch.setattr(f.ops_shell, "run", lambda *a: calls.append(1) or {"exit_code": 0})
    ops.invoke("admin_bash", '{"command":"id"}')
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(ops.respond, [ops.confirmation] * 4))
    assert len(calls) == 1 and sum("成功" in r for r in replies) == 1


def test_switches_fail_closed_and_cannot_override_approval(ops, monkeypatch):
    assert "拒绝" in run(ops, "user.ban", user_id=2, minutes=10, confirmed=True)
    assert "拒绝" in ops.invoke("admin_bash", '{"command":"id","command":"pwd"}')
    assert "拒绝" in ops.invoke("admin_bash", '{"command":"echo password=secret"}')
    ops.invoke("admin_bash", '{"command":"id"}')
    monkeypatch.setenv("TAFFY_ADMIN_BASH", "0")
    assert [s["function"]["name"] for s in ops.specs()] == ["admin"]
    assert "拒绝" in ops.respond(ops.confirmation)
    monkeypatch.setenv("TAFFY_FISHOPS", "0")
    assert not ops.specs() and "拒绝" in run(ops, "user.list")


def test_changes_and_backups_use_only_test_environment(ops, monkeypatch, tmp_path):
    from deck import db_backup, settings
    from deck import fishops as f

    monkeypatch.setattr(db_backup, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(settings, "model_history", lambda: ["old", "candidate"])
    monkeypatch.setattr(settings, "vision_model", lambda: "image")
    monkeypatch.setattr(settings, "translate_model", lambda: "translate")
    models = ["old"]
    groups = [{"base", "web"}]
    monkeypatch.setattr(settings, "chat_model", lambda: models[-1])
    monkeypatch.setattr(
        settings, "update_models", lambda name, vision, translate: models.append(name)
    )
    monkeypatch.setattr(settings, "tool_groups", lambda: groups[-1])
    monkeypatch.setattr(settings, "set_tool_groups", lambda items: groups.append(set(items)))
    assert "拒绝" in run(ops, "model.switch", model="not-a-candidate")
    for name, params in [
        ("user.update", {"user_id": 2, "note": "人工复核"}),
        ("tool.toggle", {"group": "web", "enabled": False}),
        ("model.switch", {"model": "candidate"}),
        ("db.backup", {}),
    ]:
        current = f.Access(1, "1a", ops.token_hash, lambda: False)
        assert "尚未执行" in run(current, name, **params)
        assert "成功" in current.respond(current.confirmation)
    assert auth.find_by_id(2)["note"] == "人工复核"
    assert groups == [{"base", "web"}, {"base"}] and models == ["old", "candidate"]
    assert len(db_backup.list_backups()) == 1 and "taffy-" in run(ops, "db.list")
