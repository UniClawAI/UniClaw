"""周期记忆整理(tools/memory/organize.py)的测试。

覆盖:按项目独立的 5 天计时、到期判断、注入提示的内容、record_organized 写时刻,
以及 memory-organizer 内置子代理定义。
"""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from uniclaw.tools.memory import organize as org


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    """把状态文件重定向到临时目录。"""
    path = tmp_path / "memory" / "organize_state.json"
    monkeypatch.setattr(org, "state_path", lambda: path)
    return path


def _config(
    root_dir=Path("/tmp/proj"),
    session_type="console",
    model_name=("m",),
    interval=7,
):
    config = MagicMock()
    config.root_dir = root_dir
    config.current_agent.session.session_type = session_type
    config.model_name = list(model_name)
    config.mini_model_name = []
    config.memory_organize_interval_days = interval
    config.is_sub = False
    return config


# ── 状态文件 ─────────────────────────────────────────────


def test_state_missing_returns_empty(state_dir):
    assert org.load_state() == {}


def test_state_corrupt_returns_empty(state_dir):
    state_dir.parent.mkdir(parents=True, exist_ok=True)
    state_dir.write_text("{not json", encoding="utf-8")
    assert org.load_state() == {}


def test_save_and_load_roundtrip(state_dir):
    org.save_state({"k": "2026-01-01T00:00:00"})
    assert org.load_state() == {"k": "2026-01-01T00:00:00"}
    # 原子写不应留下临时文件
    assert not state_dir.with_suffix(".json.tmp").exists()


def test_project_key_normalizes_windows_path():
    a = org.project_key(Path("D:/Code/Proj"))
    assert a == org.project_key(Path("D:/Code/Proj"))
    assert a.startswith("d:/code/proj")
    assert org.project_key(None) == org.GLOBAL_KEY


# ── 到期判断 ─────────────────────────────────────────────


def test_is_due_no_record():
    """从未记录过的项目(如新建文件夹)不算到期 —— 首次只写计时起点。"""
    assert org.is_due({}, "k", 7) is False


def test_is_due_within_interval():
    now = datetime(2026, 12, 8, 12, 0, 0)
    state = {"k": (now - timedelta(days=6)).isoformat()}
    assert org.is_due(state, "k", 7, now=now) is False


def test_is_due_after_interval():
    now = datetime(2026, 12, 8, 12, 0, 0)
    state = {"k": (now - timedelta(days=7)).isoformat()}
    assert org.is_due(state, "k", 7, now=now) is True


def test_is_due_disabled_by_non_positive_interval():
    assert org.is_due({}, "k", 0) is False
    assert org.is_due({}, "k", -1) is False


def test_is_due_isolated_per_project():
    """一个项目整理过,不能影响另一个项目的计时。"""
    now = datetime(2026, 12, 8, 12, 0, 0)
    state = {
        "a": (now - timedelta(days=1)).isoformat(),
        "b": (now - timedelta(days=8)).isoformat(),
    }
    assert org.is_due(state, "b", 7, now=now) is True
    assert org.is_due(state, "a", 7, now=now) is False


# ── 记录时间 ─────────────────────────────────────────────


def test_record_organized_writes_completion_time(state_dir):
    config = _config()
    done = datetime(2026, 12, 8, 12, 0, 0)
    org.record_organized(config, now=done)
    assert org.load_state()[org.project_key(config.root_dir)] == done.isoformat(
        timespec="seconds"
    )
    # 记录后立刻再判到期应为 False(以同一时刻为 now)
    assert (
        org.is_due(
            org.load_state(), org.project_key(config.root_dir), 7, now=done
        )
        is False
    )


# ── 触发条件 ─────────────────────────────────────────────


def test_should_organize_false_for_brand_new_project(state_dir):
    """新项目(无状态记录)不提示整理,第一次见到只记录计时起点。"""
    assert org.should_organize(_config()) is False


def test_should_organize_true_after_interval_since_baseline(state_dir):
    """记录过计时起点且满间隔后,到期提示整理。"""
    key = org.project_key(Path("/tmp/proj"))
    org.save_state({key: (datetime.now() - timedelta(days=8)).isoformat()})
    assert org.should_organize(_config()) is True


def test_should_organize_false_within_interval(state_dir):
    key = org.project_key(Path("/tmp/proj"))
    org.save_state({key: datetime.now().isoformat(timespec="seconds")})
    assert org.should_organize(_config()) is False


def test_should_organize_false_for_free_chat(state_dir):
    assert org.should_organize(_config(session_type="free_chat")) is False


def test_should_organize_false_for_a2a(state_dir):
    assert org.should_organize(_config(session_type="a2a")) is False


def test_should_organize_false_when_disabled(state_dir):
    assert org.should_organize(_config(interval=0)) is False


def test_should_organize_false_without_model(state_dir):
    assert org.should_organize(_config(model_name=())) is False


# ── 注入提示 ─────────────────────────────────────────────


def test_organize_prompt_none_when_not_due(state_dir):
    key = org.project_key(Path("/tmp/proj"))
    org.save_state({key: datetime.now().isoformat(timespec="seconds")})
    assert org.organize_prompt(_config()) is None


def test_organize_prompt_mentions_async_subagent(state_dir):
    key = org.project_key(Path("/tmp/proj"))
    org.save_state({key: (datetime.now() - timedelta(days=8)).isoformat()})
    prompt = org.organize_prompt(_config())
    assert prompt is not None
    assert "[system]" in prompt
    assert "subagent_create" in prompt
    assert "memory-organizer" in prompt
    assert "wait=False" in prompt
    # 提示里要说明完成后汇报结果
    assert "child_agent" in prompt and "subagent_close" in prompt


def test_claim_organize_prompt_records_baseline_for_new_project(state_dir):
    """新项目第一次 claim 只写计时起点,不弹提示;之后再判也不立即到期。"""
    config = _config()
    assert org.claim_organize_prompt(config) is None
    assert org.project_key(config.root_dir) in org.load_state()
    assert org.claim_organize_prompt(config) is None


def test_claim_organize_prompt_records_and_stops_repeats(state_dir):
    """到期 claim 返回提示并刷新触发时刻,同一周期内再调用返回 None。"""
    key = org.project_key(Path("/tmp/proj"))
    org.save_state({key: (datetime.now() - timedelta(days=8)).isoformat()})
    config = _config()
    assert org.claim_organize_prompt(config) is not None
    # 已记录,立刻再判不再到期
    assert org.claim_organize_prompt(config) is None


# ── 内置子代理定义 ───────────────────────────────────────


def test_memory_organizer_builtin_definition_whitelist():
    """内置 memory-organizer 子代理只声明只读 + 记忆读写 + 会话查询工具。"""
    from uniclaw.tools.multi_agent.sub_agent import get_builtin_agent_definitions

    agent_def = get_builtin_agent_definitions()[org.ORGANIZE_AGENT_TYPE]

    assert agent_def.name == "memory-organizer"
    for forbidden in ("Bash", "Write", "Edit", "apply_patch"):
        assert forbidden not in agent_def.tools, f"后台整理不该能用 {forbidden}"
    for required in (
        "memory_save",
        "memory_delete",
        "memory_list",
        "memory_search",
        "session_list",
        "session_detail",
    ):
        assert required in agent_def.tools
