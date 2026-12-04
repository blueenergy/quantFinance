"""Unit tests for services.ops_notify (no network)."""

from unittest.mock import patch

from services import ops_notify


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._body.encode("utf-8")


def _call(monkeypatch, status, body):
    monkeypatch.setenv(
        "OPS_DINGTALK_WEBHOOK_URL",
        "https://example.invalid/robot/send?access_token=x",
    )
    monkeypatch.delenv("OPS_DINGTALK_WEBHOOK_SECRET", raising=False)
    with patch(
        "services.ops_notify.urllib.request.urlopen",
        return_value=FakeResponse(status, body),
    ):
        return ops_notify.send_ops_alert("t", ["x"])


def test_ok_when_errcode_is_zero(monkeypatch):
    assert _call(monkeypatch, 200, '{"errcode":0,"errmsg":"ok"}') is True


def test_rejected_when_dingtalk_errcode_is_nonzero(monkeypatch):
    # DingTalk returns HTTP 200 even when it rejects the message.
    assert _call(monkeypatch, 200, '{"errcode":310000,"errmsg":"sign not match"}') is False


def test_rejected_when_body_is_not_json(monkeypatch):
    assert _call(monkeypatch, 200, "<html>proxy</html>") is False


def test_rejected_when_http_status_is_not_200(monkeypatch):
    assert _call(monkeypatch, 500, '{"errcode":0}') is False


def test_missing_webhook_is_a_noop(monkeypatch):
    monkeypatch.delenv("OPS_DINGTALK_WEBHOOK_URL", raising=False)
    assert ops_notify.send_ops_alert("t", ["x"]) is False
