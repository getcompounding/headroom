"""The real static page and PWA files (design §6), served by the web service."""

from __future__ import annotations

import json
import re
import struct
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from headroom import web

STATIC = Path(web.__file__).parent / "static"


@pytest.fixture
def client(tmp_path):
    return TestClient(web.create_app(web.Settings(), tmp_path), base_url="http://127.0.0.1:8787")


class _Collect(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[dict[str, str | None]] = []
        self.scripts: list[dict[str, str | None]] = []
        self.urls: list[str] = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "link":
            self.links.append(data)
        if tag == "script":
            self.scripts.append(data)
        for name in ("href", "src"):
            if data.get(name):
                self.urls.append(data[name])


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_index_links_manifest_icons_and_assets(client):
    response = client.get("/")
    assert response.status_code == 200
    parsed = _Collect()
    parsed.feed(response.text)
    rels = {link["rel"]: link["href"] for link in parsed.links}
    assert rels["manifest"] == "/manifest.webmanifest"
    assert rels["apple-touch-icon"] == "/apple-touch-icon.png"
    assert rels["stylesheet"] == "/styles.css"
    assert [s.get("src") for s in parsed.scripts] == ["/app.js"]
    # Every referenced URL is same-origin and served.
    for url in parsed.urls:
        assert url.startswith("/"), url
        assert client.get(url).status_code == 200, url


@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("/manifest.webmanifest", "application/manifest+json"),
        ("/icon.svg", "image/svg+xml"),
        ("/icons/claude.svg", "image/svg+xml"),
        ("/icons/openai.svg", "image/svg+xml"),
        ("/icons/antigravity.svg", "image/svg+xml"),
        ("/icon-192.png", "image/png"),
        ("/icon-512.png", "image/png"),
        ("/icon-maskable-512.png", "image/png"),
        ("/apple-touch-icon.png", "image/png"),
        ("/fonts/Inter-latin.woff2", "font/woff2"),
        ("/fonts/SpaceGrotesk-latin.woff2", "font/woff2"),
        ("/styles.css", "text/css"),
        ("/app.js", "text/javascript"),
    ],
)
def test_static_content_types(client, path, content_type):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == content_type
    assert response.headers["cache-control"] == "max-age=3600"


def test_every_static_file_is_served_with_a_pinned_type(client):
    # STATIC_MEDIA_TYPES pins every type the page ships, so none depends on the host's MIME
    # database; .webmanifest has its own fixed type.
    files = [p for p in STATIC.rglob("*") if p.is_file()]
    assert files
    for path in files:
        if path.suffix == ".webmanifest":
            expected = web.MANIFEST_MEDIA_TYPE
        else:
            assert path.suffix in web.STATIC_MEDIA_TYPES, f"no pinned type for {path.name}"
            expected = web.STATIC_MEDIA_TYPES[path.suffix]
        url = "/" + path.relative_to(STATIC).as_posix()
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.headers["content-type"].split(";")[0] == expected, url


def test_manifest_fields_and_icons(client):
    manifest = client.get("/manifest.webmanifest").json()
    assert manifest["name"] == "Headroom"
    assert manifest["short_name"] == "Headroom"
    assert manifest["start_url"] == "/"
    assert manifest["display"] == "standalone"
    assert manifest["theme_color"] == "#0D0E10"
    assert manifest["background_color"] == "#0D0E10"
    png = {
        (icon["sizes"], icon["purpose"]): icon["src"]
        for icon in manifest["icons"]
        if icon["type"] == "image/png"
    }
    assert set(png) == {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")}
    for (sizes, _), src in png.items():
        response = client.get(src)
        assert response.status_code == 200
        width, height = _png_size(response.content)
        assert f"{width}x{height}" == sizes
    assert _png_size(client.get("/apple-touch-icon.png").content) == (180, 180)


def test_no_service_worker_and_no_third_party_urls():
    for name in ("index.html", "app.js", "styles.css", "manifest.webmanifest"):
        text = (STATIC / name).read_text(encoding="utf-8")
        assert "serviceWorker" not in text, name
        assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", text), name
    assert not list(STATIC.glob("*sw*.js"))


def test_fonts_ship_with_their_licence():
    fonts = STATIC / "fonts"
    assert (fonts / "OFL.txt").is_file()
    assert (fonts / "Inter-latin.woff2").read_bytes()[:4] == b"wOF2"
    assert (fonts / "SpaceGrotesk-latin.woff2").read_bytes()[:4] == b"wOF2"


def test_manifest_is_valid_json_on_disk():
    json.loads((STATIC / "manifest.webmanifest").read_text(encoding="utf-8"))


PROVIDER_ICONS = ("claude.svg", "openai.svg", "antigravity.svg")


def test_cards_use_the_provider_icons(client):
    """Each card's icon (design §1, §6) is a served same-origin SVG, decorative only."""
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    icons = re.findall(r'icon: "([^"]+)"', app_js)
    assert icons == [
        "/icons/claude.svg",
        "/icons/openai.svg",
        "/icons/antigravity.svg",
        "/icons/antigravity.svg",
    ]
    for url in icons:
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.headers["content-type"].split(";")[0] == "image/svg+xml"
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<div class="tile" aria-hidden="true"><img alt=""' in index


@pytest.mark.parametrize("name", PROVIDER_ICONS)
def test_provider_icons_are_shapes_only(name):
    text = (STATIC / "icons" / name).read_text(encoding="utf-8")
    assert text.startswith("<svg ")
    for banned in ("<script", "<style", "<image", "<foreignObject", "href", "<metadata"):
        assert banned not in text, (name, banned)
    assert not re.search(r"\son\w+=", text), name
    assert not re.search(r"https?://(?!www\.w3\.org/2000/svg)", text), name


def test_provider_icon_sources_are_recorded():
    sources = (STATIC / "icons" / "SOURCES.md").read_text(encoding="utf-8")
    assert "trademark" in sources
    assert "2026-12-04" in sources
    for name in PROVIDER_ICONS:
        assert f"`{name}`" in sources, name
