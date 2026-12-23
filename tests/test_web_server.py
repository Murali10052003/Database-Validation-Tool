import uvicorn

from app.web.server import main


def test_web_launcher_reads_host_and_port(monkeypatch):
    calls = []

    def fake_run(app, *, host, port, reload):
        calls.append({"app": app, "host": host, "port": port, "reload": reload})

    monkeypatch.setenv("MV_WEB_HOST", "127.0.0.2")
    monkeypatch.setenv("MV_WEB_PORT", "8123")
    monkeypatch.setattr(uvicorn, "run", fake_run)

    main()

    assert calls == [{
        "app": "app.main:app",
        "host": "127.0.0.2",
        "port": 8123,
        "reload": False,
    }]
