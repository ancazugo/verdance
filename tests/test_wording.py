"""One word for one thing, in everything verdance writes for a person to read.

The list and its reasons are in `docs/development.md`. Names a file or a setting
is keyed by (`criteria_met`, `meets_30`, `gee_project`) keep their spelling.
"""

import ast
import json
import pathlib
import re

import pytest

DOCS = pathlib.Path("docs")
PAGES = sorted(p for p in DOCS.rglob("*.md") if "superpowers" not in p.parts)
SRC = pathlib.Path("src/verdance")

#: What not to write, and what to write instead.
WORDS = {
    r"\bcriteri(on|a)\b": "part(s) of the rule",
    r"\bcensus[- ]units?\b": "census area",
    r"\bsub-geo units?\b": "census area",
    r"\bgeo codes?\b": "region, or area code",
    r"\bevaluated buildings\b": "buildings with a result",
    r"\bvisible trees\b|\btrees visible\b(?! in the CHM)": "trees in view",
    r"\bGEE\b": "Earth Engine",
    r"\bmap viewer\b": "dashboard",
    r"\bindexes\b": "indices",
    r"\d %(?!\w)|^ %(?! *\d)": "30%, with no space",  # the second after a formatted number
}

#: The examples in the repository; a local study beside them is its owner's to word.
EXAMPLES = ["generic", "osm", "open_buildings", "nairobi", "westminster", "booth_london", "england", "anglesey"]

#: Values written into the output files, which other programs read.
RECORDED = {"census unit"}


def _found(text: str) -> list[str]:
    return [f"'{m.group()}' → {instead}" for pattern, instead in WORDS.items()
            for m in re.finditer(pattern, text, re.I if pattern.startswith(r"\bcrit") else 0)]


def _messages(path: pathlib.Path) -> list[tuple[int, str]]:
    """Strings with a space in them, leaving out the docstrings of functions, classes and modules.

    The docstrings of the commands stay in: `verdance <command> --help` prints them.
    """
    tree = ast.parse(path.read_text())
    skipped = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if any("app.command" in ast.unparse(d) for d in getattr(node, "decorator_list", [])):
            continue
        first = node.body[0] if node.body else None
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
            skipped.add(id(first.value))
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and " " in node.value
            and id(node) not in skipped and node.value not in RECORDED]


def test_the_scan_sees_what_it_should():
    """A guard that reads nothing passes for ever."""
    assert _found("the criterion") and _found("at 30 % canopy") and _found("needs GEE")
    assert not _found("30% of buildings meet this part of the rule")
    cli = [text for _, text in _messages(SRC / "cli.py")]
    assert any(text.startswith("Run one verdance module") for text in cli), "the commands' own help"
    assert any("Path to study-area YAML" in text for text in cli), "the options' help"


@pytest.mark.parametrize("path", sorted(SRC.rglob("*.py")), ids=lambda p: str(p.relative_to(SRC)))
def test_messages_use_the_agreed_words(path):
    wrong = [f"{path}:{line}: {found}" for line, text in _messages(path) for found in _found(text)]
    assert not wrong, "\n".join(wrong)


@pytest.mark.parametrize("page", [*PAGES, pathlib.Path("README.md")], ids=str)
def test_pages_use_the_agreed_words(page):
    prose = re.sub(r"```.*?```|`[^`\n]*`", "``", page.read_text(), flags=re.S)
    if page.name == "development.md":  # the list itself names the words to avoid
        prose = re.sub(r"<!-- words -->.*?<!-- /words -->", "", prose, flags=re.S)
    assert not _found(prose), f"{page}: {_found(prose)}"


@pytest.mark.parametrize("example", EXAMPLES)
def test_example_configs_use_the_agreed_words(example):
    text = pathlib.Path("examples", f"{example}.yaml").read_text()
    comments = "\n".join(line.partition("#")[2] for line in text.splitlines())
    assert not _found(comments), f"{example}: {_found(comments)}"


def test_the_dashboard_uses_the_agreed_words():
    texts = json.loads((SRC / "viz/locales/en.json").read_text())
    wrong = {key: _found(text) for key, text in texts.items() if _found(text)}
    assert not wrong, wrong
