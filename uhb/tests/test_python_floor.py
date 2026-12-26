"""The Python floor is declared once and enforced by every installer."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_metadata_and_installers_agree_on_python_310() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.10"' in pyproject

    install_sh = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'PYTHON_MIN="3.10"' in install_sh
    assert "sys.version_info[:2] >= (3, 10)" in install_sh
    assert "3.11" not in install_sh

    services_sh = (ROOT / "install_services.sh").read_text(encoding="utf-8")
    assert "python3.10" in services_sh
    assert "sys.version_info >= (3, 10)" in services_sh
    assert "sys.version_info >= (3, 11)" not in services_sh

    services_ps1 = (ROOT / "install_services.ps1").read_text(encoding="utf-8")
    assert "(3, 10)" in services_ps1
    assert "3.11" not in services_ps1

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Python **3.10+**" in readme
    assert 'PYTHON_MIN="3.11"' not in readme
    manual = (ROOT / "uhb" / "README.md").read_text(encoding="utf-8")
    assert "Requires Python 3.10+" in manual


def test_the_ci_matrix_actually_runs_python_310() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert 'python: ["3.10", "3.11", "3.12", "3.13"]' in workflow
    assert "os: [ubuntu-latest, macos-15-intel, windows-latest]" in workflow
    assert "python -m pytest uhb/tests -q" in workflow


def test_no_python_311_only_api_is_imported_or_used_in_production() -> None:
    """3.11-only APIs would pass a 3.11 dev machine and crash the 3.10 CI shard."""
    forbidden_modules = {"toml" + "lib"}
    forbidden_imports = {
        ("enum", "Str" + "Enum"),
        ("typing", "Self"),
        ("asyncio", "Task" + "Group"),
        ("datetime", "UTC"),
    }
    forbidden_names = {
        "Str" + "Enum",
        "Self",
        "Task" + "Group",
        "Exception" + "Group",
        "BaseException" + "Group",
        "UTC",
    }
    offenders: list[str] = []
    for path in sorted((ROOT / "uhb").rglob("*.py")):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden_modules or alias.name.startswith(
                        tuple(name + "." for name in forbidden_modules)
                    ):
                        offenders.append(
                            f"{path.relative_to(ROOT)}:{node.lineno}: import {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module in forbidden_modules or any(
                    module.startswith(name + ".") for name in forbidden_modules
                ):
                    offenders.append(
                        f"{path.relative_to(ROOT)}:{node.lineno}: from {module}"
                    )
                for alias in node.names:
                    if (module, alias.name) in forbidden_imports:
                        offenders.append(
                            f"{path.relative_to(ROOT)}:{node.lineno}: from {module} import {alias.name}"
                        )
            elif isinstance(node, ast.Name) and node.id in forbidden_names:
                offenders.append(
                    f"{path.relative_to(ROOT)}:{node.lineno}: name {node.id}"
                )
            elif isinstance(node, ast.Attribute) and node.attr in forbidden_names:
                offenders.append(
                    f"{path.relative_to(ROOT)}:{node.lineno}: attribute {node.attr}"
                )
    assert offenders == [], "Python 3.11-only APIs under uhb/: " + "; ".join(offenders)
