"""Log sanitization helpers — prevent secrets from leaking into log files."""

from __future__ import annotations


def sanitize_exc(exc: BaseException) -> str:
    """Return repr(exc) with any known secrets replaced by <REDACTED>.

    python-telegram-bot and httpx can embed the bot token in exception messages
    (e.g. the full request URL api.telegram.org/bot<TOKEN>/getMe).  This helper
    scrubs them out before they reach structlog / /tmp/onlime.log.
    """
    from onlime.security.secrets import get_secret_or_env

    msg = repr(exc)
    for account, env_var in (
        ("telegram-bot-token", "TELEGRAM_BOT_TOKEN"),
        ("claude-api-key", "ANTHROPIC_API_KEY"),
        ("slack-bot-token", "SLACK_BOT_TOKEN"),
        ("kakao-api-key", "KAKAO_API_KEY"),
    ):
        try:
            secret = get_secret_or_env(account, env_var)
        except Exception:
            secret = None
        if secret and len(secret) >= 8 and secret in msg:
            msg = msg.replace(secret, "<REDACTED>")
    return msg
