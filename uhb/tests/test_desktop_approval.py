"""Desktop tools are gated by the operator secret and a single-use approval.

The six tools are a closed list in ``server.DESKTOP_TOOLS``. These tests exercise the
HTTP surface, not only ``consume_approval``: a direct caller that skips UH must still be
refused, and a minted nonce must cover exactly one canonical action.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any

import pytest

from uhb.entrypoints import server
from uhb.tests.conftest import _Server
from uhb.tools import desktop

PARAMS: dict[str, dict[str, Any]] = {
    "desktop_windows": {},
    "desktop_snapshot": {},
    "desktop_find": {"text": "ok"},
    "desktop_click": {"ref": "snapshot:0"},
    "desktop_type": {"text": "bonjour"},
    "desktop_open_url": {"url": "https://example.com"},
}


def _mint(http_server: _Server, tool: str, params: dict[str, Any]) -> str:
    return http_server.approval(tool=tool, params=params)


def _fake_tool(calls: list[dict[str, Any]]):
    def fake(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"ok": True, "seen": dict(kwargs)}

    return fake


@pytest.mark.parametrize("tool", sorted(server.DESKTOP_TOOLS))
def test_each_desktop_tool_refuses_a_missing_operator_secret(
    http_server: _Server, tool: str
) -> None:
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        f"/tools/{tool}", PARAMS[tool], token=None
    )

    assert status == 403, data
    assert data["error"]["type"] == "forbidden"
    assert data["error"]["code"] == "operator_token_missing"


@pytest.mark.parametrize("tool", sorted(server.DESKTOP_TOOLS))
def test_each_desktop_tool_refuses_a_missing_nonce(
    http_server: _Server, tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.serve_mode("dev")
    calls: list[dict[str, Any]] = []
    monkeypatch.setitem(server.TOOL_CALLS, tool, _fake_tool(calls))

    status, data = http_server.post_unapproved(f"/tools/{tool}", PARAMS[tool])

    assert status == 403, data
    assert data["error"]["code"] == "approval_required"
    assert data["error"]["tool"] == tool
    assert data["error"]["reason"] == "unknown_nonce"
    assert calls == []


@pytest.mark.parametrize("tool", sorted(server.DESKTOP_TOOLS))
def test_each_desktop_tool_executes_once_with_the_matching_nonce(
    http_server: _Server, tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.serve_mode("dev")
    calls: list[dict[str, Any]] = []
    monkeypatch.setitem(server.TOOL_CALLS, tool, _fake_tool(calls))
    nonce = _mint(http_server, tool, PARAMS[tool])

    status, data = http_server.post_unapproved(
        f"/tools/{tool}", {**PARAMS[tool], "approval_id": nonce}
    )

    assert status == 200, data
    assert data["ok"] is True
    assert len(calls) == 1
    assert calls[0] == server._canonicalize_tool_params(tool, PARAMS[tool])
    assert "approval_id" not in calls[0]
    assert data["seen"] == calls[0]


def test_a_desktop_nonce_is_single_use(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.serve_mode("dev")
    calls: list[dict[str, Any]] = []
    monkeypatch.setitem(server.TOOL_CALLS, "desktop_open_url", _fake_tool(calls))
    nonce = _mint(http_server, "desktop_open_url", PARAMS["desktop_open_url"])

    first_status, first = http_server.post_unapproved(
        "/tools/desktop_open_url",
        {**PARAMS["desktop_open_url"], "approval_id": nonce},
    )
    second_status, second = http_server.post_unapproved(
        "/tools/desktop_open_url",
        {**PARAMS["desktop_open_url"], "approval_id": nonce},
    )

    assert first_status == 200, first
    assert second_status == 403, second
    assert second["error"]["code"] == "approval_required"
    assert second["error"]["reason"] == "unknown_nonce"
    assert len(calls) == 1


def test_an_expired_desktop_nonce_is_refused_but_the_ttl_is_the_same(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.serve_mode("dev")
    calls: list[dict[str, Any]] = []
    monkeypatch.setitem(server.TOOL_CALLS, "desktop_open_url", _fake_tool(calls))
    minted = http_server.approval("desktop_open_url", params=PARAMS["desktop_open_url"])
    entry = server._APPROVALS[minted]
    server._APPROVALS[minted] = replace(entry, expiry=0.0)

    status, data = http_server.post_unapproved(
        "/tools/desktop_open_url",
        {**PARAMS["desktop_open_url"], "approval_id": minted},
    )

    assert status == 403, data
    assert data["error"]["code"] == "approval_required"
    assert data["error"]["reason"] == "expired"
    assert calls == []


def test_a_different_desktop_payload_is_refused_and_burns_the_nonce(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    http_server.serve_mode("dev")
    calls: list[dict[str, Any]] = []
    monkeypatch.setitem(server.TOOL_CALLS, "desktop_open_url", _fake_tool(calls))
    nonce = _mint(http_server, "desktop_open_url", {"url": "https://example.com"})

    status, data = http_server.post_unapproved(
        "/tools/desktop_open_url",
        {"url": "https://example.org", "approval_id": nonce},
    )

    journal = capsys.readouterr().out
    assert status == 409, data
    assert data["error"]["code"] == "canonical_payload_drift"
    assert f"policy={server.POLICY_VERSION}" in journal
    assert calls == []
    after_status, after = http_server.post_unapproved(
        "/tools/desktop_open_url",
        {**PARAMS["desktop_open_url"], "approval_id": nonce},
    )
    assert after_status == 403
    assert after["error"]["code"] == "approval_required"


def test_a_desktop_nonce_for_another_tool_is_refused(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.serve_mode("dev")
    calls: list[dict[str, Any]] = []
    monkeypatch.setitem(server.TOOL_CALLS, "desktop_type", _fake_tool(calls))
    nonce = _mint(http_server, "desktop_click", {"ref": "snapshot:0"})

    status, data = http_server.post_unapproved(
        "/tools/desktop_type", {"text": "bonjour", "approval_id": nonce}
    )

    assert status == 403, data
    assert data["error"]["code"] == "approval_required"
    assert data["error"]["reason"] == "tool_mismatch"
    assert calls == []


def test_target_path_is_refused_at_mint_for_desktop_tools(
    http_server: _Server, tmp_path
) -> None:
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        "/tools/approvals",
        {"tool": "desktop_open_url", "params": PARAMS["desktop_open_url"],
         "target_path": str(tmp_path / "file.txt")},
    )

    assert status == 400, data
    assert "approval_id" not in data
    assert "target_path" in data["error"]["message"]


def test_target_path_is_refused_at_execution_for_desktop_tools(
    http_server: _Server, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.serve_mode("dev")
    calls: list[dict[str, Any]] = []
    monkeypatch.setitem(server.TOOL_CALLS, "desktop_open_url", _fake_tool(calls))
    nonce = _mint(http_server, "desktop_open_url", PARAMS["desktop_open_url"])

    status, data = http_server.post_unapproved(
        "/tools/desktop_open_url",
        {**PARAMS["desktop_open_url"], "approval_id": nonce,
         "target_path": str(tmp_path / "file.txt")},
    )

    assert status == 400, data
    assert data["error"]["code"] == "invalid_request"
    assert calls == []


def test_desktop_approval_validates_required_parameters(http_server: _Server) -> None:
    http_server.serve_mode("dev")

    status, data = http_server.post_unapproved(
        "/tools/approvals", {"tool": "desktop_click", "params": {}}
    )
    assert status == 400, data
    assert "missing required parameter" in data["error"]["message"]

    status, data = http_server.post_unapproved(
        "/tools/approvals", {"tool": "desktop_snapshot", "params": {"max_nodes": "many"}}
    )
    assert status == 400, data
    assert "max_nodes" in data["error"]["message"]


def test_desktop_find_does_not_deadlock_under_the_execution_lock(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """desktop.find calls snapshot internally; the lock belongs around the outer call."""
    http_server.serve_mode("dev")

    def fake_snapshot(app: str = "", max_nodes: int = desktop.MAX_NODES) -> dict[str, Any]:
        return {
            "ok": True,
            "snapshot_id": "abc",
            "app": app,
            "elements": [{"ref": "abc:0", "name": "OK"}],
            "count": 1,
        }

    monkeypatch.setattr(desktop, "snapshot", fake_snapshot)
    nonce = _mint(http_server, "desktop_find", {"text": "ok"})

    status, data = http_server.post_unapproved(
        "/tools/desktop_find", {"text": "ok", "approval_id": nonce}
    )

    assert status == 200, data
    assert data["ok"] is True
    assert data["matches"][0]["name"] == "OK"


def test_concurrent_desktop_calls_are_serialised(
    http_server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_server.serve_mode("dev")
    active = 0
    max_active = 0
    guard = threading.Lock()

    def slow_open_url(url: str, target: str = "browser") -> dict[str, Any]:
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        threading.Event().wait(0.05)
        with guard:
            active -= 1
        return {"ok": True, "url": url, "target": target}

    monkeypatch.setitem(server.TOOL_CALLS, "desktop_open_url", slow_open_url)
    nonce_one = _mint(http_server, "desktop_open_url", {"url": "https://example.com"})
    nonce_two = _mint(http_server, "desktop_open_url", {"url": "https://example.org"})
    results: list[int] = []
    threads = [
        threading.Thread(
            target=lambda body: results.append(
                http_server.post_unapproved("/tools/desktop_open_url", body)[0]
            ),
            args=({"url": "https://example.com", "approval_id": nonce_one},),
        ),
        threading.Thread(
            target=lambda body: results.append(
                http_server.post_unapproved("/tools/desktop_open_url", body)[0]
            ),
            args=({"url": "https://example.org", "approval_id": nonce_two},),
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert results == [200, 200]
    assert max_active == 1
