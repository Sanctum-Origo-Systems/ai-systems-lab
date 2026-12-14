"""The run file: one JSON document with a run's info, answers and scores.

The document is ``{"schema": 1, "info": ..., "answers": [...], "scores": [...]}``. Run files
are committed, so equal runs give identical bytes: fields are in the order of the dataclasses,
answers and scores are sorted by ``(case_id, sample)``, and ``sampling`` and ``settings`` by key.

Reading is strict, and writing applies the same checks, so a file that was written can always
be read. Every field is required, also the ones that have a default in ``types``.
"""

import json
import os
import re
import reprlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import fields
from pathlib import Path
from typing import Any, get_args, get_type_hints

from lab_evals.types import Answer, AnswerStatus, Run, RunInfo, Score, Split

SCHEMA = 1
RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9][a-z0-9._-]{0,63}")


class RunFileError(ValueError):
    """Not a valid run file. str() names the field or the case, without the path."""


def _is_text_map(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


# What a field of each type accepts. No type accepts a float, so NaN and Infinity, which
# json.loads lets through, are rejected with the name of their field.
_CHECKS: dict[Any, tuple[str, Callable[[Any], bool]]] = {
    str: ("a string", lambda value: isinstance(value, str)),
    str | None: ("a string or null", lambda value: value is None or isinstance(value, str)),
    int: ("an integer", lambda value: type(value) is int),  # isinstance accepts True
    bool: ("true or false", lambda value: isinstance(value, bool)),
    Mapping[str, str]: ("an object of strings", _is_text_map),
} | {
    choice: (f"one of {', '.join(get_args(choice))}", lambda value, c=choice: value in get_args(c))
    for choice in (Split, AnswerStatus)
}


def _check_fields(raw: Any, names: Iterable[str], where: str) -> None:
    if not isinstance(raw, dict):
        raise RunFileError(f"{where} must be an object, not {reprlib.repr(raw)}")
    names = list(names)
    for name in names:
        if name not in raw:
            raise RunFileError(f"{where}: missing field {name}")
    for name in raw:
        if name not in names:
            raise RunFileError(f"{where}: unknown field {name}")


def _decode[T](cls: type[T], raw: Any, where: str) -> T:
    hints = get_type_hints(cls)
    _check_fields(raw, hints, where)
    for name, hint in hints.items():
        wanted, accepts = _CHECKS[hint]
        if not accepts(raw[name]):
            raise RunFileError(f"{where}.{name} must be {wanted}, not {reprlib.repr(raw[name])}")
    return cls(**raw)


def _decode_samples[T: (Answer, Score)](
    cls: type[T], raw: Any, where: str
) -> dict[tuple[str, int], T]:
    """The answers or the scores by ``(case_id, sample)``, in that order."""
    if not isinstance(raw, list):
        raise RunFileError(f"{where} must be a list, not {reprlib.repr(raw)}")
    found: dict[tuple[str, int], T] = {}
    for index, item in enumerate(raw):
        decoded = _decode(cls, item, f"{where}[{index}]")
        key = (decoded.case_id, decoded.sample)
        if key in found:
            raise RunFileError(f"{where}: case {key[0]} sample {key[1]} appears twice")
        found[key] = decoded
    return dict(sorted(found.items()))


def _decode_run(raw: Any) -> Run:
    # The schema first: the fields of another schema are not ours to judge.
    if isinstance(raw, dict) and "schema" in raw:
        schema = raw["schema"]
        if type(schema) is not int or schema != SCHEMA:
            raise RunFileError(f"schema must be {SCHEMA}, not {reprlib.repr(schema)}")
    _check_fields(raw, ("schema", "info", "answers", "scores"), "run file")

    info = _decode(RunInfo, raw["info"], "info")
    if RUN_ID.fullmatch(info.run_id) is None:
        raise RunFileError(
            f"info.run_id must match {RUN_ID.pattern}, not {reprlib.repr(info.run_id)}"
        )
    answers = _decode_samples(Answer, raw["answers"], "answers")
    for answer in answers.values():
        if answer.status != "ok" and answer.text:
            raise RunFileError(
                f"answers: case {answer.case_id} sample {answer.sample} has status "
                f"{answer.status}, so its text must be empty"
            )
    scores = _decode_samples(Score, raw["scores"], "scores")
    for case_id, sample in scores:
        if (case_id, sample) not in answers:
            raise RunFileError(f"scores: case {case_id} sample {sample} has no answer")
    return Run(info=info, answers=tuple(answers.values()), scores=tuple(scores.values()))


def _encode(item: RunInfo | Answer | Score) -> dict[str, Any]:
    raw = {field.name: getattr(item, field.name) for field in fields(item)}
    return {
        name: dict(sorted(value.items())) if isinstance(value, Mapping) else value
        for name, value in raw.items()
    }


def _encode_run(run: Run) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "info": _encode(run.info),
        "answers": [_encode(answer) for answer in run.answers],
        "scores": [_encode(score) for score in run.scores],
    }


def run_to_json(run: Run) -> str:
    """The run file for ``run``. Raises RunFileError for a run that couldn't be read back."""
    checked = _decode_run(_encode_run(run))
    return json.dumps(_encode_run(checked), indent=2, ensure_ascii=False) + "\n"


def run_from_json(text: str) -> Run:
    """The run in a run file, with answers and scores sorted by ``(case_id, sample)``."""
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise RunFileError(f"invalid JSON: {exc}") from exc
    return _decode_run(raw)


def load_run(path: Path) -> Run:
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RunFileError(f"not UTF-8 text: {exc.reason}") from exc
    return run_from_json(text)


class FileSink:
    """A RunSink that writes ``<directory>/<run_id>.json``.

    Writing a run again adds or replaces its scores. The info and the answers of a saved run
    never change: that raises FileExistsError and leaves the file alone.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def write(self, run: Run) -> None:
        text = run_to_json(run)
        path = self._directory / f"{run.info.run_id}.json"
        if path.exists():
            _check_only_scores_differ(path, run_from_json(text))
        self._directory.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f"{path.name}.tmp")
        try:
            partial.write_bytes(text.encode("utf-8"))
            os.replace(partial, path)
        finally:
            partial.unlink(missing_ok=True)


def _check_only_scores_differ(path: Path, new: Run) -> None:
    try:
        old = load_run(path)
    except RunFileError as exc:
        raise FileExistsError(f"{path} exists and is not a valid run file: {exc}") from exc
    if (old.info, old.answers) != (new.info, new.answers):
        raise FileExistsError(f"{path} exists with another info or other answers")
