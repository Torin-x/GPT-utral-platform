"""Health / readiness endpoint tests."""
from __future__ import annotations


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("ok") is True
    assert data["task_runtime"]["dispatcher_alive"] is True
    assert data["database_pool"]["type"]


def test_ready(client):
    resp = client.get("/api/ready")
    assert resp.status_code == 200
    data = resp.json()
    assert data["task_runtime"]["dispatcher_alive"] is True
    assert "checked_out" in data["database_pool"]
