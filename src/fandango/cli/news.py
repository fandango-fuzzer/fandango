"""What is new in Fandango, as shown by `fandango news`.

Add an entry here for every release that users should hear about, newest first. The
release notes (`docs/ReleaseNotes.md`) list all changes; this is the short version.
"""

import textwrap
from dataclasses import dataclass
from typing import Optional

import fandango


@dataclass(frozen=True)
class NewsItem:
    """
    One piece of news.

    :param title: What is new, in a few words.
    :param text: What it does for the user, in one or two sentences.
    :param command: A command to try it with, if there is one.
    :param page: The page of the documentation that explains it (without extension).
    """

    title: str
    text: str
    command: Optional[str] = None
    page: Optional[str] = None


@dataclass(frozen=True)
class ReleaseNews:
    """The news of one release."""

    version: str
    items: tuple[NewsItem, ...]


NEWS: tuple[ReleaseNews, ...] = (
    ReleaseNews(
        "1.4",
        (
            NewsItem(
                "A new generation algorithm: Tablao",
                "Tablao sorts the valid inputs of a spec into classes and takes the classes "
                "in turns, so even a few inputs differ in the choices that matter. "
                "Fandango's genetic algorithm remains the default.",
                command="fandango fuzz -f SPEC.fan --algorithm tablao -n 100",
                page="Algorithms",
            ),
            NewsItem(
                "This command",
                "'fandango news' shows what is new in Fandango.",
                command="fandango news --all",
            ),
        ),
    ),
    ReleaseNews(
        "1.3",
        (
            NewsItem(
                "Ready-made specs from Fanbase",
                "Fandango fetches specs for common file formats by name.",
                command="fandango fuzz -F png -n 10",
                page="Fanbase",
            ),
            NewsItem(
                "A faster parser",
                "Long inputs are parsed much faster than before.",
                page="Parsing",
            ),
        ),
    ),
    ReleaseNews(
        "1.2",
        (
            NewsItem(
                "Permutations and timers",
                "Grammars can produce and parse symbols in any order, and protocol specs "
                "can start timers and react when they expire.",
                page="Timers",
            ),
            NewsItem(
                "Guidance by code coverage (experimental)",
                "Fandango can steer inputs towards code of a program that has not been "
                "reached yet.",
                page="Diversity",
            ),
        ),
    ),
)


def format_news(releases: tuple[ReleaseNews, ...], width: int = 80) -> str:
    """
    Format the news of the given releases as text.

    :param releases: The releases, in the order in which to show them.
    :param width: The width at which to wrap the text. Commands and links are not wrapped.
    """
    homepage = fandango.homepage().rstrip("/")
    lines: list[str] = []
    for release in releases:
        if lines:
            lines.append("")
        lines.append(f"New in Fandango {release.version}")
        for item in release.items:
            lines.append("")
            lines.append(f"* {item.title}")
            lines.extend(
                textwrap.wrap(
                    item.text,
                    width=width,
                    initial_indent="  ",
                    subsequent_indent="  ",
                )
            )
            if item.command is not None:
                lines.append(f"  Try it: {item.command}")
            if item.page is not None:
                lines.append(f"  Read more: {homepage}/{item.page}.html")
    return "\n".join(lines)
