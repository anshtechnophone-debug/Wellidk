import pytest

from app.modules.quote_api_client import quote_api_endpoint


def test_quote_api_endpoint_uses_private_local_service_by_default(monkeypatch):
    monkeypatch.delenv("XYRON_QUOTE_API_URL", raising=False)
    assert quote_api_endpoint("quote", "webp") == "http://127.0.0.1:3000/generate.webp"
    assert quote_api_endpoint("quote", "png") == "http://127.0.0.1:3000/generate.png"
    assert quote_api_endpoint("image", "webp") == "http://127.0.0.1:3000/generate.png"


def test_quote_api_endpoint_supports_private_base_override(monkeypatch):
    monkeypatch.setenv("XYRON_QUOTE_API_URL", "http://127.0.0.1:3333/")
    assert quote_api_endpoint("stories", "webp") == "http://127.0.0.1:3333/generate.png"


def test_quote_api_endpoint_rejects_unknown_output_types():
    with pytest.raises(ValueError):
        quote_api_endpoint("remote", "webp")
