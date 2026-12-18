"""Containers run non-root, images are pulled by default and published multi-arch."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_dockerfiles_end_as_non_root_user():
    for name, user in (("bookdoe", "bookdoe"), ("openreads", "openreads")):
        lines = (ROOT / name / "Dockerfile").read_text().splitlines()
        users = [l.split()[1] for l in lines if l.startswith("USER ")]
        assert users and users[-1] == user


def test_android_ci_dockerfile_has_user():
    lines = (ROOT / "android" / "ci" / "Dockerfile").read_text().splitlines()
    users = [l.split()[1] for l in lines if l.startswith("USER ")]
    assert users and users[-1] not in ("root", "0")


def test_compose_pulls_published_images_keeps_build_and_sets_user():
    text = (ROOT / "docker-compose.yml").read_text()
    assert "ghcr.io/<owner>/bookdoe:latest" in text and "ghcr.io/ada/openreads:latest" in text
    assert "build: ./openreads" in text and "context: ./bookdoe" in text
    assert text.count('user: "${PUID:-1000}:${PGID:-1000}"') == 2


def test_release_publishes_both_images_for_amd64_and_arm64():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "linux/amd64,linux/arm64" in text and "setup-qemu-action" in text
    assert "name: openreads" in text and "matrix.name" in text
    assert "type=semver,pattern={{version}}" in text


def test_install_pulls_before_starting():
    text = (ROOT / "install.sh").read_text()
    assert "docker compose pull" in text and "docker compose up -d\n" in text


def _cmd_args():
    import json
    line = next(l for l in (ROOT / "bookdoe" / "Dockerfile").read_text().splitlines() if l.startswith("CMD "))
    return json.loads(line[4:])


def test_dockerfile_cmd_does_not_trust_every_forwarder():
    assert not any(a.startswith("--forwarded-allow-ips") for a in _cmd_args())
    assert "forwarded-allow-ips=*" not in (ROOT / "deploy" / "demo" / "docker-compose.yml").read_text()


def test_entrypoint_derives_forwarded_allow_ips_from_trusted_proxies():
    text = (ROOT / "bookdoe" / "entrypoint.sh").read_text()
    assert "FORWARDED_ALLOW_IPS" in text and "BOOKDOE_TRUSTED_PROXIES" in text


def test_unlisted_peer_cannot_forge_client_ip_through_proxy_headers_middleware():
    import asyncio
    import sys
    sys.path.insert(0, str(ROOT / "bookdoe"))
    from starlette.requests import Request
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    from app import auth

    flag = next((a.split("=", 1)[1] for a in _cmd_args() if a.startswith("--forwarded-allow-ips=")), "127.0.0.1")
    seen = {}

    async def inner(scope, receive, send):
        seen["ip"] = auth.client_ip(Request(scope))

    app = ProxyHeadersMiddleware(inner, trusted_hosts=flag)
    scope = {"type": "http", "headers": [(b"x-forwarded-for", b"198.51.100.7")],
             "client": ("203.0.113.9", 40000), "scheme": "http", "method": "GET", "path": "/"}
    asyncio.run(app(scope, None, None))
    assert seen["ip"] == "203.0.113.9"
