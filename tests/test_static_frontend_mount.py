import tempfile, pathlib, importlib
from fastapi.testclient import TestClient

def test_frontend_served_from_env_path(monkeypatch):
    tmp = tempfile.mkdtemp()
    pathlib.Path(tmp, "index.html").write_text("<h1>forven static</h1>")
    monkeypatch.setenv("FORVEN_FRONTEND_DIR", tmp)
    import forven.api as api
    importlib.reload(api)
    client = TestClient(api.app)
    r = client.get("/")
    assert r.status_code == 200
    assert "forven static" in r.text

def test_no_mount_when_env_unset(monkeypatch):
    monkeypatch.delenv("FORVEN_FRONTEND_DIR", raising=False)
    import forven.api as api
    importlib.reload(api)
    client = TestClient(api.app)
    r = client.get("/")
    assert "forven static" not in r.text


def test_packaged_frontend_clean_urls_and_dynamic_pages(tmp_path, monkeypatch) -> None:
    import forven.api as api

    (tmp_path / "index.html").write_text("app shell")
    (tmp_path / "settings").mkdir()
    (tmp_path / "bot-factory").mkdir()
    (tmp_path / "bot-factory" / "editor.html").write_text("editor")
    (tmp_path / "settings.html").write_text("settings")
    (tmp_path / "settings" / "profile.html").write_text("nested profile")
    (tmp_path / "live-trades.html").write_text("desk")
    (tmp_path / "favicon.png").write_bytes(b"icon")
    with monkeypatch.context() as env:
        env.setenv("FORVEN_FRONTEND_DIR", str(tmp_path))
        importlib.reload(api)
        client = TestClient(api.app)
        try:
            for path, content in [
                ("/bot-factory/editor", "editor"), ("/settings", "settings"), ("/settings/profile", "nested profile"),
                ("/live-trades?select=S00001", "desk"), ("/tasks/001", "app shell"),
                ("/data/series/BTC-USDT/1h", "app shell"), ("/bot-factory/bot-1", "app shell"),
                ("/integrations/mcp/test", "app shell"), ("/lab/strategy/S00001", "app shell"),
                ("/brain/decisions/125", "app shell"), ("/brain/tasks/8", "app shell"),
                ("/brain/tasks/9007199254740991", "app shell"),
            ]:
                response = client.get(path)
                assert response.status_code == 200, path
                assert response.text == content
                assert response.headers["content-type"].startswith("text/html")
            redirected = client.get("/settings/profile/?tab=x")
            assert redirected.text == "nested profile"
            assert redirected.url.path == "/settings/profile"
            assert redirected.url.params["tab"] == "x"
            # The decoded ASGI path can contain literal percent escapes in a
            # server name. Following the redirect must select the same server.
            for method in (client.get, client.head):
                for path in ("/brain/tasks/8", "/lab/strategy/S00001", "/integrations/mcp/local%2520research"):
                    direct = method(path + "/?tab=tools&name=x%2By")
                    assert direct.status_code == 200
                    assert len(direct.history) == 1
                    assert direct.url.raw_path == (path + "?tab=tools&name=x%2By").encode()
                assert method("/brain/tasks/0/").status_code == 404
                assert method("/api/missing/").status_code == 404
            assert client.get("/favicon.png").content == b"icon"
            assert client.head("/live-trades").status_code == 200
            assert client.head("/lab/strategy/S00001").content == b""
            for path in ("/api/missing", "/_app/missing.js", "/missing", "/lab/strategy/S1/extra"):
                assert client.get(path, headers={"Accept": "text/html"}).status_code == 404
            for path in ("/brain/decisions/9007199254740992", "/brain/other/1", "/brain/tasks/0", "/brain/tasks/-3", "/brain/decisions/1/extra",
                         "/brain/tasks/test.js", "/brain/tasks/123%2F456", "/brain/decisions/123456789123456789"):
                assert client.get(path, headers={"Accept": "text/html"}).status_code == 404
            assert client.post("/brain/tasks/8").status_code == 405
            assert client.post("/lab/strategy/S00001").status_code == 405
        finally:
            client.close()
            env.undo()
            importlib.reload(api)
