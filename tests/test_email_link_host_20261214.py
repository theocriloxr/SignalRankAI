"""Email links never follow a forged Host header."""
from types import SimpleNamespace

from web import platform_api


def _request(host: str):
    return SimpleNamespace(url=SimpleNamespace(hostname=host), base_url=f"https://{host}/")


def test_forged_host_gets_the_canonical_domain(monkeypatch):
    for name in ("APP_BASE_URL", "RAILWAY_PUBLIC_DOMAIN", "STAGING_APP_BASE_URL", "APP_ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    assert platform_api._app_base_url(_request("evil.example")) == "https://www.signalrank.criloxsolutions.com"
    assert platform_api._app_base_url(_request("signalrank.criloxsolutions.com")) == "https://signalrank.criloxsolutions.com"
    monkeypatch.setenv("APP_ALLOWED_HOSTS", "app.example.org")
    assert platform_api._app_base_url(_request("app.example.org")) == "https://app.example.org"


def test_configured_base_url_wins(monkeypatch):
    monkeypatch.setenv("APP_BASE_URL", "https://configured.example")
    monkeypatch.delenv("STAGING_APP_BASE_URL", raising=False)
    assert platform_api._app_base_url(_request("evil.example")) == "https://configured.example"
