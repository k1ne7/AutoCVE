"""Project-local proxy configuration restricted to GitHub network requests."""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_PATH = Path(__file__).resolve().parents[2] / "github-network.json"
GITHUB_HOSTS = frozenset({"github.com", "api.github.com", "codeload.github.com"})


def github_proxy(url: str) -> str | None:
    if urlsplit(url).hostname not in GITHUB_HOSTS or not CONFIG_PATH.exists():
        return None
    configuration = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if not configuration.get("enabled", False):
        return None
    proxy = str(configuration.get("proxy") or "").strip()
    parsed = urlsplit(proxy)
    if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname or not parsed.port:
        raise ValueError("GitHub 代理地址无效，请检查 github-network.json")
    return proxy


def github_git_environment(url: str) -> dict[str, str] | None:
    proxy = github_proxy(url)
    if not proxy:
        return None
    # Override the deployment's NO_PROXY=* only for this Git subprocess.
    environment = dict(os.environ)
    environment.update(
        HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy,
        http_proxy=proxy, https_proxy=proxy, all_proxy=proxy,
        NO_PROXY="", no_proxy="", GIT_TERMINAL_PROMPT="0",
    )
    return environment


def github_http_options(url: str) -> dict:
    proxy = github_proxy(url)
    return {"proxy": proxy, "trust_env": False} if proxy else {}
