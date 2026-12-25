"""Artefacts de run servis par UHB : liste complète, échec partiel, route de lecture.

Constat du 24/12 (retour d'usage réel) : un script qui extrait des images puis échoue
n'a rien affiché dans le chat ; au-delà de 1,5 Mo l'image n'est pas inline et rien
ne permet au cockpit de la lire ; au-delà de 8 images les suivantes disparaissaient.
"""

from __future__ import annotations

import base64
import http.client
import threading
from pathlib import Path

import pytest

from uhb.tools import execute as tool
from uhb.tools.execute import execute_code

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
WRITE_PNG = (
    "import base64\n"
    f"open('chart.png', 'wb').write(base64.b64decode({base64.b64encode(PNG_1X1).decode()!r}))\n"
)


@pytest.fixture()
def runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(tool.RUNS_ENV, str(tmp_path / "runs"))
    return tmp_path / "runs"


@pytest.fixture()
def server(runs_dir: Path):
    from uhb.entrypoints import server as server_module

    httpd = server_module.make_server(0, "127.0.0.1")
    threading.Thread(
        target=lambda: httpd.serve_forever(poll_interval=0.01), daemon=True
    ).start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def _get(port: int, path: str):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path)
    response = conn.getresponse()
    body = response.read()
    headers = {key.lower(): value for key, value in response.getheaders()}
    conn.close()
    return response.status, headers, body


def test_a_failing_script_still_reports_the_images_it_wrote(runs_dir: Path) -> None:
    result = execute_code(WRITE_PNG + "raise SystemExit(2)\n", mode="dev")

    assert result.ok is False and result.exit_code == 2
    assert [image.relative for image in result.images] == ["chart.png"]
    assert result.images[0].url == f"/runs/{result.run_id}/artifacts/chart.png", (
        "une image produite avant l'échec doit rester joignable par le cockpit"
    )


def test_images_beyond_the_inline_cap_stay_listed_with_a_url(runs_dir: Path) -> None:
    code = (
        "import base64\n"
        + f"png = base64.b64decode({base64.b64encode(PNG_1X1).decode()!r})\n"
        + "\n".join(
            f"open('frame_{index:02d}.png', 'wb').write(png)" for index in range(10)
        )
    )
    result = execute_code(code, mode="dev", include_base64=True)

    assert len(result.images) == 10, "toutes les images produites sont listées"
    assert all(
        image.url.startswith(f"/runs/{result.run_id}/artifacts/")
        for image in result.images
    )
    inlined = [image for image in result.images if image.data_url]
    assert len(inlined) == tool.MAX_IMAGES, (
        "seules les premières sont inline (borne de charge)"
    )
    assert any("not inlined" in note for note in result.notes)


def test_external_workdir_fallback_notes_do_not_promise_an_artifact_url(
    runs_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool, "MAX_INLINE_BYTES", len(PNG_1X1))
    code = (
        "import base64\n"
        + f"png = base64.b64decode({base64.b64encode(PNG_1X1).decode()!r})\n"
        + "\n".join(
            f"open('frame_{index:02d}.png', 'wb').write("
            + ("png * 2" if index == 9 else "png")
            + ")"
            for index in range(10)
        )
    )

    result = execute_code(
        code,
        mode="dev",
        workdir=tmp_path / "external-workdir",
        include_base64=True,
    )

    assert any("inline limit" in note for note in result.notes)
    assert any("not inlined" in note for note in result.notes)
    assert all("url" not in note.lower() for note in result.notes)


def test_the_artifact_route_serves_the_run_image_and_refuses_escapes(
    runs_dir: Path, server: int
) -> None:
    result = execute_code(WRITE_PNG, mode="dev")
    url = result.images[0].url

    status, headers, body = _get(server, url)

    assert status == 200, body[:200]
    assert headers["content-type"] == "image/png"
    assert body == PNG_1X1
    assert headers.get("cache-control") == "no-store"

    for refused in (
        f"/runs/{result.run_id}/artifacts/code.py",
        f"/runs/{result.run_id}/artifacts/%2e%2e%2fcode.py",
        f"/runs/{result.run_id}/artifacts/missing.png",
        "/runs/run-inconnu/artifacts/chart.png",
    ):
        status, _headers, _body = _get(server, refused)
        assert status == 404, (refused, status)


def test_an_oversized_artifact_is_refused_before_reading_it(
    runs_dir: Path, server: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un fichier au-delà de MAX_IMAGE_BYTES doit être refusé par stat, sans lecture."""
    result = execute_code(WRITE_PNG, mode="dev")
    monkeypatch.setattr(tool, "MAX_IMAGE_BYTES", 10)

    def boom(self: Path) -> bytes:
        raise AssertionError(
            f"read_bytes appelé sur {self} avant le contrôle de taille"
        )

    monkeypatch.setattr(Path, "read_bytes", boom)

    status, _headers, _body = _get(server, result.images[0].url)

    assert status == 404


def test_an_external_workdir_gets_no_artifact_url(
    tmp_path: Path, runs_dir: Path
) -> None:
    """Un workdir hors de runs_root() ne doit pas annoncer une fausse URL /runs/<nom>."""
    external = tmp_path / "external"
    external.mkdir()

    result = execute_code(WRITE_PNG, mode="dev", workdir=external)

    assert [image.relative for image in result.images] == ["chart.png"]
    assert result.images[0].url == ""
    assert any("artifact url not published" in note for note in result.notes)


def test_an_svg_artifact_is_served_as_an_attachment_never_inline(
    runs_dir: Path, server: int
) -> None:
    """Un SVG vectoriel se telecharge (attachment + CSP), un PNG reste servable."""
    svg_code = (
        "open('scene.svg', 'w', encoding='utf-8').write("
        "'<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"10\" height=\"10\">"
        "<path d=\"M0 0 L10 10\"/></svg>')\n"
    )
    result = execute_code(svg_code, mode="dev")

    assert [image.mime for image in result.images] == ["image/svg+xml"]
    status, headers, body = _get(server, result.images[0].url)

    assert status == 200 and b"<svg" in body
    assert headers["content-type"] == "image/svg+xml"
    assert headers["content-disposition"] == 'attachment; filename="scene.svg"'
    assert headers["content-security-policy"].startswith("default-src 'none'")
    assert headers["x-content-type-options"] == "nosniff"
