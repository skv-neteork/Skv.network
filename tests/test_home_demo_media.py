"""Tests for homepage demo video embed and /media/* FileResponse routes."""
import ast
import os
from pathlib import Path
import sys

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, HTMLResponse
from starlette.routing import Route
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
MAIN_PY = ROOT / "src" / "app" / "main.py"


def _build_client() -> TestClient:
    src_dir = str(ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    try:
        from app.main import app as fastapi_app

        return TestClient(fastapi_app)
    except ModuleNotFoundError:
        pass

    # Fallback for host venvs without fastapi (e.g. runtime/mcp_venv):
    # Execute the actual homepage_v8, _media_route, and SecurityHeadersMiddleware
    # definitions extracted directly from src/app/main.py on Starlette.
    source = MAIN_PY.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MAIN_PY))
    ns = {
        "__file__": str(MAIN_PY),
        "os": os,
        "HTMLResponse": HTMLResponse,
        "_IconFile": FileResponse,
        "BaseHTTPMiddleware": BaseHTTPMiddleware,
    }
    wanted = {"homepage_v8", "_media_route", "SecurityHeadersMiddleware"}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in wanted:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, str(MAIN_PY), "exec"), ns)

    assert "homepage_v8" in ns, "homepage_v8 not found in src/app/main.py"
    assert "_media_route" in ns, "_media_route not found in src/app/main.py"
    assert "SecurityHeadersMiddleware" in ns, "SecurityHeadersMiddleware not found in src/app/main.py"
    assert '("skv-demo.mp4", "video/mp4")' in source
    assert '("skv-demo-poster.jpg", "image/jpeg")' in source

    def _wrap(handler):
        async def _endpoint(_request):
            return await handler()
        return _endpoint

    starlette_app = Starlette(
        routes=[
            Route("/", _wrap(ns["homepage_v8"]), methods=["GET"]),
            Route("/media/skv-demo.mp4", _wrap(ns["_media_route"]("skv-demo.mp4", "video/mp4")), methods=["GET", "HEAD"]),
            Route("/media/skv-demo-poster.jpg", _wrap(ns["_media_route"]("skv-demo-poster.jpg", "image/jpeg")), methods=["GET", "HEAD"]),
        ]
    )
    starlette_app.add_middleware(ns["SecurityHeadersMiddleware"])
    return TestClient(starlette_app)


client = _build_client()


def test_demo_video_endpoint():
    resp = client.get("/media/skv-demo.mp4")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("video/mp4")
    assert "public" in resp.headers.get("cache-control", "")
    assert "max-age=86400" in resp.headers.get("cache-control", "")
    assert len(resp.content) > 100_000
    assert b"ftyp" in resp.content[:32]


def test_demo_poster_endpoint():
    resp = client.get("/media/skv-demo-poster.jpg")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/jpeg")
    assert "public" in resp.headers.get("cache-control", "")
    assert "max-age=86400" in resp.headers.get("cache-control", "")
    assert len(resp.content) > 10_000
    assert resp.content.startswith(b"\xff\xd8\xff")


def test_homepage_contains_demo_video():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "/media/skv-demo.mp4" in resp.text
    assert "/media/skv-demo-poster.jpg" in resp.text
    assert "See SKV Network in 45 seconds" in resp.text
    csp = resp.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp
    assert "media-src 'self'" in csp
