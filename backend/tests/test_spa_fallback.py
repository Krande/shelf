"""Verifies the SPA fallback route registers cleanly and serves index.html.

The other tests run with SHELF_FRONTEND_DIR pointing at a path that
doesn't exist, so the catch-all route is skipped — meaning a route-time
typing/validation bug can land without any test failing locally. This
test exercises the mounted state by spinning up a fresh app with a
temp dir on disk.
"""

import asyncio
import importlib
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

SENTINEL_CONTENT = "outside-frontend-root-sentinel"
SIBLING_SENTINEL_CONTENT = "sibling-prefix-outside-root-sentinel"


@pytest.fixture(scope="module")
def spa_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("spa")
    frontend_dir = root / "frontend"
    frontend_dir.mkdir()
    (frontend_dir / "index.html").write_text("<!doctype html><title>Shelf</title>")
    (frontend_dir / "favicon.svg").write_text("<svg/>")
    sub_dir = frontend_dir / "sub"
    sub_dir.mkdir()
    (sub_dir / "nested.txt").write_text("nested-static-content")
    (frontend_dir / "inside_link.svg").symlink_to(frontend_dir / "favicon.svg")

    # Files outside the frontend root that traversal attempts target.
    sentinel = root / "sentinel.txt"
    sentinel.write_text(SENTINEL_CONTENT)
    sibling_dir = root / "frontend_sibling"
    sibling_dir.mkdir()
    (sibling_dir / "sentinel.txt").write_text(SIBLING_SENTINEL_CONTENT)

    # Symlinks inside the frontend root that point outside it, plus a loop.
    (frontend_dir / "escape_link.txt").symlink_to(sentinel)
    (frontend_dir / "dir_escape_link").symlink_to(root)
    (frontend_dir / "loop_a").symlink_to(frontend_dir / "loop_b")
    (frontend_dir / "loop_b").symlink_to(frontend_dir / "loop_a")
    return root


@pytest.fixture(scope="module")
def app_with_spa(spa_root: Path) -> Iterator[object]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SHELF_FRONTEND_DIR", str(spa_root / "frontend"))
        # Force a fresh import so the mount picks up the new env var (settings
        # caches the value at module-load time).
        for mod in [m for m in list(sys.modules) if m.startswith("shelf")]:
            sys.modules.pop(mod, None)
        main = importlib.import_module("shelf.main")
        yield main.app


async def _raw_asgi_get(
    app: Any, path: str, raw_path: bytes
) -> tuple[int, str]:
    """Invoke the ASGI app directly so no HTTP client normalizes the path."""
    done = asyncio.Event()
    received = False

    async def receive() -> dict[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    status_code = 0
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                done.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": raw_path,
        "query_string": b"",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }
    await app(scope, receive, send)
    return status_code, b"".join(chunks).decode("utf-8", errors="replace")


def test_spa_root_serves_index(app_with_spa: object) -> None:
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    r = client.get("/")
    assert r.status_code == 200
    assert "Shelf" in r.text


def test_spa_passes_through_static_file(app_with_spa: object) -> None:
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    r = client.get("/favicon.svg")
    assert r.status_code == 200
    assert "<svg" in r.text


def test_spa_passes_through_nested_static_file(app_with_spa: object) -> None:
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    r = client.get("/sub/nested.txt")
    assert r.status_code == 200
    assert r.text == "nested-static-content"


def test_spa_passes_through_in_root_symlink(app_with_spa: object) -> None:
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    r = client.get("/inside_link.svg")
    assert r.status_code == 200
    assert "<svg" in r.text


@pytest.mark.parametrize(
    "path",
    [
        "/library",
        # Nested client routes too — the settings tabs are route segments,
        # so a reload on one has to reach index.html rather than 404.
        "/settings/account",
        # An annotation deep link is a reader route with a query string;
        # the fallback must serve it rather than 404 on the whole URL.
        "/reader/00000000-0000-0000-0000-000000000000"
        "?annotation=11111111-1111-1111-1111-111111111111",
        # A document opened by file hash rather than id.
        f"/open?sha256={'ab' * 32}&page=57&find=Table%207-1",
    ],
)
def test_spa_falls_back_to_index_for_client_routes(
    app_with_spa: object, path: str
) -> None:
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    r = client.get(path)
    assert r.status_code == 200
    assert "Shelf" in r.text


def test_spa_404s_for_unknown_api_path(app_with_spa: object) -> None:
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    r = client.get("/api/does-not-exist")
    assert r.status_code == 404


_TRAVERSAL_PATHS = [
    "/%2e%2e/sentinel.txt",
    "/%2e%2e%2fsentinel.txt",
    "/sub/%2e%2e/%2e%2e/sentinel.txt",
    "/sub/..%2f..%2fsentinel.txt",
    "/%2e%2e/frontend_sibling/sentinel.txt",
    "/escape_link.txt",
    "/dir_escape_link/sentinel.txt",
    "/foo%00bar",
    "/loop_a",
]


@pytest.mark.parametrize("path", _TRAVERSAL_PATHS)
def test_spa_rejects_path_traversal_testclient(
    app_with_spa: object, path: str
) -> None:
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    r = client.get(path)
    assert r.status_code == 404
    assert SENTINEL_CONTENT not in r.text
    assert SIBLING_SENTINEL_CONTENT not in r.text


def test_spa_rejects_leading_slash_absolute_path_testclient(
    app_with_spa: object, spa_root: Path
) -> None:
    sentinel_rel = (spa_root / "sentinel.txt").as_posix().lstrip("/")
    client = TestClient(app_with_spa)  # type: ignore[arg-type]
    for url in (
        f"/%2f{sentinel_rel}",
        f"http://testserver//{sentinel_rel}",
    ):
        r = client.get(url)
        assert r.status_code == 404
        assert SENTINEL_CONTENT not in r.text


@pytest.mark.parametrize("path", _TRAVERSAL_PATHS)
async def test_spa_rejects_path_traversal_asgi_transport(
    app_with_spa: object, path: str
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app_with_spa),  # type: ignore[arg-type]
        base_url="http://test",
    ) as client:
        r = await client.get(path)
    assert r.status_code == 404
    assert SENTINEL_CONTENT not in r.text
    assert SIBLING_SENTINEL_CONTENT not in r.text


async def test_spa_rejects_leading_slash_absolute_path_asgi_transport(
    app_with_spa: object, spa_root: Path
) -> None:
    sentinel_rel = (spa_root / "sentinel.txt").as_posix().lstrip("/")
    async with AsyncClient(
        transport=ASGITransport(app=app_with_spa),  # type: ignore[arg-type]
        base_url="http://test",
    ) as client:
        for url in (
            f"/%2f{sentinel_rel}",
            f"http://test//{sentinel_rel}",
        ):
            r = await client.get(url)
            assert r.status_code == 404
            assert SENTINEL_CONTENT not in r.text


@pytest.mark.parametrize(
    ("decoded_path", "raw_path"),
    [
        ("/../sentinel.txt", b"/%2e%2e/sentinel.txt"),
        ("/../sentinel.txt", b"/%2e%2e%2fsentinel.txt"),
        ("/sub/../../sentinel.txt", b"/sub/%2e%2e/%2e%2e/sentinel.txt"),
        ("/sub/../../sentinel.txt", b"/sub/..%2f..%2fsentinel.txt"),
        ("/../frontend_sibling/sentinel.txt", b"/%2e%2e/frontend_sibling/sentinel.txt"),
        ("/escape_link.txt", b"/escape_link.txt"),
        ("/dir_escape_link/sentinel.txt", b"/dir_escape_link/sentinel.txt"),
        ("/foo\x00bar", b"/foo%00bar"),
        ("/loop_a", b"/loop_a"),
    ],
)
async def test_spa_rejects_path_traversal_raw_asgi(
    app_with_spa: object, decoded_path: str, raw_path: bytes
) -> None:
    status_code, body = await _raw_asgi_get(app_with_spa, decoded_path, raw_path)
    assert status_code == 404
    assert SENTINEL_CONTENT not in body
    assert SIBLING_SENTINEL_CONTENT not in body


async def test_spa_rejects_leading_slash_raw_asgi(
    app_with_spa: object, spa_root: Path
) -> None:
    sentinel_abs = (spa_root / "sentinel.txt").as_posix()
    path = f"/{sentinel_abs}"
    status_code, body = await _raw_asgi_get(app_with_spa, path, path.encode("ascii"))
    assert status_code == 404
    assert SENTINEL_CONTENT not in body


def test_spa_resolves_symlinked_frontend_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_frontend = tmp_path / "real_frontend"
    real_frontend.mkdir()
    (real_frontend / "index.html").write_text("<!doctype html><title>Shelf</title>")
    (real_frontend / "favicon.svg").write_text("<svg/>")
    (tmp_path / "sentinel.txt").write_text(SENTINEL_CONTENT)
    symlink_frontend = tmp_path / "current_frontend"
    symlink_frontend.symlink_to(real_frontend)

    monkeypatch.setenv("SHELF_FRONTEND_DIR", str(symlink_frontend))
    for mod in [m for m in list(sys.modules) if m.startswith("shelf")]:
        sys.modules.pop(mod, None)
    main = importlib.import_module("shelf.main")

    client = TestClient(main.app)
    assert client.get("/favicon.svg").status_code == 200
    assert client.get("/library").status_code == 200
    r = client.get("/%2e%2e/sentinel.txt")
    assert r.status_code == 404
    assert SENTINEL_CONTENT not in r.text
