"""Lists the symbols a change touched, and the callers of each one."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import NamedTuple, assert_never

from what import git
from what.database import IndexSession
from what.index import Index, as_text, parsed_as
from what.models import KnownFile, path_matches
from what.output import Line, Result, note, nothing, plain, plural
from what.search.callers import FileCalls, Target, call_lines, calls_in, candidate_places
from what.search.lines import innermost
from what.search.ranking import TYPE_KINDS
from what.symbols import Symbol, extract, split_lines


class CannotCompare(Exception):
    """The repository has nothing to compare, such as no commits, or no history that the two sides share."""


class FileStatus(StrEnum):
    """What the change did to a file."""

    ADDED = "added"
    DELETED = "deleted"
    CHANGED = "changed"


class Change(StrEnum):
    """What the change did to a symbol. Output shows it after the symbol, as "[signature changed]"."""

    # The tip has the symbol and the base doesn't.
    ADDED = "added"
    # The base has the symbol and the tip doesn't.
    REMOVED = "removed"
    # Both have it, and its signature differs.
    SIGNATURE_CHANGED = "signature changed"
    # Both have it with the same signature, and a changed line is inside it.
    CHANGED = "changed"


class Callers(NamedTuple):
    """
    The calls of one symbol in the working tree. outside counts the calls that are not in a changed symbol or on a
    changed line, which a reviewer won't see in the diff. lines are the calls --callers asked to see.
    """

    hits: int
    files: int
    outside: int
    lines: list[Line]


@dataclass(frozen=True, slots=True)
class SymbolChange:
    """
    One symbol the change touched. symbol is the symbol at the tip, or at the base when it was removed. was is the
    signature at the base when the signature changed.
    """

    symbol: Symbol
    change: Change
    was: str | None = None
    callers: Callers | None = None

    @property
    def needs_callers(self) -> bool:
        """An added symbol is only called from code that this change added too, so its callers aren't searched."""
        return self.change != Change.ADDED

    @property
    def qualified_name(self) -> str:
        return f"{self.symbol.parent}.{self.symbol.name}" if self.symbol.parent else self.symbol.name


class LineRange(NamedTuple):
    """Changed lines at the tip that are outside every symbol, from first to last."""

    first: int
    last: int


type Entry = SymbolChange | LineRange


@dataclass(slots=True)
class FileDiff:
    """
    One file the change touched, and what it changed in the file in output order. readable is False for a binary
    or oversized file, which has no entries.
    """

    path: str
    status: FileStatus
    entries: list[Entry] = field(default_factory=list[Entry])
    readable: bool = True


@dataclass(frozen=True, slots=True)
class ChangeReport:
    """What `what diff` found. summary is its first line. left_out counts the symbols past --limit."""

    summary: str
    files: list[FileDiff]
    left_out: int = 0

    def result(self) -> Result:
        """The report as output lines of plain text. When nothing changed, the result says so and found is False."""
        if not self.files:
            return nothing(self.summary)

        lines = [note(self.summary)]
        for file in self.files:
            lines.append(note(""))
            lines.append(note(f"{file.path} [{file.status}]"))
            lines.extend(note(text) for entry in file.entries for text in _entry_text(entry))

        if self.left_out:
            lines.append(note(""))
            lines.append(
                note(f"({plural(self.left_out, 'more symbol')} not shown. Use --limit or --path to see more.)")
            )

        return Result(lines)

    def records(self) -> list[dict[str, object]]:
        """The report as the objects --json prints: the summary, then one object for each symbol, line range or file."""
        records: list[dict[str, object]] = [{"type": "note", "text": self.summary}]
        for file in self.files:
            if not file.entries:
                records.append({"type": "file", "path": file.path, "status": file.status.value})
            records.extend(_record(file, entry) for entry in file.entries)

        return records


def diff(
    index: Index,
    base: str | None,
    *,
    ref: str | None = None,
    path: str | None = None,
    callers: int = 0,
    limit: int = 40,
) -> ChangeReport:
    """
    The symbols that changed from the merge base of base and the tip to the tip, and the callers of each. The tip
    is ref, or the working tree when ref is None. base is the default branch when it is None. callers is how many
    caller lines are shown under each symbol. Raises git.UnknownRef for a ref that doesn't exist.
    """
    if not index.in_git:
        raise CannotCompare(f"what diff needs a git repository, and {index.root} is not one")

    index.refresh()
    base_name = base or _default_branch(index)
    base_commit = git.commit_of(index.root, base_name)
    tip_commit = git.commit_of(index.root, ref) if ref else git.head(index.root)
    if tip_commit is None:
        raise CannotCompare("The repository has no commits to compare with.")

    merge_base = git.merge_base(index.root, first=base_commit, second=tip_commit)
    if merge_base is None:
        raise CannotCompare(f"{base_name} and {ref or 'HEAD'} share no history, so they have no merge base.")

    with index.connect() as session:
        if ref:
            changes = git.file_changes(index.root, base=merge_base, tip=tip_commit)
        else:
            changes = _working_tree_changes(session.known_files(), git.files_at(index.root, merge_base))
        changes = [change for change in changes if path_matches(change.path, path)]

        hunks = git.changed_lines(
            index.root, base=merge_base, tip=tip_commit if ref else None, paths=[change.path for change in changes]
        )
        texts = _texts(index, changes, from_disk=ref is None)
        files = [_file_diff(session, change, texts=texts, hunks=hunks.get(change.path, [])) for change in changes]
        # The symbols past the limit are still part of the change, so they count before they are left out.
        in_change = _changed_places(files, hunks)
        counts = Counter(entry.change for file in files for entry in file.entries if isinstance(entry, SymbolChange))
        left_out = _limit_symbols(files, limit)

        for file in files:
            file.entries = [
                _with_callers(index, session, entry, in_change=in_change, shown=callers)
                if isinstance(entry, SymbolChange) and entry.needs_callers
                else entry
                for entry in file.entries
            ]

    compared = f"Compared with {base_name} at {merge_base[:7]} (merge base)."
    if not files:
        return ChangeReport(f"No changes. {compared}", [])

    changed = counts[Change.CHANGED] + counts[Change.SIGNATURE_CHANGED]
    summary = (
        f"{plural(counts.total(), 'symbol')} in {plural(len(files), 'file')}: {changed} changed, "
        f"{counts[Change.ADDED]} added, {counts[Change.REMOVED]} removed. {compared}"
    )
    if ref:
        summary += f" Callers are from the working tree, because the index doesn't hold {ref}."

    return ChangeReport(summary, files, left_out)


def _default_branch(index: Index) -> str:
    """The short name of the branch work merges into, such as "origin/main"."""
    default = git.default_branch(index.root)
    if default is None:
        raise CannotCompare("The repository has no default branch. Name the branch to compare with.")

    return default.removeprefix("refs/remotes/").removeprefix("refs/heads/")


def _working_tree_changes(live: dict[str, KnownFile], base: dict[str, str]) -> list[git.FileChange]:
    """
    The files that differ between a commit and the working tree, in path order. The index holds the blob id of
    every file in the working tree, untracked files included, so this needs no git command.
    """
    changes: list[git.FileChange] = []
    for path in sorted(live.keys() | base.keys()):
        tip_oid = live[path].oid if path in live else None
        if base.get(path) != tip_oid:
            changes.append(git.FileChange(path, base.get(path), tip_oid))

    return changes


class _Texts(NamedTuple):
    """The text of each blob the change touched, by blob id, and of each file in the working tree, by path."""

    blobs: dict[str, str | None]
    live: dict[str, str | None]

    def base(self, change: git.FileChange) -> str | None:
        return self.blobs.get(change.base_oid) if change.base_oid else None

    def tip(self, change: git.FileChange) -> str | None:
        if change.path in self.live:
            return self.live[change.path]
        return self.blobs.get(change.tip_oid) if change.tip_oid else None


def _texts(
    index: Index,
    changes: list[git.FileChange],
    *,
    from_disk: bool,
) -> _Texts:
    """Read both sides of every changed file. When from_disk is True, the tip side is the working tree."""
    oids = {change.base_oid for change in changes if change.base_oid}
    if not from_disk:
        oids |= {change.tip_oid for change in changes if change.tip_oid}

    blobs = {
        oid: as_text(content) if content is not None else None
        for oid, content in git.read_blobs(index.root, list(oids))
    }
    live = {change.path: index.read_live(change.path) for change in changes if from_disk and change.tip_oid}
    return _Texts(blobs, live)


def _file_diff(
    session: IndexSession,
    change: git.FileChange,
    *,
    texts: _Texts,
    hunks: list[git.Hunk],
) -> FileDiff:
    """What the change did to one file, with its symbols marked."""
    status = FileStatus.ADDED if change.base_oid is None else FileStatus.CHANGED
    if change.tip_oid is None:
        status = FileStatus.DELETED

    base_text = texts.base(change)
    tip_text = texts.tip(change)
    if (change.base_oid and base_text is None) or (change.tip_oid and tip_text is None):
        return FileDiff(change.path, status, readable=False)

    base = _Side(_symbols(session, change.path, oid=change.base_oid, text=base_text), split_lines(base_text or ""))
    tip = _Side(_symbols(session, change.path, oid=change.tip_oid, text=tip_text), split_lines(tip_text or ""))
    if status == FileStatus.ADDED:
        # An untracked file has no hunks from git, and every line of an added file is new.
        hunks = [git.Hunk(0, 0, 1, len(tip.lines))]
    elif status == FileStatus.DELETED:
        # Every symbol of a deleted file is removed, and its other lines have nowhere at the tip to be shown.
        hunks = []

    return FileDiff(change.path, status, _entries(base, tip, hunks))


class _Side(NamedTuple):
    """One side of a changed file: its symbols, and its lines of text."""

    symbols: list[Symbol]
    lines: list[str]

    def is_blank(self, line: int) -> bool:
        return not self.lines[line - 1].strip() if line <= len(self.lines) else True

    def innermost(self, line: int) -> Symbol | None:
        """
        The smallest symbol around a line. A decorator or attribute, such as "@property" or "#[Route]", counts for
        the symbol under it, since the grammar starts the symbol after it.
        """
        symbol = innermost(self.symbols, line)
        if symbol is not None:
            return symbol

        below = line
        while below <= len(self.lines) and self.lines[below - 1].lstrip().startswith(("@", "#[")):
            below += 1
        if below == line:
            return None

        return next((symbol for symbol in reversed(self.symbols) if symbol.line == below), None)


def _symbols(
    session: IndexSession,
    path: str,
    *,
    oid: str | None,
    text: str | None,
) -> list[Symbol]:
    """The symbols in one side of a file. The index has already parsed most contents, so only the rest are parsed."""
    if oid is None or text is None:
        return []

    row = session.blob_row(oid, parsed_as(path))
    if row is None:
        return extract(path, text)

    return [
        Symbol(hit.name, hit.kind, hit.parent, hit.line, hit.end_line, hit.signature)
        for hit in session.symbols_in_blob(row)
    ]


def _entries(
    base: _Side,
    tip: _Side,
    hunks: list[git.Hunk],
) -> list[Entry]:
    """
    Mark each symbol the change touched, and list the changed lines outside every symbol. A symbol is the same on
    both sides when its parent, name and kind are. A changed line counts for the innermost symbol around it only.
    Blank lines outside every symbol are left out, since they change around every added or removed symbol.
    """
    unmatched = defaultdict[tuple[str | None, str, str], list[Symbol]](list)
    for symbol in base.symbols:
        unmatched[_key(symbol)].append(symbol)

    # The symbol at the base that each symbol at the tip is, when there is one.
    before: dict[Symbol, Symbol] = {}
    for symbol in tip.symbols:
        if unmatched[_key(symbol)]:
            before[symbol] = unmatched[_key(symbol)].pop(0)
    removed = [symbol for symbols in unmatched.values() for symbol in symbols]

    touched: set[Symbol] = set()
    outside: set[int] = set()
    for hunk in hunks:
        removed_outside = False
        for line in _lines(hunk.base_start, hunk.base_count):
            symbol = base.innermost(line)
            if symbol is not None:
                touched.add(symbol)
            elif not base.is_blank(line):
                removed_outside = True

        for line in _lines(hunk.tip_start, hunk.tip_count):
            symbol = tip.innermost(line)
            if symbol is not None:
                touched.add(symbol)
            elif not tip.is_blank(line):
                outside.add(line)

        # Lines removed outside every symbol are shown at the line before them.
        if hunk.tip_count == 0 and removed_outside:
            outside.add(max(hunk.tip_start, 1))

    first: list[Entry] = [SymbolChange(symbol, Change.REMOVED) for symbol in removed]
    rest: list[Entry] = []
    for symbol in tip.symbols:
        was = before.get(symbol)
        if was is None:
            rest.append(SymbolChange(symbol, Change.ADDED))
        elif _normalised(was.signature) != _normalised(symbol.signature):
            first.append(SymbolChange(symbol, Change.SIGNATURE_CHANGED, was=was.signature))
        elif symbol in touched or was in touched:
            rest.append(SymbolChange(symbol, Change.CHANGED))

    rest.extend(_ranges(outside))
    return first + sorted(rest, key=_first_line)


def _key(symbol: Symbol) -> tuple[str | None, str, str]:
    return (symbol.parent, symbol.name, symbol.kind)


def _lines(start: int, count: int) -> range:
    return range(start, start + count)


def _normalised(signature: str) -> str:
    """A signature without the spacing that formatting alone changes, such as a parameter list that now wraps."""
    return "".join(signature.split())


def _ranges(lines: Iterable[int]) -> list[LineRange]:
    """Line numbers as runs of consecutive lines."""
    ranges: list[LineRange] = []
    for line in sorted(lines):
        if ranges and ranges[-1].last == line - 1:
            ranges[-1] = LineRange(ranges[-1].first, line)
        else:
            ranges.append(LineRange(line, line))

    return ranges


def _first_line(entry: Entry) -> int:
    match entry:
        case SymbolChange(symbol=symbol):
            return symbol.line
        case LineRange(first=first):
            return first
        case _:
            assert_never(entry)


def _limit_symbols(files: list[FileDiff], limit: int) -> int:
    """Keep the first limit symbols, in output order, and return how many were left out. Line ranges all stay."""
    kept = 0
    left_out = 0
    for file in files:
        entries: list[Entry] = []
        for entry in file.entries:
            if isinstance(entry, SymbolChange) and kept >= limit:
                left_out += 1
                continue
            kept += isinstance(entry, SymbolChange)
            entries.append(entry)
        file.entries = entries

    return left_out


def _changed_places(files: list[FileDiff], hunks: dict[str, list[git.Hunk]]) -> dict[str, list[LineRange]]:
    """
    The line ranges at the tip that the diff shows, by path: every changed line, and every symbol that changed or
    was added. A call inside them is "in this change".
    """
    places = defaultdict[str, list[LineRange]](list)
    for file in files:
        for entry in file.entries:
            if isinstance(entry, SymbolChange) and entry.change != Change.REMOVED:
                places[file.path].append(LineRange(entry.symbol.line, entry.symbol.end_line))
        for hunk in hunks.get(file.path, []):
            if hunk.tip_count:
                places[file.path].append(LineRange(hunk.tip_start, hunk.tip_start + hunk.tip_count - 1))

    return places


class _Call(NamedTuple):
    """One call of a symbol, whether it is inside the change, and the calls in its file, which output needs."""

    in_change: bool
    path: str
    line: int
    in_file: FileCalls
    call: tuple[int, str, bool]


def _with_callers(
    index: Index,
    session: IndexSession,
    entry: SymbolChange,
    *,
    in_change: dict[str, list[LineRange]],
    shown: int,
) -> SymbolChange:
    """The entry with the calls of its symbol in the working tree counted, and the first shown of them as lines."""
    symbol = entry.symbol
    named = session.symbols_named(symbol.name, parent=None, kind=None, path=None)
    target = Target(
        symbol.name,
        owner=symbol.parent,
        is_member=symbol.parent is not None and symbol.kind not in TYPE_KINDS,
        definitions=frozenset((hit.place.path, hit.line) for hit in named if hit.place.is_live),
    )

    calls: list[_Call] = []
    for place in candidate_places(index, session, target, path=None):
        in_file = calls_in(index, session, place, target=target)
        if in_file is not None:
            for call in in_file.calls:
                changed = _inside(in_change.get(place.path, []), call[0])
                calls.append(_Call(changed, place.path, call[0], in_file, call))

    calls.sort(key=lambda call: (call.in_change, call.path, call.line))
    lines: list[Line] = []
    # The calls to show are taken in order, those outside the change first, and grouped by file.
    groups = defaultdict[tuple[bool, str], list[_Call]](list)
    for call in calls[:shown]:
        groups[(call.in_change, call.path)].append(call)
    for group in groups.values():
        lines.extend(call_lines(group[0].in_file, calls=[call.call for call in group], target=target))

    found = Callers(
        hits=len(calls),
        files=len({call.path for call in calls}),
        outside=sum(not call.in_change for call in calls),
        lines=lines,
    )
    return SymbolChange(symbol, entry.change, entry.was, found)


def _inside(ranges: Sequence[LineRange], line: int) -> bool:
    return any(first <= line <= last for first, last in ranges)


def _entry_text(entry: Entry) -> list[str]:
    """One entry as lines of plain text."""
    match entry:
        case LineRange(first=first, last=last):
            return [f"line {first}" if first == last else f"lines {first}-{last}"]
        case SymbolChange():
            return _symbol_text(entry)
        case _:
            assert_never(entry)


def _symbol_text(entry: SymbolChange) -> list[str]:
    """One symbol as lines of plain text. Its details are indented under it, and its calls further."""
    symbol = entry.symbol
    if entry.change == Change.REMOVED:
        texts = [f"{entry.qualified_name} [{entry.change}]"]
    else:
        texts = [f"{symbol.line}-{symbol.end_line}:{symbol.signature} [{entry.change}]"]

    if entry.was is not None:
        texts.append(f"  was: {entry.was}")
    if entry.callers is not None:
        texts.append(f"  callers: {_callers_text(entry.callers)}")
        texts.extend(f"    {plain([line])}" for line in entry.callers.lines)

    return texts


def _callers_text(callers: Callers) -> str:
    if not callers.hits:
        return "none"

    return f"{callers.hits:,} in {plural(callers.files, 'file')}, {callers.outside:,} not in this change"


def _record(file: FileDiff, entry: Entry) -> dict[str, object]:
    """One symbol or line range as the object --json prints."""
    match entry:
        case LineRange(first=first, last=last):
            return {
                "type": "lines",
                "path": file.path,
                "status": file.status.value,
                "line": first,
                "end_line": last,
                "mark": Change.CHANGED.value,
            }
        case SymbolChange():
            return _symbol_record(file, entry)
        case _:
            assert_never(entry)


def _symbol_record(file: FileDiff, entry: SymbolChange) -> dict[str, object]:
    symbol = entry.symbol
    removed = entry.change == Change.REMOVED
    record: dict[str, object] = {
        "type": "symbol",
        "path": file.path,
        "status": file.status.value,
        "symbol": entry.qualified_name,
        "kind": symbol.kind.value,
        "line": None if removed else symbol.line,
        "end_line": None if removed else symbol.end_line,
        "signature": symbol.signature,
        "was": entry.was,
        "mark": entry.change.value,
        "callers": entry.callers.hits if entry.callers else None,
        "callers_outside": entry.callers.outside if entry.callers else None,
    }
    if entry.callers and entry.callers.lines:
        record["calls"] = [plain([line]) for line in entry.callers.lines]

    return record
