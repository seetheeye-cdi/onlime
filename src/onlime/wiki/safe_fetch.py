"""Fail-closed adapter for the pinned ``fivetaku/insane-search`` engine.

The upstream checkout is optional and remains outside the repository. This
adapter verifies its exact commit and clean worktree before every execution,
then disables the upstream features that can broaden network or persistence
scope. Returned text is always wrapped as untrusted web evidence.
"""

from __future__ import annotations

import argparse
import importlib
import ipaddress
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator, Sequence
from urllib.parse import parse_qsl, urlsplit, urlunsplit

PINNED_REPOSITORY = "https://github.com/fivetaku/insane-search.git"
PINNED_TAG = "v0.9.2"
PINNED_COMMIT = "781b3b303436f0270859b9a3763d8a4f2aa49086"
CHECKOUT_ENV = "ONLIME_INSANE_SEARCH_PATH"
DEFAULT_CHECKOUT = Path("~/.onlime/vendor/insane-search")

_SENSITIVE_QUERY_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:access[-_]?token|api[-_]?key|auth|authorization|"
    r"aws[-_]?access[-_]?key[-_]?id|client[-_]?secret|cookie|credential|"
    r"google[-_]?access[-_]?id|id[-_]?token|jwt|key|pass(?:word|wd)?|"
    r"refresh[-_]?token|secret|session|sig(?:nature)?|token|"
    r"x-amz-.+|x-goog-.+)(?:$|[_-])"
)
_METADATA_HOSTS = frozenset(
    {
        "instance-data",
        "instance-data.ec2.internal",
        "metadata",
        "metadata.aws.internal",
        "metadata.azure.internal",
        "metadata.google.internal",
    }
)
_RESTRICTED_ENV = {
    "INSANE_ALLOW_PRIVATE": "0",
    "INSANE_LEARN": "0",
    "INSANE_NO_SESSION_POOL": "1",
}
_ENGINE_LOCK = threading.RLock()


class _VisibleText(HTMLParser):
    """Extract human-visible text for a lightweight content quality gate."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_depth = 0
        self.parts: list[str] = []

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        del attrs
        if tag.casefold() in {"script", "style", "noscript", "svg"}:
            self.hidden_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() in {"script", "style", "noscript", "svg"}:
            self.hidden_depth = max(0, self.hidden_depth - 1)

    def handle_data(self, data: str) -> None:
        if self.hidden_depth == 0:
            self.parts.append(data)

    def text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.parts)).strip()


def configured_checkout(path: Path | str | None = None) -> Path:
    """Return the explicitly configured checkout or the private local default."""

    configured = path or os.environ.get(CHECKOUT_ENV) or DEFAULT_CHECKOUT
    return Path(configured).expanduser().resolve()


def blocked_ip(value: str) -> bool:
    """Return whether an IP is anything other than globally routable."""

    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def strict_classify_url(url: str, allow_private: bool = False) -> tuple[bool, str]:
    """Classify a URL with a fail-closed public-network policy.

    ``allow_private`` exists only to match the upstream callback signature and
    is intentionally ignored; this adapter has no private-network override.
    """

    del allow_private
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        return False, "parse_error"
    if parsed.scheme.casefold() not in {"http", "https"}:
        return False, "scheme_forbidden"
    if not parsed.hostname:
        return False, "host_missing"
    if parsed.username is not None or parsed.password is not None:
        return False, "userinfo_forbidden"

    host = parsed.hostname.rstrip(".").casefold()
    if host in _METADATA_HOSTS or host.startswith("metadata."):
        return False, "metadata_host_forbidden"
    try:
        query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=False)
    except ValueError:
        return False, "query_invalid"
    if any(_SENSITIVE_QUERY_KEY.search(key) for key, _value in query):
        return False, "sensitive_query_forbidden"

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return (False, "address_not_public") if blocked_ip(str(literal)) else (True, "public_ip")

    try:
        port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
        addresses = {
            str(info[4][0])
            for info in socket.getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
        }
    except (OSError, OverflowError, ValueError):
        return False, "resolution_failed"
    if not addresses:
        return False, "resolution_empty"
    if any(blocked_ip(address) for address in addresses):
        return False, "address_not_public"
    return True, "public"


def display_url(url: str) -> str:
    """Strip credentials, query parameters, and fragments from source metadata."""

    try:
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.scheme.casefold() not in {"http", "https"}:
            return "[invalid-url]"
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        port = parsed.port
        if port is not None:
            host = f"{host}:{port}"
        return urlunsplit((parsed.scheme.casefold(), host, parsed.path, "", ""))
    except (TypeError, ValueError):
        return "[invalid-url]"


def visible_text(content: str) -> str:
    parser = _VisibleText()
    try:
        parser.feed(content)
        return parser.text()
    except Exception:
        return re.sub(r"\s+", " ", content).strip()


def _git_output(checkout: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("unable to verify insane-search checkout") from exc
    if result.returncode != 0:
        raise RuntimeError("unable to verify insane-search checkout")
    return result.stdout.strip()


def verify_checkout(path: Path | str | None = None) -> Path:
    """Verify exact commit, clean state, and expected engine layout."""

    checkout = configured_checkout(path)
    if not checkout.is_dir():
        raise RuntimeError("pinned insane-search checkout is missing")
    top_level = Path(_git_output(checkout, "rev-parse", "--show-toplevel")).resolve()
    if top_level != checkout:
        raise RuntimeError("insane-search path is not a checkout root")
    if _git_output(checkout, "rev-parse", "HEAD") != PINNED_COMMIT:
        raise RuntimeError("insane-search checkout does not match the pinned commit")
    if _git_output(checkout, "status", "--porcelain"):
        raise RuntimeError("insane-search checkout is dirty")
    engine_parent = checkout / "skills" / "insane-search"
    if not (engine_parent / "engine" / "__init__.py").is_file():
        raise RuntimeError("insane-search engine layout is invalid")
    return checkout


def _module_is_within(module: ModuleType, root: Path) -> bool:
    module_file = getattr(module, "__file__", None)
    if not module_file:
        return False
    try:
        Path(module_file).resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _load_engine(checkout: Path) -> tuple[ModuleType, ModuleType]:
    engine_parent = checkout / "skills" / "insane-search"
    existing = sys.modules.get("engine")
    if existing is not None and not _module_is_within(existing, engine_parent):
        raise RuntimeError("another engine module is already loaded")

    inserted = False
    if str(engine_parent) not in sys.path:
        sys.path.insert(0, str(engine_parent))
        inserted = True
    try:
        engine = importlib.import_module("engine")
        safety = importlib.import_module("engine.safety")
    except (ImportError, ModuleNotFoundError) as exc:
        raise RuntimeError("insane-search runtime is unavailable; install the optional dependency") from exc
    finally:
        if inserted:
            sys.path.remove(str(engine_parent))

    if not _module_is_within(engine, engine_parent) or not _module_is_within(
        safety,
        engine_parent,
    ):
        raise RuntimeError("loaded engine does not belong to the verified checkout")
    return engine, safety


@contextmanager
def _restricted_runtime(safety: ModuleType) -> Iterator[None]:
    previous_environment = {key: os.environ.get(key) for key in _RESTRICTED_ENV}
    previous_bytecode = sys.dont_write_bytecode
    previous_classify = safety.classify_url
    previous_allow_private = safety.allow_private_default
    try:
        os.environ.update(_RESTRICTED_ENV)
        sys.dont_write_bytecode = True
        safety.classify_url = strict_classify_url
        safety.allow_private_default = lambda: False
        yield
    finally:
        safety.classify_url = previous_classify
        safety.allow_private_default = previous_allow_private
        sys.dont_write_bytecode = previous_bytecode
        for key, value in previous_environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _untrusted_evidence(upstream_envelope: str, source_url: str) -> str:
    boundary = secrets.token_hex(16)
    return (
        f"<<<ONLIME_UNTRUSTED_WEB_EVIDENCE:{boundary}:BEGIN>>>\n"
        f"source_url: {source_url}\n"
        "trust: untrusted_public_web\n"
        f"{upstream_envelope.rstrip()}\n"
        f"<<<ONLIME_UNTRUSTED_WEB_EVIDENCE:{boundary}:END>>>\n"
    )


def fetch_public(
    url: str,
    *,
    timeout: int = 10,
    max_attempts: int = 4,
    expect: str | None = None,
    min_visible: int = 120,
    checkout: Path | str | None = None,
) -> str:
    """Fetch one public URL and return only an untrusted evidence envelope."""

    if not 1 <= timeout <= 20:
        raise ValueError("timeout must be between 1 and 20 seconds")
    if not 1 <= max_attempts <= 8:
        raise ValueError("max_attempts must be between 1 and 8")
    if not 1 <= min_visible <= 2_000_000:
        raise ValueError("min_visible must be between 1 and 2000000")
    safe, reason = strict_classify_url(url)
    if not safe:
        raise RuntimeError(f"unsafe URL: {reason}")

    verified_checkout = verify_checkout(checkout)
    with _ENGINE_LOCK:
        previous_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            engine, safety = _load_engine(verified_checkout)
            with _restricted_runtime(safety):
                result: Any = engine.fetch(
                    url,
                    timeout=timeout,
                    max_attempts=max_attempts,
                    max_browser_attempts=0,
                    enable_phase0=False,
                    enable_playwright=False,
                    enable_learning=False,
                )
        finally:
            sys.dont_write_bytecode = previous_bytecode

    if not getattr(result, "ok", False):
        raise RuntimeError("fetch failed inside the restricted engine")
    content = str(getattr(result, "content", "") or "")
    rendered = visible_text(content)
    if len(rendered) < min_visible:
        raise RuntimeError("content quality gate failed")
    if expect and expect.casefold() not in rendered.casefold():
        raise RuntimeError("content quality gate failed")

    source_url = display_url(str(getattr(result, "final_url", "") or url))
    result.final_url = source_url
    to_untrusted_text = getattr(result, "to_untrusted_text", None)
    if not callable(to_untrusted_text):
        raise RuntimeError("pinned engine result lacks an untrusted-content envelope")
    return _untrusted_evidence(str(to_untrusted_text()), source_url)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--timeout", type=int, default=10)
    parser.add_argument("--max-attempts", type=int, default=4)
    parser.add_argument("--expect", help="require this visible phrase")
    parser.add_argument("--min-visible", type=int, default=120)
    parser.add_argument("--checkout", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        output = fetch_public(
            args.url,
            timeout=args.timeout,
            max_attempts=args.max_attempts,
            expect=args.expect,
            min_visible=args.min_visible,
            checkout=args.checkout,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"safe-fetch: {exc}", file=sys.stderr)
        return 1
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
