"""Garmin's retirement against the real registry, with synthetic data only."""
import os
import time

import pytest
from starlette.testclient import TestClient

from missingmcp import app as app_module, store
from missingmcp.adapters import RETIRED_ADAPTERS, build_adapters
from missingmcp.config import load_config
from missingmcp.workers import purge_garmin_token_files

pytestmark = pytest.mark.production_registry
SECRET = "g" * 40
TABLES = ("accounts", "access_tokens", "oauth_clients", "oauth_codes", "tool_usage")
KEEP = ("metis", "metis-chatgpt", "metis-asana", "whoop")


def _config(tmp_path):
    return load_config({
        "GATEWAY_SECRET": SECRET, "DATA_DIR": str(tmp_path),
        "PUBLIC_URL": "https://gw.example.com",
        "METIS_BRIDGE_URL": "https://script.google.com/macros/s/abc/exec",
        "METIS_BRIDGE_SECRET": "b" * 32, "METIS_OPERATOR_KEY": "o" * 32,
        "ASANA_MCP_CLIENT_ID": "asana-fixed-client-0001",
        "ASANA_MCP_CLIENT_SECRET": "c" * 40, "ASANA_MCP_ANDRES_KEY": "a" * 40,
        "METIS_OPENAI_API_KEY": "test-openai-key",
    })


def _seed(cfg):
    conn = store.init_db(cfg.db_path)
    for a in ("garmin", *KEEP):
        store.upsert_account(conn, a, "me@x.cz", f"blob-{a}", SECRET)
        store.create_access_token(conn, store.hash_token(f"tok-{a}"), a, "me@x.cz", f"cl-{a}")
        store.create_client(conn, f"cl-{a}", "h", ["https://c.example/cb"], "c", a)
        store.create_code(conn, f"code-{a}", f"cl-{a}", "https://c.example/cb", "ch", "S256",
                          a, "me@x.cz")
        conn.execute("INSERT INTO tool_usage (adapter, account_key, tool, calls) "
                     "VALUES (?, 'me@x.cz', 't', 1)", (a,))
    conn.commit()
    return conn


def _dump(conn, adapter):
    return {t: sorted(map(repr, (tuple(r) for r in conn.execute(
        f"SELECT * FROM {t} WHERE adapter=?", (adapter,))))) for t in TABLES}


def _token_file(root, account):
    d = root / "users" / account / "tokens"
    d.mkdir(parents=True)
    f = d / "garmin_tokens.json"
    f.write_text("synthetic")
    return f


def test_registry_keeps_metis_and_asana_without_garmin(tmp_path):
    assert set(build_adapters(_config(tmp_path))) == {"metis", "metis-chatgpt", "metis-asana"}
    assert RETIRED_ADAPTERS == {"rohlik", "garmin"}


def test_lifespan_purges_only_garmin(tmp_path, monkeypatch):
    # The real loop runs; the Metis worker is stubbed so nothing leaves the machine.
    async def idle(self, stop):
        await stop.wait()
    monkeypatch.setattr("missingmcp.metis.transport.Worker.run", idle)
    cfg = _config(tmp_path)
    conn = _seed(cfg)
    before = {a: _dump(conn, a) for a in KEEP}
    assert all(_dump(conn, "garmin").values())
    f = _token_file(tmp_path, "me@x.cz")
    with TestClient(app_module.build_app(cfg)) as client:
        for _ in range(100):
            if not f.exists() and not any(_dump(conn, "garmin").values()):
                break
            time.sleep(0.05)
        assert client.get("/healthz").status_code == 200
    assert not any(_dump(conn, "garmin").values())
    assert not (tmp_path / "users" / "me@x.cz").exists()
    after = {a: _dump(conn, a) for a in KEEP}
    # build_app provisions Asana's fixed client by itself; everything seeded must survive.
    for a in KEEP:
        for t in TABLES:
            assert set(before[a][t]) <= set(after[a][t]), (a, t)
    conn.close()


def test_garmin_routes_gone_and_metis_routes_stay(tmp_path):
    cfg = _config(tmp_path)
    _seed(cfg).close()
    c = TestClient(app_module.build_app(cfg), follow_redirects=False)
    auth = {"Authorization": "Bearer tok-garmin"}
    assert c.get("/garmin").status_code == 404
    assert c.get("/garmin/oauth/authorize").status_code == 404
    assert c.get("/.well-known/oauth-protected-resource/garmin/mcp").status_code == 404
    for path in ("/garmin/mcp", "/garmin/oauth/register", "/garmin/oauth/token"):
        assert c.post(path, json={}, headers=auth).status_code in (404, 405), path
    for a in ("metis", "metis-chatgpt", "metis-asana"):
        assert c.get(f"/.well-known/oauth-protected-resource/{a}/mcp").status_code == 200
        assert c.post(f"/{a}/mcp", json={}).status_code == 401
        assert c.post(f"/{a}/mcp", json={}, headers=auth).status_code == 401
    home = c.get("/")
    assert home.status_code == 200 and 'href="/garmin"' not in home.text
    # Private adapters are not promoted to the root discovery card.
    assert c.get("/.well-known/mcp/server-card.json").status_code == 404
    for path in ("/robots.txt", "/sitemap.xml", "/llms.txt"):
        r = c.get(path)
        assert r.status_code == 200 and "garmin" not in r.text.lower(), path


def test_app_builds_with_no_adapters(tmp_path):
    cfg = load_config({"GATEWAY_SECRET": SECRET, "DATA_DIR": str(tmp_path)})
    assert TestClient(app_module.build_app(cfg)).get("/healthz").status_code == 200


def test_file_purge_is_narrow(tmp_path):
    assert purge_garmin_token_files(str(tmp_path)) == 0
    a, b = _token_file(tmp_path, "a"), _token_file(tmp_path, "b")
    other = b.parent / "other.json"
    other.write_text("keep")
    outside = tmp_path / "garmin_tokens.json"
    outside.write_text("keep")
    assert purge_garmin_token_files(str(tmp_path)) == 2
    assert not a.exists() and not b.exists()
    assert other.exists() and outside.exists()
    assert not (tmp_path / "users" / "a").exists()
    assert purge_garmin_token_files(str(tmp_path)) == 0
