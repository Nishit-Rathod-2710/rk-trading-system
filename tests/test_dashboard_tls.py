# ruff: noqa: F811  (pytest fixture `env` is imported and then used as an argument)
"""Remote dashboard over HTTPS (4 Dec 2026): TLS settings, the self-signed certificate script, the git-ignored
config/settings.local.yaml merge, and a real HTTPS login against the running dashboard."""

from __future__ import annotations

import asyncio
import importlib.util
import shutil
import socket
import ssl
from pathlib import Path

import httpx
import pytest
from conftest import real_load_settings
from test_dashboard_api import PASSWORD, make_orch
from test_live import env  # noqa: F401  (fixture)

from fxbot.config import CONFIG_DIR, DashboardCfg, LimitViolation
from fxbot.dashboard.server import WebServer

ROOT = Path(__file__).resolve().parent.parent


def _cert_module():
    spec = importlib.util.spec_from_file_location("make_dashboard_cert", ROOT / "scripts" / "make_dashboard_cert.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tls_paths_come_as_a_pair():
    assert not DashboardCfg().tls
    assert DashboardCfg(tls_cert="a.crt", tls_key="a.key").tls
    with pytest.raises(ValueError):
        DashboardCfg(tls_cert="a.crt")
    with pytest.raises(ValueError):
        DashboardCfg(tls_key="a.key")


def test_local_settings_file_is_merged_and_cannot_loosen_hard_limits(tmp_path):
    for name in ("settings.yaml", "hard_limits.yaml"):
        shutil.copy(CONFIG_DIR / name, tmp_path / name)
    base, _ = real_load_settings(tmp_path)
    assert base.dashboard.host == "127.0.0.1" and not base.dashboard.remote
    (tmp_path / "settings.local.yaml").write_text(
        "dashboard:\n  host: 0.0.0.0\n  remote: true\n  tls_cert: data/tls/dashboard.crt\n"
        "  tls_key: data/tls/dashboard.key\n", encoding="utf-8")
    s, _ = real_load_settings(tmp_path)
    d = s.dashboard
    assert (d.host, d.remote, d.tls) == ("0.0.0.0", True, True)
    assert d.port == base.dashboard.port and s.risk.max_trades_per_day == base.risk.max_trades_per_day  # merged
    (tmp_path / "settings.local.yaml").write_text("risk:\n  max_losses_per_week: 50\n", encoding="utf-8")
    with pytest.raises(LimitViolation):
        real_load_settings(tmp_path)


def test_local_settings_file_is_git_ignored_and_an_example_ships():
    assert "config/settings.local.yaml" in (ROOT / ".gitignore").read_text(encoding="utf-8")
    example = (CONFIG_DIR / "settings.local.example.yaml").read_text(encoding="utf-8")
    assert "tls_cert" in example and "remote: true" in example


def test_certificate_script_makes_a_loadable_cert_with_the_ip(tmp_path):
    from cryptography import x509

    crt, key = _cert_module().make_cert(["203.0.113.5"], ["bot.example.com"], tmp_path / "tls")
    ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(crt, key)  # raises if they do not match
    san = x509.load_pem_x509_certificate(crt.read_bytes()).extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value
    ips = {str(i) for i in san.get_values_for_type(x509.IPAddress)}
    assert {"203.0.113.5", "127.0.0.1"} <= ips and "bot.example.com" in san.get_values_for_type(x509.DNSName)


def test_dashboard_url_uses_https_and_a_readable_host(env, tmp_path, monkeypatch):
    o = make_orch(env, tmp_path, monkeypatch, remote=True)
    assert o.dashboard_url == "http://127.0.0.1:8080/"
    o.s.dashboard.host, o.s.dashboard.tls_cert, o.s.dashboard.tls_key = "0.0.0.0", "c.crt", "c.key"
    assert o.dashboard_url == "https://<this-server-ip>:8080/"


async def test_real_https_login_works_and_plain_http_is_refused(env, tmp_path, monkeypatch):
    o = make_orch(env, tmp_path, monkeypatch, remote=True)
    crt, key = _cert_module().make_cert([], [], tmp_path / "tls")
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    d = o.s.dashboard
    d.host, d.port, d.tls_cert, d.tls_key = "127.0.0.1", port, str(crt), str(key)
    web = WebServer(o)
    task = asyncio.create_task(web.serve())
    try:
        for _ in range(100):
            if web.server.started:
                break
            await asyncio.sleep(0.05)
        assert web.server.started
        async with httpx.AsyncClient(verify=False, base_url=f"https://127.0.0.1:{port}") as c:  # self-signed cert
            assert (await c.get("/api/session")).json()["authenticated"] is False
            bad = await c.post("/login", data={"username": "admin", "password": "nope"})
            assert bad.headers["location"] == "/login.html?error=invalid"
            ok = await c.post("/login", data={"username": "admin", "password": PASSWORD})
            assert ok.status_code == 303 and "secure" in ok.headers["set-cookie"].lower()
            sess = (await c.get("/api/session")).json()  # the Secure cookie was kept over HTTPS
            assert sess["authenticated"] and sess["user"] == "admin"
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            with pytest.raises(httpx.HTTPError):
                await c.get("/api/session")  # a TLS port does not speak plain HTTP
    finally:
        web.stop()
        await asyncio.wait_for(task, 10)
