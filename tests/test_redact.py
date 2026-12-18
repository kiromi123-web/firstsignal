from firstsignal.redact import redact, redact_obj


def test_query_and_header_secrets(monkeypatch):
    monkeypatch.delenv("POLYGON_API_KEY", raising=False)
    s = ("Client error '403' for url 'https://api.polygon.io/v2/aggs/grouped?adjusted=true&apiKey=DXmoKabc123XYZ'"
         " Authorization: Bearer abcdefghijklmnop x-api-key: sk-ant-api03-ABCDEFGHIJKLMNOP")
    out = redact(s)
    assert "DXmoKabc123XYZ" not in out and "apiKey=***" in out
    assert "abcdefghijklmnop" not in out
    assert "ABCDEFGHIJKLMNOP" not in out
    assert "adjusted=true" in out  # harmless params survive


def test_env_values_scrubbed(monkeypatch):
    monkeypatch.setenv("SOME_PROVIDER_TOKEN", "plainvalue-without-shape-42")
    assert "plainvalue-without-shape-42" not in redact("boom: plainvalue-without-shape-42 failed")


def test_redact_obj_nested(monkeypatch):
    o = {"skipped_sources": {"polygon_movers": "HTTP 403 ?apiKey=SECRET123456"}, "n": 3, "l": ["token=zzzzzzzz"]}
    r = redact_obj(o)
    assert "SECRET123456" not in str(r) and "zzzzzzzz" not in str(r) and r["n"] == 3
