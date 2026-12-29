import pytest
from packaging.version import Version

import fandango
from fandango.cli.news import NEWS, NewsItem, ReleaseNews, format_news

from .utils import DOCS_ROOT, run_command


def test_news_shows_the_latest_release():
    out, err, code = run_command(["fandango", "news"])
    assert (code, err) == (0, "")
    assert out.startswith(f"New in Fandango {NEWS[0].version}\n")
    assert NEWS[1].version not in out


@pytest.mark.parametrize("flag", ["--all", "-a"])
def test_news_shows_all_releases(flag):
    out, err, code = run_command(["fandango", "news", flag])
    assert (code, err) == (0, "")
    titles = [line for line in out.splitlines() if line.startswith("New in Fandango")]
    assert titles == [f"New in Fandango {release.version}" for release in NEWS]


def test_latest_news_belong_to_this_version():
    # If this fails, a new minor release has no entry in `fandango.cli.news.NEWS` yet.
    assert (
        Version(NEWS[0].version).release[:2] == Version(fandango.version()).release[:2]
    )


def test_news_are_ordered_from_new_to_old():
    versions = [Version(release.version) for release in NEWS]
    assert versions == sorted(versions, reverse=True)


def test_news_link_to_existing_pages():
    pages = {item.page for release in NEWS for item in release.items if item.page}
    assert [page for page in pages if not (DOCS_ROOT / f"{page}.md").exists()] == []


def test_only_text_is_wrapped():
    command = "fandango fuzz " + "-f a.fan " * 10
    item = NewsItem("Title", "word " * 30, command=command, page="Page")
    lines = format_news((ReleaseNews("9.9", (item,)),), width=40).splitlines()
    assert f"  Try it: {command}" in lines
    text = lines[lines.index("* Title") + 1 : lines.index(f"  Try it: {command}")]
    assert len(text) > 1 and all(len(line) <= 40 for line in text)
