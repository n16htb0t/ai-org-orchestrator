import json
import threading
import urllib.request

from orchestrator import cli
from orchestrator.dashboard import server

from conftest import done, show, write


def test_dashboard_serves_live_state(org, monkeypatch):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, "project-source/backend/app/a.py"), done())[1])
    o.create_task(title="A", department="backend", milestone="M1", acceptance=["a"])
    o.run()
    from http.server import ThreadingHTTPServer
    captured = {}
    orig = ThreadingHTTPServer.__init__

    def init(self, addr, handler):
        orig(self, ("127.0.0.1", 0), handler)
        captured["port"] = self.server_address[1]
        captured["srv"] = self
    monkeypatch.setattr(ThreadingHTTPServer, "__init__", init)
    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", lambda self: None)
    server.serve(o)
    srv = captured["srv"]
    threading.Thread(target=srv.handle_request, daemon=True).start()
    data = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{captured['port']}/api/summary").read())
    srv.server_close()
    assert data["project"]["progress_pct"] == 100
    assert {d["id"] for d in data["departments"]} >= {"qa", "backend", "reviewer"}
    assert data["qa"]["gate_runs"] == 1 and data["cost"]["calls"] >= 3
    assert data["agents"] and data["integration"]["results"]["merged"] == 1


def test_release_requires_human_and_promotes(org, monkeypatch):
    o, mock = org
    mock.on(lambda c: c.purpose == "work", lambda c: (write(c, "project-source/backend/app/a.py"), done())[1])
    o.create_task(title="A", department="backend", milestone="M1", acceptance=["a"])
    o.run()
    monkeypatch.setattr(cli, "_orch", lambda args: o)
    ns = type("A", (), {"milestone": None, "repo": str(o.repo)})()
    assert cli.cmd_release(ns) == 0
    assert show(o, "main", "project-source/backend/app/a.py") == ""          # not released yet
    aid = o.store.q("SELECT id FROM approvals WHERE kind='release'")[0]["id"]
    cli.cmd_approve(type("A", (), {"id": aid, "reject": False, "note": "", "repo": str(o.repo)})())
    assert show(o, "main", "project-source/backend/app/a.py") == "x = 1"
