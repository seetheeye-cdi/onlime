from __future__ import annotations

from pathlib import Path

import pytest

from onlime.wiki.registry import KnowledgeRegistry


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    for relative in (
        "0.SYSTEM/LLM-Wiki/.state",
        "1.INPUT/Article",
        "1.INPUT/Meeting",
        "1.INPUT/Recording",
        "2.OUTPUT/Wiki/Concepts",
        "2.OUTPUT/Projects",
    ):
        (root / relative).mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def registry(vault: Path, tmp_path: Path) -> KnowledgeRegistry:
    return KnowledgeRegistry(tmp_path / "onlime.db", vault, max_file_bytes=2_000)
