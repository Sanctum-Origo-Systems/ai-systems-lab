"""The blind grading sheet: answers a person grades by hand, with nothing that names the model.

``draw_sheet`` takes open answers from the runs of at least two setups. A setup is one
``model``, ``model_revision``, ``quantization`` and ``sampling``, so its ``dev`` and ``test``
runs belong together. Each setup gets an equal share of ``count``, the first setups in sorted
order one more if it doesn't divide. A question is drawn at most once over the whole sheet, so
the grader never sees two models answer the same question.

The setups draw in sorted order. Each splits its share over ``dev`` and ``test`` in proportion
to the questions it has left there, by largest remainder, and takes at least one from every
split it has any left in. The items are then shuffled and numbered from ``001``, so neither the
number nor the order tells the model or the split.

Two files come out. ``sheet.json`` holds only the item number, the prompt, the rubric and the
answer. ``key.json`` links each item back to its run, case and sample. Both carry ``sheet_id``,
the first 16 hex characters of the SHA-256 of the sheet's items, and reading either checks it.
"""

import hashlib
import json
import random
import reprlib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

from lab_evals.cases import JUDGED, SPLITS, dataset_sha256
from lab_evals.types import Answer, Case, Run, Split

SCHEMA = 1
SHEET_FILE = "sheet.json"
KEY_FILE = "key.json"
SHEET_ID_CHARS = 16

_SHEET_FIELDS = ("schema", "sheet_id", "items")
_SHEET_ITEM_FIELDS = ("item", "prompt", "rubric", "answer")
_KEY_ENTRY_FIELDS = ("run_id", "case_id", "sample")


class SheetError(ValueError):
    """A sheet can't be drawn, or a sheet or key file is invalid. str() is one line."""


@dataclass(frozen=True, kw_only=True)
class SheetItem:
    """One answer to grade, as the grader sees it."""

    item: str
    """``001``, ``002`` and so on, in the sheet's order."""
    prompt: str
    rubric: str
    answer: str


@dataclass(frozen=True, kw_only=True)
class Sheet:
    sheet_id: str
    items: tuple[SheetItem, ...]


@dataclass(frozen=True, kw_only=True)
class KeyEntry:
    """Where one item came from."""

    run_id: str
    case_id: str
    sample: int


@dataclass(frozen=True, kw_only=True)
class Key:
    sheet_id: str
    items: Mapping[str, KeyEntry]
    """By item number, in item order."""


@dataclass(frozen=True, order=True)
class _Setup:
    model: str
    model_revision: str
    quantization: str
    sampling: tuple[tuple[str, str], ...]

    def __str__(self) -> str:
        sampling = ",".join(f"{key}={value}" for key, value in self.sampling)
        return f"{self.model} {self.model_revision} {self.quantization} {sampling}"


def _setup(run: Run) -> _Setup:
    info = run.info
    return _Setup(
        model=info.model,
        model_revision=info.model_revision,
        quantization=info.quantization,
        sampling=tuple(sorted(info.sampling.items())),
    )


def parse_exclude(text: str) -> tuple[str, ...]:
    """The case ids in an exclude file: one per line, without blank lines and ``#`` lines."""
    ids = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            ids.append(stripped)
    return tuple(ids)


def _shares(count: int, setups: int) -> list[int]:
    """Equal shares of ``count``, the first ones one more if it doesn't divide."""
    base, extra = divmod(count, setups)
    return [base + (1 if index < extra else 0) for index in range(setups)]


def _split_quotas(share: int, left: Mapping[Split, int]) -> dict[Split, int]:
    """``share`` over the splits in proportion to ``left``, every split with any left used.

    ``share`` is at most the sum of ``left``, so no quota is above what its split has left.
    """
    total = sum(left.values())
    exact = {split: Fraction(share * left[split], total) for split in SPLITS}
    quotas = {split: int(exact[split]) for split in SPLITS}
    rest = share - sum(quotas.values())
    by_remainder = sorted(SPLITS, key=lambda s: (-(exact[s] - quotas[s]), SPLITS.index(s)))
    for split in by_remainder[:rest]:
        quotas[split] += 1
    for split in SPLITS:
        if left[split] > 0 and quotas[split] == 0:
            donor = max(SPLITS, key=lambda s: (quotas[s], -SPLITS.index(s)))
            if quotas[donor] > 1:
                quotas[donor] -= 1
                quotas[split] += 1
    return quotas


def _check_inputs(
    runs: Sequence[Run], cases_by_split: Mapping[Split, Sequence[Case]], exclude: Collection[str]
) -> dict[str, Case]:
    """Every case by id, after checking the hashes and the excluded ids."""
    for run in runs:
        split = run.info.split
        if split not in cases_by_split:
            raise SheetError(f"run {run.info.run_id} is on split {split}, which has no questions")
        if dataset_sha256(cases_by_split[split]) != run.info.dataset_sha256:
            raise SheetError(
                f"run {run.info.run_id} asked other questions than the case set's {split} "
                f"split: dataset_sha256 {run.info.dataset_sha256[:12]}, not "
                f"{dataset_sha256(cases_by_split[split])[:12]}"
            )
    cases = {case.id: case for split in cases_by_split for case in cases_by_split[split]}
    unknown = sorted(set(exclude) - set(cases))
    if unknown:
        raise SheetError(f"excluded id {unknown[0]} is no question in the case set")
    return cases


def _gradable(answer: Answer) -> bool:
    """Whether answer can be drawn: ``ok``, and not cut off at ``max_tokens``.

    The judge fails the others without asking, so grading them by hand would measure the rule,
    not the judge.
    """
    return answer.status == "ok" and not answer.cut_off


def _candidates(
    runs: Sequence[Run], cases: Mapping[str, Case], exclude: Collection[str]
) -> dict[_Setup, dict[Split, dict[str, list[tuple[str, int]]]]]:
    """For each setup and split, the open questions it can give: case id to (run id, sample)."""
    found: dict[_Setup, dict[Split, dict[str, set[tuple[str, int]]]]] = {}
    for run in runs:
        by_split = found.setdefault(_setup(run), {split: {} for split in SPLITS})
        for answer in run.answers:
            case = cases.get(answer.case_id)
            if case is None or case.split != run.info.split:
                raise SheetError(f"run {run.info.run_id} answers {answer.case_id}, no question")
            if case.category != JUDGED or not _gradable(answer) or case.id in exclude:
                continue
            by_split[case.split].setdefault(case.id, set()).add((run.info.run_id, answer.sample))
    return {
        setup: {
            split: {case_id: sorted(where) for case_id, where in by_case.items()}
            for split, by_case in by_split.items()
        }
        for setup, by_split in found.items()
    }


def _too_few(
    count: int, setups: Sequence[_Setup], shares: Sequence[int], could: Sequence[int]
) -> SheetError:
    parts = ", ".join(
        f"{setup} could give {able} of its {share}"
        for setup, share, able in zip(setups, shares, could, strict=True)
    )
    return SheetError(
        f"can't draw {count} items, each question at most once: {parts}. Ask fewer with "
        "--count, exclude fewer, or add runs"
    )


def _items_json(items: Iterable[SheetItem]) -> list[dict[str, str]]:
    return [{name: getattr(item, name) for name in _SHEET_ITEM_FIELDS} for item in items]


def sheet_id(items: Iterable[SheetItem]) -> str:
    """The first 16 hex characters of the SHA-256 of the items' canonical JSON."""
    canonical = json.dumps(
        _items_json(items), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:SHEET_ID_CHARS]


def draw_sheet(
    runs: Sequence[Run],
    cases_by_split: Mapping[Split, Sequence[Case]],
    *,
    count: int,
    rng: random.Random,
    exclude: Collection[str] = (),
) -> tuple[Sheet, Key]:
    """Draw ``count`` open answers fairly from the runs' setups, blind to which wrote them.

    Only open questions with an ``ok`` answer that wasn't cut off at ``max_tokens`` can be drawn,
    never an id in ``exclude``, and each question at most once. ``cases_by_split`` must hash to
    every run's ``dataset_sha256``. Raises SheetError for fewer than two setups, an unknown
    excluded id, a hash that doesn't match, or a ``count`` the runs can't give. The result
    depends only on the inputs and ``rng``.
    """
    if count < 1:
        raise SheetError(f"count must be at least 1, not {count}")
    cases = _check_inputs(runs, cases_by_split, exclude)
    candidates = _candidates(runs, cases, exclude)
    setups = sorted(candidates)
    if len(setups) < 2:
        named = ", ".join(str(setup) for setup in setups) or "none"
        raise SheetError(f"a sheet needs runs of at least two setups, not {len(setups)}: {named}")
    shares = _shares(count, len(setups))
    could = [sum(len(candidates[setup][split]) for split in SPLITS) for setup in setups]

    taken: set[str] = set()
    drawn: list[tuple[Case, str, int]] = []
    for setup, share in zip(setups, shares, strict=True):
        left = {split: sorted(set(candidates[setup][split]) - taken) for split in SPLITS}
        if sum(len(ids) for ids in left.values()) < share:
            raise _too_few(count, setups, shares, could)
        quotas = _split_quotas(share, {split: len(ids) for split, ids in left.items()})
        for split in SPLITS:
            for case_id in rng.sample(left[split], quotas[split]):
                run_id, sample = rng.choice(candidates[setup][split][case_id])
                taken.add(case_id)
                drawn.append((cases[case_id], run_id, sample))

    rng.shuffle(drawn)
    answers = {
        (run.info.run_id, answer.case_id, answer.sample): answer.text
        for run in runs
        for answer in run.answers
    }
    width = max(3, len(str(len(drawn))))
    items: list[SheetItem] = []
    entries: dict[str, KeyEntry] = {}
    for index, (case, run_id, sample) in enumerate(drawn, start=1):
        number = f"{index:0{width}d}"
        items.append(
            SheetItem(
                item=number,
                prompt=case.prompt,
                rubric=case.expected["rubric"],
                answer=answers[(run_id, case.id, sample)],
            )
        )
        entries[number] = KeyEntry(run_id=run_id, case_id=case.id, sample=sample)
    identity = sheet_id(items)
    return (
        Sheet(sheet_id=identity, items=tuple(items)),
        Key(sheet_id=identity, items=MappingProxyType(entries)),
    )


def sheet_to_json(sheet: Sheet) -> str:
    raw = {"schema": SCHEMA, "sheet_id": sheet.sheet_id, "items": _items_json(sheet.items)}
    return json.dumps(raw, indent=2, ensure_ascii=False) + "\n"


def key_to_json(key: Key) -> str:
    raw = {
        "schema": SCHEMA,
        "sheet_id": key.sheet_id,
        "items": {
            number: {name: getattr(entry, name) for name in _KEY_ENTRY_FIELDS}
            for number, entry in key.items.items()
        },
    }
    return json.dumps(raw, indent=2, ensure_ascii=False) + "\n"


def write_sheet(directory: Path, sheet: Sheet, key: Key) -> tuple[Path, Path]:
    """Write ``sheet.json`` and ``key.json`` into ``directory``. Never replaces a file.

    Raises FileExistsError, and writes nothing, if either file is already there.
    """
    texts = {directory / SHEET_FILE: sheet_to_json(sheet), directory / KEY_FILE: key_to_json(key)}
    for path in texts:
        if path.exists():
            raise FileExistsError(f"{path} already exists")
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    try:
        for path, text in texts.items():
            with path.open("xb") as file:
                written.append(path)
                file.write(text.encode("utf-8"))
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return directory / SHEET_FILE, directory / KEY_FILE


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def _check_fields(raw: Any, names: Sequence[str], where: str) -> None:
    if not isinstance(raw, dict):
        raise SheetError(f"{where} must be an object, not {reprlib.repr(raw)}")
    for name in names:
        if name not in raw:
            raise SheetError(f"{where}: missing field {name}")
    for name in raw:
        if name not in names:
            raise SheetError(f"{where}: unknown field {name}")


def _check_head(raw: Any, where: str) -> None:
    if isinstance(raw, dict) and "schema" in raw:
        schema = raw["schema"]
        if type(schema) is not int or schema != SCHEMA:
            raise SheetError(f"{where}: schema must be {SCHEMA}, not {reprlib.repr(schema)}")
    _check_fields(raw, _SHEET_FIELDS, where)
    if not isinstance(raw["sheet_id"], str):
        raise SheetError(f"{where}: sheet_id must be a string")


def _check_numbers(numbers: Sequence[str], where: str) -> None:
    width = max(3, len(str(len(numbers))))
    wanted = [f"{index:0{width}d}" for index in range(1, len(numbers) + 1)]
    if list(numbers) != wanted:
        raise SheetError(f"{where}: items must be numbered {wanted[:1] or ['001']} on, in order")


def sheet_from_json(text: str, where: str = "sheet") -> Sheet:
    raw = _parse(text, where)
    _check_head(raw, where)
    if not isinstance(raw["items"], list):
        raise SheetError(f"{where}: items must be a list")
    items = []
    for index, item in enumerate(raw["items"]):
        _check_fields(item, _SHEET_ITEM_FIELDS, f"{where}: items[{index}]")
        for name in _SHEET_ITEM_FIELDS:
            if not isinstance(item[name], str):
                raise SheetError(f"{where}: items[{index}].{name} must be a string")
        items.append(SheetItem(**item))
    _check_numbers([item.item for item in items], where)
    if sheet_id(items) != raw["sheet_id"]:
        raise SheetError(
            f"{where}: sheet_id {raw['sheet_id']} doesn't match the items, which hash to "
            f"{sheet_id(items)}: the sheet was changed after it was drawn"
        )
    return Sheet(sheet_id=raw["sheet_id"], items=tuple(items))


def key_from_json(text: str, where: str = "key", *, sheet: Sheet | None = None) -> Key:
    raw = _parse(text, where)
    _check_head(raw, where)
    if not isinstance(raw["items"], dict):
        raise SheetError(f"{where}: items must be an object")
    entries: dict[str, KeyEntry] = {}
    for number, entry in raw["items"].items():
        _check_fields(entry, _KEY_ENTRY_FIELDS, f"{where}: items.{number}")
        if not isinstance(entry["run_id"], str) or not isinstance(entry["case_id"], str):
            raise SheetError(f"{where}: items.{number}: run_id and case_id must be strings")
        if type(entry["sample"]) is not int or entry["sample"] < 0:
            raise SheetError(f"{where}: items.{number}.sample must be an integer from 0")
        entries[number] = KeyEntry(**entry)
    _check_numbers(list(entries), where)
    if len(raw["sheet_id"]) != SHEET_ID_CHARS or raw["sheet_id"].strip("0123456789abcdef"):
        raise SheetError(f"{where}: sheet_id must be {SHEET_ID_CHARS} hex characters")
    if sheet is not None:
        if sheet.sheet_id != raw["sheet_id"]:
            raise SheetError(
                f"{where}: sheet_id {raw['sheet_id']} is not the sheet's {sheet.sheet_id}"
            )
        if [item.item for item in sheet.items] != list(entries):
            raise SheetError(f"{where}: the items aren't the sheet's")
    return Key(sheet_id=raw["sheet_id"], items=MappingProxyType(entries))


def _parse(text: str, where: str) -> Any:
    try:
        return json.loads(text, parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise SheetError(f"{where}: invalid JSON: {exc}") from exc


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SheetError(f"{path}: not UTF-8 text") from exc


def load_sheet(path: Path) -> Sheet:
    """The sheet in ``path``. Raises SheetError if it is invalid or its items were changed."""
    return sheet_from_json(_read_text(path), str(path))


def load_key(path: Path, *, sheet: Sheet | None = None) -> Key:
    """The key in ``path``. With ``sheet``, also checks that the key belongs to it."""
    return key_from_json(_read_text(path), str(path), sheet=sheet)
