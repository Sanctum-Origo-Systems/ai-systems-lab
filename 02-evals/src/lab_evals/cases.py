"""The test questions: ``<root>/<split>/*.jsonl``, one JSON object per line.

``dev`` is for tuning prompts and judge rules, ``test`` only for decisions. The split comes
from the directory, never from a field. Loading is strict and collects every problem before it
raises, so one run of ``check-cases`` lists all of them. A problem names the file, the line and
the id, and never quotes the prompt.

``dataset_sha256`` lets two runs prove they asked the same questions: it depends on every field
of every case, and on nothing else, so file names, line order and key order don't change it.
"""

import hashlib
import json
import math
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, get_args

from lab_evals.noise import SUFFIX, twin_problems
from lab_evals.types import JUDGE, Case, Category, Scorer, Split

CATEGORIES: tuple[Category, ...] = get_args(Category)
SPLITS: tuple[Split, ...] = get_args(Split)
JUDGED: Category = "open"
"""The one category the judge grades, and the judge grades no other."""

MAX_TOKENS = 4096
"""The largest ``max_tokens`` stage 01's ``/v1/generate`` accepts. The smallest is 1."""

COMPOSITION: Mapping[Split, Mapping[Category, int]] = MappingProxyType(
    {
        "test": MappingProxyType(
            {
                "extract": 80,
                "math": 80,
                "format": 60,
                "grounded": 50,
                "unanswerable": 30,
                "open": 100,
            }
        ),
        "dev": MappingProxyType(
            {"extract": 20, "math": 20, "format": 15, "grounded": 12, "unanswerable": 8, "open": 25}
        ),
    }
)
"""How many questions of each category a complete split has."""

CASES_ROOT = Path(__file__).resolve().parents[2] / "cases"
"""This workstream's own questions: ``02-evals/cases``."""

_FIELDS = tuple(field.name for field in fields(Case) if field.name != "split")
_OPTIONAL = {"must_pass", "twin"}
_ID = re.compile(r"(?P<category>[a-z]+)-(?P<split>[a-z]+)-[0-9]{3}(?P<noisy>" + SUFFIX + ")?")


@dataclass(frozen=True, kw_only=True)
class Problem:
    """One thing wrong with the questions, and where it is."""

    file: str
    """The file's path below the root, for example ``dev/extract.jsonl``."""
    line: int
    """The line's position in the file, from 1."""
    case_id: str | None
    """The id on that line, if it has one."""
    message: str

    def __str__(self) -> str:
        where = f"{self.file} line {self.line}"
        if self.case_id is not None:
            where += f" ({self.case_id})"
        return f"{where}: {self.message}"


class CaseError(ValueError):
    """The questions have problems. ``problems`` lists all of them."""

    def __init__(self, problems: Iterable[Problem]) -> None:
        self.problems = tuple(problems)
        super().__init__(
            f"{len(self.problems)} problem(s) with the questions:\n"
            + "\n".join(f"  {problem}" for problem in self.problems)
        )


@dataclass(frozen=True)
class _Line:
    file: str
    line: int
    case_id: str | None

    def problem(self, message: str) -> Problem:
        return Problem(file=self.file, line=self.line, case_id=self.case_id, message=message)

    def __str__(self) -> str:
        where = f"{self.file} line {self.line}"
        return where if self.case_id is None else f"{self.case_id} ({where})"


@dataclass
class _Split:
    cases: list[tuple[Case, _Line]]
    problems: list[Problem]
    prompts: list[tuple[str, _Line]]
    """The normal form of every prompt that is a string, also on lines with other problems."""


class _BadJSON(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = Counter(key for key, _ in pairs)
    twice = sorted(key for key, count in keys.items() if count > 1)
    if twice:
        raise _BadJSON(f"duplicate key {json.dumps(twice[0])} in one object")
    return dict(pairs)


def _no_constant(name: str) -> Any:
    raise _BadJSON(f"{name} is not allowed")


def _finite_float(text: str) -> float:
    # json turns a literal too big for a float, such as 1e400, into inf without asking
    # parse_constant, and inf can't be hashed or written back.
    value = float(text)
    if not math.isfinite(value):
        raise _BadJSON("a number too large for a float is not allowed")
    return value


def _parse(text: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_no_constant,
            parse_float=_finite_float,
        )
    except _BadJSON:
        raise
    except json.JSONDecodeError as exc:
        # Only the position: the message must not quote the prompt.
        raise _BadJSON(f"invalid JSON: {exc.msg} at column {exc.colno}") from exc
    except (ValueError, RecursionError) as exc:
        raise _BadJSON(f"invalid JSON: {type(exc).__name__}") from exc


def prompt_key(prompt: str) -> str:
    """What two prompts must not share: Unicode NFC, lower case, whitespace collapsed."""
    return " ".join(unicodedata.normalize("NFC", prompt).lower().split())


def _is_int(value: Any) -> bool:
    return type(value) is int  # isinstance accepts True


_TYPES: dict[str, tuple[str, Any]] = {
    "id": ("a string", lambda value: isinstance(value, str)),
    "category": (f"one of {', '.join(CATEGORIES)}", lambda value: value in CATEGORIES),
    "prompt": ("a string", lambda value: isinstance(value, str)),
    "max_tokens": ("an integer", _is_int),
    "scorer": ("a string", lambda value: isinstance(value, str)),
    "expected": ("an object", lambda value: isinstance(value, dict)),
    "must_pass": ("true or false", lambda value: isinstance(value, bool)),
    "twin": ("a string", lambda value: isinstance(value, str)),
}


def _check_line(
    raw: dict[str, Any], split: Split, where: _Line, scorers: Mapping[str, Scorer]
) -> list[str]:
    """What is wrong with one decoded line. Rules whose fields are wrong are not checked."""
    wrong: list[str] = []
    for name in raw:
        if name not in _FIELDS:
            wrong.append(f"unknown field {json.dumps(name)}")
    for name in _FIELDS:
        if name not in raw and name not in _OPTIONAL:
            wrong.append(f"missing field {name}")
    ok: dict[str, Any] = {}
    for name, (wanted, accepts) in _TYPES.items():
        if name not in raw:
            continue
        if accepts(raw[name]):
            ok[name] = raw[name]
        else:
            wrong.append(f"{name} must be {wanted}")

    if "id" in ok:
        match = _ID.fullmatch(ok["id"])
        if match is None:
            wrong.append(f"id must be <category>-<split>-<three digits>, then {SUFFIX} for a twin")
        else:
            clean_id = ok["id"].removesuffix(SUFFIX)
            if match["noisy"] and "twin" in ok and ok["twin"] != clean_id:
                wrong.append(f"twin must be {clean_id}, the id without {SUFFIX}")
            elif match["noisy"] and "twin" in raw and "twin" not in ok:
                pass  # its type is already wrong
            elif match["noisy"] and "twin" not in raw:
                wrong.append(f"a noisy twin needs twin {json.dumps(clean_id)}")
            elif not match["noisy"] and "twin" in raw:
                wrong.append(f"only a noisy twin, with an id ending in {SUFFIX}, has twin")

            if "category" in ok and match["category"] != ok["category"]:
                wrong.append(f"id names category {match['category']}, not {ok['category']}")
            if match["split"] != split:
                wrong.append(f"id names split {match['split']}, but the file is in {split}")
    if "prompt" in ok and not ok["prompt"].strip():
        wrong.append("prompt is blank")
    if "max_tokens" in ok and not 1 <= ok["max_tokens"] <= MAX_TOKENS:
        wrong.append(f"max_tokens must be 1 to {MAX_TOKENS}, not {ok['max_tokens']}")

    if "scorer" in ok:
        scorer = ok["scorer"]
        if "category" in ok:
            if ok["category"] == JUDGED and scorer != JUDGE:
                wrong.append(f"category {JUDGED} must use scorer {JUDGE}")
            elif ok["category"] != JUDGED and scorer == JUDGE:
                wrong.append(f"only category {JUDGED} uses scorer {JUDGE}")
        if scorer == JUDGE:
            if "expected" in ok:
                rubric = ok["expected"].get("rubric")
                if (
                    set(ok["expected"]) != {"rubric"}
                    or not isinstance(rubric, str)
                    or not rubric.strip()
                ):
                    wrong.append(f'scorer {JUDGE} needs expected {{"rubric": "<not blank>"}}')
        elif scorer not in scorers:
            wrong.append(f"unknown scorer {json.dumps(scorer)}")
        elif "expected" in ok:
            reason = scorers[scorer].check_expected(ok["expected"])
            if reason is not None:
                wrong.append(f"expected doesn't suit scorer {scorer}: {reason}")
    return wrong


def _read_file(path: Path, file: str, split: Split, scorers: Mapping[str, Scorer], into: _Split):
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        line = data[: exc.start].count(b"\n") + 1
        into.problems.append(Problem(file=file, line=line, case_id=None, message="not UTF-8"))
        return
    # Only "\n" ends a line. str.splitlines() also splits at U+2028, U+2029 and U+0085, which
    # json.dumps writes unescaped inside a string, so a prompt holding one would break in two.
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()  # after the final newline
    for number, line in enumerate(lines, start=1):
        where = _Line(file, number, None)
        if not line.strip():
            into.problems.append(where.problem("empty line"))
            continue
        try:
            raw = _parse(line)
        except _BadJSON as exc:
            into.problems.append(where.problem(str(exc)))
            continue
        if not isinstance(raw, dict):
            into.problems.append(where.problem("must be a JSON object"))
            continue
        if isinstance(raw.get("id"), str):
            where = _Line(file, number, raw["id"])
        if isinstance(raw.get("prompt"), str):
            into.prompts.append((prompt_key(raw["prompt"]), where))
        wrong = _check_line(raw, split, where, scorers)
        into.problems.extend(where.problem(message) for message in wrong)
        if not wrong:
            into.cases.append((Case(split=split, **raw), where))


def _read_split(root: Path, split: Split, scorers: Mapping[str, Scorer]) -> _Split:
    """Every line of ``<root>/<split>/*.jsonl``, by file name. A missing directory is empty."""
    found = _Split(cases=[], problems=[], prompts=[])
    directory = root / split
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.jsonl")):
        if path.is_file():
            _read_file(path, f"{split}/{path.name}", split, scorers, found)

    first_id: dict[str, _Line] = {}
    for case, where in found.cases:
        if case.id in first_id:
            found.problems.append(where.problem(f"id also on {first_id[case.id]}"))
        else:
            first_id[case.id] = where
    by_id = {case.id: (case, where) for case, where in found.cases}
    for case, where in found.cases:
        if case.twin is None:
            continue
        clean = by_id.get(case.twin)
        if clean is None:
            found.problems.append(where.problem(f"twin {case.twin} isn't in this split"))
            continue
        found.problems.extend(where.problem(message) for message in twin_problems(clean[0], case))
    first_prompt: dict[str, _Line] = {}
    for key, where in found.prompts:
        if key in first_prompt:
            found.problems.append(where.problem(f"same prompt as {first_prompt[key]}"))
        else:
            first_prompt[key] = where
    return found


def load_cases(root: Path, split: Split, scorers: Mapping[str, Scorer]) -> tuple[Case, ...]:
    """The questions of one split, sorted by id. ``scorers`` is what ``load_scorers()`` returns.

    The other split is read too, for its prompts only: a prompt in both splits is a problem of
    either. Raises CaseError with every problem of this split, and FileNotFoundError if ``root``
    is not a directory.
    """
    if split not in SPLITS:
        raise ValueError(f"split must be one of {', '.join(SPLITS)}, not {split!r}")
    if not root.is_dir():
        raise FileNotFoundError(f"{root} is not a directory")
    found = _read_split(root, split, scorers)
    problems = found.problems
    for other in SPLITS:
        if other == split:
            continue
        theirs: dict[str, _Line] = {}
        for key, where in _read_split(root, other, scorers).prompts:
            theirs.setdefault(key, where)
        for key, where in found.prompts:
            if key in theirs:
                problems.append(where.problem(f"same prompt as {other} case {theirs[key]}"))
    if problems:
        raise CaseError(problems)
    return tuple(case for case, _ in sorted(found.cases, key=lambda item: item[0].id))


def load_file(path: Path, split: Split, scorers: Mapping[str, Scorer]) -> tuple[Case, ...]:
    """The questions of one file on their own, sorted by id, for a split named by the caller.

    Checks each line as ``load_cases`` does, but nothing across files: no twins, repeats or the
    other split. Raises CaseError with every problem of the file.
    """
    found = _Split(cases=[], problems=[], prompts=[])
    _read_file(path, f"{split}/{path.name}", split, scorers, found)
    if found.problems:
        raise CaseError(found.problems)
    return tuple(case for case, _ in sorted(found.cases, key=lambda item: item[0].id))


def _plain(value: Any) -> Any:
    """``value`` as what ``json`` writes: any mapping becomes a dict, any tuple a list."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def _encode(case: Case, *, with_split: bool) -> dict[str, Any]:
    """The case as JSON. ``twin`` only on a noisy twin, so a clean question reads and hashes
    as it did before twins existed."""
    return {
        field.name: _plain(getattr(case, field.name))
        for field in fields(case)
        if (with_split or field.name != "split")
        and not (field.name == "twin" and case.twin is None)
    }


def dataset_sha256(cases: Iterable[Case]) -> str:
    """SHA-256 of the cases' canonical JSON: sorted by id, keys sorted, every field included."""
    ordered = sorted(cases, key=lambda case: case.id)
    canonical = json.dumps(
        [_encode(case, with_split=True) for case in ordered],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_cases(path: Path, cases: Iterable[Case]) -> None:
    """Write ``cases`` as one ``.jsonl`` file that ``load_cases`` reads back, sorted by id.

    The file's directory decides the split when it is read, so the cases must share one split.
    Raises ValueError for mixed splits, a repeated id, or a value JSON can't hold, and then
    leaves any existing file alone. The file is replaced in one step.
    """
    ordered = sorted(cases, key=lambda case: case.id)
    splits = {case.split for case in ordered}
    if len(splits) > 1:
        raise ValueError(f"one file holds one split, not {', '.join(sorted(splits))}")
    ids = Counter(case.id for case in ordered)
    twice = sorted(case_id for case_id, count in ids.items() if count > 1)
    if twice:
        raise ValueError(f"id {twice[0]} appears more than once")
    text = "".join(
        json.dumps(_encode(case, with_split=False), ensure_ascii=False, allow_nan=False) + "\n"
        for case in ordered
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.tmp")
    try:
        partial.write_bytes(text.encode("utf-8"))
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def count_by_category(cases: Iterable[Case], *, noisy: bool | None = None) -> dict[Category, int]:
    """How many of ``cases`` each category has, zero included, in the order of ``Category``.

    ``noisy`` True counts only noisy twins, False only clean questions, None both.
    """
    counts = Counter(case.category for case in cases if noisy is None or case.noisy == noisy)
    return {category: counts[category] for category in CATEGORIES}
