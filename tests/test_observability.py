"""observability 开关的回归测试：默认关闭时必须完全透传。"""

import importlib


def test_disabled_is_passthrough(monkeypatch):
    monkeypatch.delenv("MLFLOW_ENABLED", raising=False)
    import ai_smartledger.observability as obs

    importlib.reload(obs)
    assert obs.enabled() is False

    def handler(openid: str, content: str) -> str:
        return "ok"

    wrapped = obs.trace_message(handler)
    assert wrapped("u", "m") == "ok"
    # 关闭时 init() 也不应初始化 MLflow
    obs.init()
    assert obs.enabled() is False


def test_init_failure_degrades_to_disabled(monkeypatch):
    monkeypatch.setenv("MLFLOW_ENABLED", "1")
    import ai_smartledger.observability as obs

    importlib.reload(obs)

    class BrokenMlflow:
        def set_tracking_uri(self, *_args, **_kwargs):
            pass

        def set_experiment(self, **_kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr(obs, "mlflow", BrokenMlflow())
    obs.init()
    assert obs.enabled() is False

    def handler(openid: str, content: str) -> str:
        return "ok"

    assert obs.trace_message(handler)("u", "m") == "ok"
