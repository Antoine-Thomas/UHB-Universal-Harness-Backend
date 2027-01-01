"""Release guard: the distributed package version, CHANGELOG and the published contract agree.

A wheel's version alone never told which approval policy it embeds (0.4.0 on PyPI
published policy 1 while main carried policy 2). These tests lock the pair:

* the running package version has a dated section in CHANGELOG.md;
* ``GET /status`` (its payload builder) publishes the wire contract AND the policy
  the gate actually enforces (``APPROVAL_POLICY``), and that policy is 2.
"""

from __future__ import annotations

from pathlib import Path

import uhb
from uhb.core.contract import APPROVAL_POLICY, WIRE
from uhb.entrypoints.panel import status_payload

ROOT = Path(__file__).resolve().parents[2]


def test_the_package_version_has_its_changelog_section() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    heading = f"## [{uhb.__version__}] —"
    assert heading in changelog, (
        f"CHANGELOG.md must document {uhb.__version__} ({heading})"
    )


def test_the_changelog_section_is_dated() -> None:
    for line in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"## [{uhb.__version__}]"):
            assert "20" in line and "à publier" not in line, line
            return
    raise AssertionError("version section missing")


def test_status_payload_publishes_contract_and_policy() -> None:
    payload = status_payload(
        version=uhb.__version__,
        mode="dev",
        harness="test",
        providers=[],
        modes=["dev"],
        execute={},
        approval_policy=APPROVAL_POLICY,
    )
    assert payload["version"] == uhb.__version__
    assert payload["contract"] == WIRE
    assert payload["contract"]["name"] == "uh-uhb"
    assert payload["approval_policy"] == APPROVAL_POLICY


def test_the_published_approval_policy_is_two() -> None:
    # 0.4.0 on PyPI shipped 1; main (>= 0.4.1) ships 2. Locked so a release
    # cannot silently go back to a weaker policy than main's gate expects.
    assert APPROVAL_POLICY == 2
    assert WIRE == {"name": "uh-uhb", "version": 1, "minor": 0}
