"""记忆整合(consolidate)提示词测试。

重复记忆的防线放在生成侧: 提示词注入已有记忆的正文预览,
并要求模型在提取时就逐条自检、不得产出重复记忆。
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from uniclaw.tools.memory import consolidate
from uniclaw.tools.memory.memory import Memory


class _Response:
    def __init__(self, content: str):
        self.content = content


def _config(root_dir: Path) -> SimpleNamespace:
    return SimpleNamespace(
        root_dir=root_dir,
        mini_model_name="test-model",
        model_name="test-model",
        OPENAI_BASE_URL="",
        OPENAI_API_KEY="",
        multimodal_model_name=None,
        proxy_url="",
    )


def _seed_memory(root_dir: Path, name: str, content: str) -> None:
    Memory(
        name=name,
        description="d",
        content=content,
        scope=root_dir,
        type="feedback",
    ).save_memory()


def test_prompt_includes_content_preview(monkeypatch, tmp_path):
    """已有记忆注入提示词时要带正文预览, 否则 LLM 判断不了语义重复。"""
    monkeypatch.setattr(
        "uniclaw.tools.memory.memory.get_app_dir",
        lambda scope: tmp_path / scope,
    )
    _seed_memory(tmp_path, "existing-note", "这是已有记忆的正文内容,应该出现在提示词里")

    prompt = consolidate.get_consolidate_system_prompt(tmp_path)

    assert "existing-note" in prompt
    assert "这是已有记忆的正文内容" in prompt


def test_prompt_forbids_duplicate_memories(monkeypatch, tmp_path):
    """提示词必须明确要求: 生成时逐条自检, 不得产出重复记忆。"""
    prompt = consolidate.get_consolidate_system_prompt(tmp_path)

    assert "不得产出重复记忆" in prompt
    assert "换种措辞也算重复" in prompt


def test_new_content_is_saved(monkeypatch, tmp_path):
    """与已有记忆无关的新内容照常保存。"""
    monkeypatch.setattr(
        "uniclaw.tools.memory.memory.get_app_dir",
        lambda scope: tmp_path / scope,
    )
    _seed_memory(tmp_path, "existing-note", "已有记忆的内容")

    async def fake_achat(*args, **kwargs):
        return _Response(
            '{"memories": [{'
            '"name": "brand-new", '
            '"type": "feedback", '
            '"description": "d", '
            '"content": "全新的、与已有记忆无关的内容", '
            '"confidence": 0.9}]}'
        )

    monkeypatch.setattr("uniclaw.tools.memory.consolidate.achat", fake_achat)
    monkeypatch.setattr(
        Memory, "save_memory", lambda self, force=False: {"status": "created", "message": "ok"}
    )

    session = [SimpleNamespace(to_str=lambda: "user: 新的事实")]
    result = asyncio.run(consolidate.consolidate_session(session, _config(tmp_path)))

    assert [m.name for m in result] == ["brand-new"]
