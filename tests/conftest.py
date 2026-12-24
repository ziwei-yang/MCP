"""全部测试共用的隔离：测试进程默认的状态目录指到临时目录，不指到线上的。

hook 会去状态目录的库里找要转告使用者的通知，并把贴出去的标成已转告（计划 4.11）。
不少测试调 hook 时不给状态目录，那样会落到线上的库上。这里把默认状态目录换成每个
测试自己的临时目录；测试自己设了这个环境变量的，照它自己的来。
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_default_state_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir: Path = tmp_path_factory.mktemp("default_state")
    monkeypatch.setenv("AGENT_BROKER_STATE_DIR", str(state_dir))
