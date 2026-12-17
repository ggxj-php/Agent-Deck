from deck.fuse import TurnFuse


def test_repeated_tool_only_blocks_that_tool():
    fuse = TurnFuse(trial_rounds=99, tool_budget=99, same_result_limit=3)
    for _ in range(3):
        fuse.observe_result("list_files", "p-1.png p-2.png")
    assert fuse.active
    assert fuse.is_blocked("list_files")
    assert not fuse.is_blocked("write_file")
    assert not fuse.is_blocked("run_code")
