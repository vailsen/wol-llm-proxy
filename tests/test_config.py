from pathlib import Path

from wol_llm_proxy import config

EXAMPLE = Path(__file__).parent.parent / "deploy" / "config.example.yaml"


def test_the_example_config_loads():
    cfg = config.load(str(EXAMPLE))
    assert cfg.pinning.mode == "off"
    assert cfg.broadcast() == "192.168.1.255"
    assert cfg.upstreams["qwen3-tts"].enabled is False
    assert cfg.upstreams["speaches"].warm_on_request == ["ollama", "qwen3-tts"]
    assert cfg.upstreams["qwen3-tts"].matches_model("qwen3-tts-1.7b")
    assert cfg.power.idle_shutdown_minutes == 30 and cfg.power.background_idle_minutes == 5
