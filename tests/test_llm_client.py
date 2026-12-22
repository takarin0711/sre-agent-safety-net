"""エージェントが第1層の外側で再試行を重ねていないことの検査（Phase 1 追補 V1）。"""

import pytest

from agents import main as agent_main


def test_openai_client_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK の既定（2 回）に戻ると、全滅時の通知が cooldown_time のぶん遅れる。"""
    captured: dict[str, object] = {}

    def fake_openai(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:1/v1")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "dummy")
    monkeypatch.setattr(agent_main, "load_dotenv", lambda: None)
    monkeypatch.setattr(agent_main, "OpenAI", fake_openai)
    monkeypatch.setattr(agent_main, "call_once", lambda *args: agent_main.EXIT_OK)
    monkeypatch.setattr("sys.argv", ["agents.main", "--prompt", "hello"])

    assert agent_main.main() == agent_main.EXIT_OK
    assert captured["max_retries"] == 0
