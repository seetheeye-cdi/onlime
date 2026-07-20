from __future__ import annotations

import os
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from onlime.wiki import safe_fetch


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "https://metadata.google.internal/",
        "https://user:password@example.com/",
        "https://example.com/?access_token=secret",
        "https://example.com/?token=secret",
        "https://example.com/?x-amz-signature=secret",
    ],
)
def test_rejects_non_public_or_credential_bearing_urls(url: str) -> None:
    assert safe_fetch.strict_classify_url(url)[0] is False


def test_private_network_override_is_intentionally_ignored() -> None:
    assert safe_fetch.strict_classify_url(
        "http://127.0.0.1/",
        allow_private=True,
    ) == (False, "address_not_public")


@mock.patch("socket.getaddrinfo")
def test_dns_resolution_fails_closed(getaddrinfo: mock.Mock) -> None:
    getaddrinfo.side_effect = socket.gaierror("no dns")

    ok, reason = safe_fetch.strict_classify_url("https://example.invalid/")

    assert ok is False
    assert reason == "resolution_failed"


@mock.patch("socket.getaddrinfo")
def test_rejects_hostname_resolving_to_non_public_address(
    getaddrinfo: mock.Mock,
) -> None:
    getaddrinfo.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.2", 443))]

    assert safe_fetch.strict_classify_url("https://example.test/") == (
        False,
        "address_not_public",
    )


@mock.patch("socket.getaddrinfo")
def test_accepts_public_resolution(getaddrinfo: mock.Mock) -> None:
    getaddrinfo.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    assert safe_fetch.strict_classify_url("https://example.com/article")[0] is True


def test_display_url_strips_credentials_query_and_fragment() -> None:
    displayed = safe_fetch.display_url("https://user:password@example.com:8443/article?token=secret#fragment")

    assert displayed == "https://example.com:8443/article"
    assert "password" not in displayed
    assert "secret" not in displayed


def test_visible_text_omits_non_visible_elements() -> None:
    content = "<style>hidden</style><main>Hello <b>world</b></main><script>token = 'bad'</script>"

    assert safe_fetch.visible_text(content) == "Hello world"


def test_checkout_path_defaults_outside_repository(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(safe_fetch.CHECKOUT_ENV, raising=False)

    assert safe_fetch.configured_checkout() == (tmp_path / ".onlime/vendor/insane-search")


def test_verify_checkout_requires_exact_clean_pin(tmp_path: Path) -> None:
    engine_file = tmp_path / "skills" / "insane-search" / "engine" / "__init__.py"
    engine_file.parent.mkdir(parents=True)
    engine_file.write_text("", encoding="utf-8")
    outputs = iter(
        [
            str(tmp_path),
            safe_fetch.PINNED_COMMIT,
            "",
        ]
    )

    with mock.patch.object(
        safe_fetch,
        "_git_output",
        side_effect=lambda *_args: next(outputs),
    ):
        assert safe_fetch.verify_checkout(tmp_path) == tmp_path


@pytest.mark.parametrize(
    "outputs",
    [
        ("{root}", "0000000000000000000000000000000000000000", ""),
        ("{root}", safe_fetch.PINNED_COMMIT, "?? injected.py"),
    ],
)
def test_verify_checkout_rejects_wrong_pin_or_dirty_state(
    tmp_path: Path,
    outputs: tuple[str, str, str],
) -> None:
    engine_file = tmp_path / "skills" / "insane-search" / "engine" / "__init__.py"
    engine_file.parent.mkdir(parents=True)
    engine_file.write_text("", encoding="utf-8")
    git_outputs = iter(value.format(root=tmp_path) for value in outputs)

    with (
        mock.patch.object(
            safe_fetch,
            "_git_output",
            side_effect=lambda *_args: next(git_outputs),
        ),
        pytest.raises(RuntimeError),
    ):
        safe_fetch.verify_checkout(tmp_path)


def test_fetch_forces_restricted_engine_and_untrusted_envelope(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for key in safe_fetch._RESTRICTED_ENV:
        monkeypatch.delenv(key, raising=False)
    previous_classify = object()
    previous_allow = object()
    safety = SimpleNamespace(
        classify_url=previous_classify,
        allow_private_default=previous_allow,
    )
    calls: dict[str, object] = {}

    class FakeResult:
        ok = True
        content = "<main>" + ("verified public article " * 20) + "</main>"
        final_url = "https://user:password@example.com/article?access_token=secret#part"

        def to_untrusted_text(self) -> str:
            calls["envelope_url"] = self.final_url
            return "<UPSTREAM_UNTRUSTED>article body</UPSTREAM_UNTRUSTED>"

    def fake_fetch(url: str, **kwargs: object) -> FakeResult:
        calls["url"] = url
        calls["kwargs"] = kwargs
        calls["env"] = {key: os.environ.get(key) for key in safe_fetch._RESTRICTED_ENV}
        calls["classifier"] = safety.classify_url
        calls["allow_private"] = safety.allow_private_default()
        return FakeResult()

    engine = SimpleNamespace(fetch=fake_fetch)
    monkeypatch.setattr(
        safe_fetch,
        "strict_classify_url",
        lambda _url, allow_private=False: (True, "public"),
    )
    monkeypatch.setattr(safe_fetch, "verify_checkout", lambda _path: tmp_path)
    monkeypatch.setattr(
        safe_fetch,
        "_load_engine",
        lambda _checkout: (engine, safety),
    )

    output = safe_fetch.fetch_public(
        "https://example.com/article?q=public",
        min_visible=10,
    )

    kwargs = calls["kwargs"]
    assert kwargs == {
        "timeout": 10,
        "max_attempts": 4,
        "max_browser_attempts": 0,
        "enable_phase0": False,
        "enable_playwright": False,
        "enable_learning": False,
    }
    assert calls["env"] == safe_fetch._RESTRICTED_ENV
    assert calls["classifier"] is safe_fetch.strict_classify_url
    assert calls["allow_private"] is False
    assert safety.classify_url is previous_classify
    assert safety.allow_private_default is previous_allow
    assert all(os.environ.get(key) is None for key in safe_fetch._RESTRICTED_ENV)
    assert calls["envelope_url"] == "https://example.com/article"
    assert "trust: untrusted_public_web" in output
    assert "ONLIME_UNTRUSTED_WEB_EVIDENCE" in output
    assert "password" not in output
    assert "access_token" not in output
    assert "secret" not in output


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"timeout": 0}, "timeout"),
        ({"max_attempts": 9}, "max_attempts"),
        ({"min_visible": 0}, "min_visible"),
    ],
)
def test_fetch_validates_resource_bounds(
    kwargs: dict[str, int],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        safe_fetch.fetch_public("https://example.com", **kwargs)
