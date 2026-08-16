from __future__ import annotations

from onlime.connectors import web


def test_strip_render_artifacts_removes_ansi_and_bracketed_paste():
    raw = "\x1b[200~hello\x1b[O world\x1b[I\x1b[201~\x1b[31m!\x1b[0m"
    assert web._strip_render_artifacts(raw) == "hello world!"


def test_normalize_creator_joins_unique_items():
    assert web._normalize_creator(["Katie Kirsch", "Substack", "Substack"]) == "Katie Kirsch, Substack"


def test_is_substack_teaser_detects_preview_shell():
    teaser = (
        "[![a16z](https://example.com/logo.png)](https://www.a16z.news/)\n\n"
        "Read distraction-free on Substack\n\n"
        "![User's avatar](https://example.com/avatar.png)"
    )
    assert web._is_substack_teaser(teaser, "www.a16z.news") is True


def test_is_substack_teaser_allows_real_article_body():
    article = (
        "First, a quick backstory. I grew up in the Bay Area and moved back to SF.\n\n"
        "The new proof of work is your mutuals."
    )
    assert web._is_substack_teaser(article, "www.a16z.news") is False
