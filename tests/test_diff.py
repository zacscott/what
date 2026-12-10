"""Lists the symbols a change touched, and the callers of each one."""

import json
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import git

from what import cli, log, search
from what import git as git_commands
from what.index import Index

SHOP = """class Shop:
    def open(self):
        return "open"

    def close(self, hour):
        return hour

    def count(self):
        total = 1
        return total


def weigh(fruit):
    return len(fruit)
"""

TILL = """def ring_up(shop):
    shop.close(5)
    return weigh("pear")
"""

SETTINGS = """name: shop
open: 9
close: 17
"""

# Shop.count's body changes, Shop.close takes another parameter, Shop.sweep is new and weigh is gone.
CHANGED_SHOP = """class Shop:
    def open(self):
        return "open"

    def close(self, hour, minute):
        return hour

    def count(self):
        total = 2
        return total

    def sweep(self):
        return "swept"
"""


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    """A repository whose main branch has a shop and a till, and whose feature branch changes the shop."""
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "src/shop.py").write_text(SHOP)
    (root / "src/till.py").write_text(TILL)
    (root / "config/settings.yaml").write_text(SETTINGS)

    git(root, "init", "-q", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "Open the shop")

    git(root, "checkout", "-q", "-b", "feature")
    (root / "src/shop.py").write_text(CHANGED_SHOP)
    (root / "config/settings.yaml").write_text(SETTINGS.replace("9", "8").replace("17", "18"))
    git(root, "commit", "-q", "-am", "Change the shop")
    git(root, "checkout", "-q", "main")

    return root


@pytest.fixture
def shop_index(shop: Path, tmp_path: Path) -> Index:
    return Index(shop, cache_dir=tmp_path / "cache")


def test_diff_marks_each_symbol_by_what_the_change_did_to_it(shop_index: Index) -> None:
    lines = search.diff(shop_index, "main", ref="feature").result().text.splitlines()

    assert lines[0].startswith("4 symbols in 2 files: 2 changed, 1 added, 1 removed. Compared with main at ")
    assert lines[2:] == [
        "config/settings.yaml [changed]",
        "lines 2-3",
        "",
        "src/shop.py [changed]",
        "weigh [removed]",
        "  callers: 1 in 1 file, 1 not in this change",
        "5-6:def close(self, hour, minute): [signature changed]",
        "  was: def close(self, hour):",
        "  callers: 2 in 2 files, 1 not in this change",
        "8-10:def count(self): [changed]",
        "  callers: none",
        "12-13:def sweep(self): [added]",
    ]


def test_diff_lists_the_method_a_change_is_in_and_not_its_class(shop_index: Index) -> None:
    output = search.diff(shop_index, "main", ref="feature").result().text

    assert "def count(self): [changed]" in output
    assert "class Shop" not in output


def test_diff_shows_the_callers_outside_the_change_with_callers(shop_index: Index) -> None:
    lines = search.diff(shop_index, "main", ref="feature", callers=3).result().text.splitlines()

    position = lines.index("weigh [removed]")
    assert lines[position + 1 : position + 4] == [
        "  callers: 1 in 1 file, 1 not in this change",
        "    src/till.py-1-def ring_up(shop):",
        '    src/till.py:3:    return weigh("pear")',
    ]


def test_diff_counts_a_caller_inside_the_change_as_in_it(shop: Path, shop_index: Index) -> None:
    git(shop, "checkout", "-q", "feature")
    (shop / "src/shop.py").write_text(CHANGED_SHOP.replace('return "swept"', "return self.count()"))

    output = search.diff(shop_index, "main").result().text

    assert "8-10:def count(self): [changed]\n  callers: 1 in 1 file, 0 not in this change" in output


def test_diff_shows_an_uncommitted_edit_without_ref(shop: Path, shop_index: Index) -> None:
    (shop / "src/shop.py").write_text(SHOP.replace("total = 1", "total = 3"))
    (shop / "src/scale.py").write_text("def tare():\n    return 0\n")

    lines = search.diff(shop_index, None).result().text.splitlines()

    assert lines[2:] == [
        "src/scale.py [added]",
        "1-2:def tare(): [added]",
        "",
        "src/shop.py [changed]",
        "8-10:def count(self): [changed]",
        "  callers: none",
    ]


def test_diff_shows_a_deleted_file_and_its_removed_symbols(shop: Path, shop_index: Index) -> None:
    (shop / "src/till.py").unlink()

    lines = search.diff(shop_index, "main").result().text.splitlines()

    assert lines[2:] == ["src/till.py [deleted]", "ring_up [removed]", "  callers: none"]


def test_diff_shows_a_removed_line_outside_every_symbol_at_the_line_before_it(
    shop: Path,
    shop_index: Index,
) -> None:
    (shop / "config/settings.yaml").write_text(SETTINGS.replace("open: 9\n", ""))

    assert search.diff(shop_index, "main").result().text.splitlines()[2:] == [
        "config/settings.yaml [changed]",
        "line 1",
    ]


def test_diff_shows_a_binary_file_by_its_path_and_status_only(shop: Path, shop_index: Index) -> None:
    (shop / "logo.png").write_bytes(b"\x89PNG\0\0")

    assert search.diff(shop_index, "main").result().text.splitlines()[2:] == ["logo.png [added]"]


def test_diff_ignores_a_signature_that_only_wraps(shop: Path, shop_index: Index) -> None:
    (shop / "src/shop.py").write_text(
        SHOP.replace("def close(self, hour):", "def close(\n        self,\n        hour,\n    ):")
    )

    output = search.diff(shop_index, "main").result().text

    assert "[signature changed]" not in output
    assert "def close(self, hour): [changed]" in output


def test_diff_keeps_only_the_files_path_matches(shop_index: Index) -> None:
    lines = search.diff(shop_index, "main", ref="feature", path="*.yaml").result().text.splitlines()

    assert lines[0].startswith("0 symbols in 1 file")
    assert lines[2:] == ["config/settings.yaml [changed]", "lines 2-3"]


def test_diff_leaves_out_the_symbols_past_the_limit(shop_index: Index) -> None:
    lines = search.diff(shop_index, "main", ref="feature", limit=2).result().text.splitlines()

    assert lines[0].startswith("4 symbols in 2 files")
    assert "def count(self): [changed]" not in lines
    assert lines[-1] == "(2 more symbols not shown. Use --limit or --path to see more.)"


def test_diff_says_callers_come_from_the_working_tree_with_ref(shop_index: Index) -> None:
    summary = search.diff(shop_index, "main", ref="feature").summary

    assert summary.endswith("Callers are from the working tree, because the index doesn't hold feature.")


def test_diff_compares_with_the_default_branch_without_base(shop: Path, shop_index: Index) -> None:
    git(shop, "checkout", "-q", "feature")

    assert search.diff(shop_index, None).summary.startswith("4 symbols in 2 files")


# The command line.

runner = CliRunner()


@pytest.fixture
def at_shop(shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WHAT_ROOT", str(shop))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    log.show_errors()
    return shop


def test_diff_with_no_changes_exits_with_1(at_shop: Path) -> None:
    result = runner.invoke(cli.app, ["diff"], prog_name="what")

    assert result.exit_code == cli.NOTHING_FOUND
    assert result.stdout == ""
    assert result.stderr.startswith("No changes. Compared with main at ")


def test_diff_with_an_unknown_ref_exits_with_2(at_shop: Path) -> None:
    result = runner.invoke(cli.app, ["diff", "nosuchref"], prog_name="what")

    assert result.exit_code == cli.ERROR
    assert result.stderr == "what: 'nosuchref' is not a branch, tag or commit in this repository\n"


def test_diff_prints_one_object_for_each_symbol_with_json(at_shop: Path) -> None:
    result = runner.invoke(cli.app, ["diff", "main", "--ref", "feature", "--json"], prog_name="what")
    records = [json.loads(line) for line in result.stdout.splitlines()]

    assert records[0]["type"] == "note"
    assert records[1] == {
        "type": "lines",
        "path": "config/settings.yaml",
        "status": "changed",
        "line": 2,
        "end_line": 3,
        "mark": "changed",
    }
    assert records[3] == {
        "type": "symbol",
        "path": "src/shop.py",
        "status": "changed",
        "symbol": "Shop.close",
        "kind": "function",
        "line": 5,
        "end_line": 6,
        "signature": "def close(self, hour, minute):",
        "was": "def close(self, hour):",
        "mark": "signature changed",
        "callers": 2,
        "callers_outside": 1,
    }


def test_diff_of_50_changed_symbols_takes_under_3_seconds(shop: Path, shop_index: Index) -> None:
    functions = "".join(f"def pick_{number}(fruit):\n    return fruit\n\n\n" for number in range(50))
    callers = "".join(f"def use_{number}():\n    return pick_{number}(1)\n\n\n" for number in range(50))
    (shop / "src/picks.py").write_text(functions)
    (shop / "src/uses.py").write_text(callers)
    git(shop, "add", ".")
    git(shop, "commit", "-q", "-m", "Add picks")
    git(shop, "checkout", "-q", "-b", "picks")
    (shop / "src/picks.py").write_text(functions.replace("return fruit", "return fruit * 2"))
    shop_index.refresh()

    started = time.perf_counter()
    report = search.diff(shop_index, "main")

    assert time.perf_counter() - started < 3
    assert report.summary.startswith("50 symbols in 1 file: 50 changed")


def test_changed_lines_names_each_file_and_its_hunks(shop: Path) -> None:
    hunks = git_commands.changed_lines(shop, base="main", tip="feature", paths=["src/shop.py", "config/settings.yaml"])

    assert hunks["config/settings.yaml"] == [git_commands.Hunk(2, 2, 2, 2)]
    assert hunks["src/shop.py"] == [
        git_commands.Hunk(5, 1, 5, 1),
        git_commands.Hunk(9, 1, 9, 1),
        git_commands.Hunk(12, 3, 12, 2),
    ]


def test_changed_lines_reads_paths_that_git_quotes_or_ends_with_a_tab(shop: Path) -> None:
    names = ["sp ace.py", 'say "hi".py', "back\\slash.py", "café.py"]
    for name in names:
        (shop / name).write_text("a = 1\n")
    git(shop, "add", ".")
    git(shop, "commit", "-q", "-m", "Add odd names")
    for name in names:
        (shop / name).write_text("a = 2\n")

    hunks = git_commands.changed_lines(shop, base="HEAD", tip=None, paths=names)

    assert hunks == {name: [git_commands.Hunk(1, 1, 1, 1)] for name in names}
