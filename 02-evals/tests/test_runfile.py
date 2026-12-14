"""The run file: what is written can be read back, and a wrong file is refused with its reason."""

import json
import re
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
from lab_evals import runfile
from lab_evals.runfile import FileSink, RunFileError, load_run, run_from_json, run_to_json
from lab_evals.types import Answer, Run, RunInfo, Score

RUN_ID = "20260102T030405Z-baseline"
INFO = RunInfo(
    run_id=RUN_ID,
    started_at="2026-01-02T03:04:05Z",
    split="dev",
    dataset_sha256="0" * 64,
    model="example/tiny",
    model_revision="abc123",
    quantization="none",
    engine="fake",
    engine_version="1.0",
    sampling={"temperature": "0"},
    samples=2,
    commit="def456",
    settings={"note": "größer"},
)
KITE = Answer(
    case_id="extract-001",
    sample=0,
    status="ok",
    text="Der Drachen ist rot 🪁\n",
    output_tokens=7,
    finish_reason="stop",
)
EMPTY = Answer(case_id="extract-001", sample=1, status="ok", text="", output_tokens=0)
FAILED = Answer(case_id="math-001", sample=0, status="503", text="", output_tokens=0)
KITE_SCORE = Score(
    case_id="extract-001", sample=0, scorer="json_match@1", passed=True, reason="equal"
)
EMPTY_SCORE = Score(
    case_id="extract-001", sample=1, scorer="json_match@1", passed=False, reason="empty"
)
UNSCORED = Run(info=INFO, answers=(KITE, EMPTY, FAILED), scores=())
SCORED = replace(UNSCORED, scores=(KITE_SCORE, EMPTY_SCORE))

KITE_JSON = """{
  "schema": 1,
  "info": {
    "run_id": "20260102T030405Z-baseline",
    "started_at": "2026-01-02T03:04:05Z",
    "split": "dev",
    "dataset_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
    "model": "example/tiny",
    "model_revision": "abc123",
    "quantization": "none",
    "engine": "fake",
    "engine_version": "1.0",
    "sampling": {
      "temperature": "0"
    },
    "samples": 2,
    "commit": "def456",
    "settings": {
      "note": "größer"
    }
  },
  "answers": [
    {
      "case_id": "extract-001",
      "sample": 0,
      "status": "ok",
      "text": "Der Drachen ist rot 🪁\\n",
      "output_tokens": 7,
      "finish_reason": "stop"
    }
  ],
  "scores": [
    {
      "case_id": "extract-001",
      "sample": 0,
      "scorer": "json_match@1",
      "passed": true,
      "reason": "equal"
    }
  ]
}
"""


def document() -> dict:
    """A valid document to break: answers[0] and [1] are scored, answers[2] failed."""
    return json.loads(run_to_json(SCORED))


def refused(raw: object) -> str:
    """The reason run_from_json gives for refusing a document."""
    with pytest.raises(RunFileError) as error:
        run_from_json(json.dumps(raw))
    return str(error.value)


# Writing and reading


def test_the_document_is_exactly_this():
    assert run_to_json(Run(info=INFO, answers=(KITE,), scores=(KITE_SCORE,))) == KITE_JSON


@pytest.mark.parametrize("run", [UNSCORED, SCORED])
def test_a_run_comes_back_equal_and_is_written_the_same_twice(run):
    text = run_to_json(run)
    assert run_from_json(text) == run
    assert run_to_json(run) == text
    assert run_to_json(run_from_json(text)) == text


def test_equal_runs_give_the_same_text_whatever_order_they_were_built_in():
    info = replace(INFO, settings={"a": "1", "b": "2"}, sampling={"c": "3", "d": "4"})
    shuffled_info = replace(
        info,
        settings=MappingProxyType({"b": "2", "a": "1"}),
        sampling=MappingProxyType({"d": "4", "c": "3"}),
    )
    in_order = replace(SCORED, info=info)
    shuffled = Run(
        info=shuffled_info,
        answers=(FAILED, EMPTY, KITE),
        scores=(EMPTY_SCORE, KITE_SCORE),
    )
    assert run_to_json(shuffled) == run_to_json(in_order)


def test_samples_are_sorted_as_numbers():
    answers = tuple(replace(EMPTY, sample=sample) for sample in (10, 9))
    text = run_to_json(Run(info=INFO, answers=answers, scores=()))
    assert [answer["sample"] for answer in json.loads(text)["answers"]] == [9, 10]


def test_an_unsorted_file_is_read_in_order():
    raw = document()
    raw["answers"].reverse()
    raw["scores"].reverse()
    assert run_from_json(json.dumps(raw)) == SCORED


# What reading refuses


@pytest.mark.parametrize("schema", [0, 2, 1.0, True, "1", None])
def test_another_schema_is_refused(schema):
    assert "schema must be 1" in refused(document() | {"schema": schema})


def test_another_schema_is_named_before_its_unknown_fields():
    assert "schema must be 1, not 2" in refused({"schema": 2, "new": []})


@pytest.mark.parametrize("name", ["schema", "info", "answers", "scores"])
def test_a_missing_top_level_field_is_refused(name):
    raw = document()
    del raw[name]
    assert refused(raw) == f"run file: missing field {name}"


@pytest.mark.parametrize(
    ("path", "name"),
    [
        *((("info",), name) for name in document()["info"]),
        *((("answers", 1), name) for name in document()["answers"][1]),
        *((("scores", 1), name) for name in document()["scores"][1]),
    ],
)
def test_a_missing_field_is_refused(path, name):
    raw = document()
    item = raw[path[0]] if len(path) == 1 else raw[path[0]][path[1]]
    del item[name]
    where = "info" if path == ("info",) else f"{path[0]}[1]"
    assert refused(raw) == f"{where}: missing field {name}"


def test_an_unknown_field_is_refused():
    assert refused(document() | {"host": "x"}) == "run file: unknown field host"
    for where, item in (("info", "info"), ("answers[0]", "answers"), ("scores[0]", "scores")):
        raw = document()
        target = raw[item] if item == "info" else raw[item][0]
        target["host"] = "x"
        assert refused(raw) == f"{where}: unknown field host"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("run_id", 1),
        ("model", None),
        ("samples", True),
        ("samples", 1.0),
        ("samples", "1"),
        ("sampling", []),
        ("sampling", {"temperature": 0}),
        ("settings", None),
        ("split", 1),
    ],
)
def test_a_wrong_type_in_info_is_refused(name, value):
    raw = document()
    raw["info"][name] = value
    assert refused(raw).startswith(f"info.{name} must be ")


@pytest.mark.parametrize(
    ("items", "name", "value"),
    [
        ("answers", "case_id", 1),
        ("answers", "sample", True),
        ("answers", "sample", False),
        ("answers", "status", 503),
        ("answers", "text", None),
        ("answers", "output_tokens", True),
        ("answers", "output_tokens", 7.0),
        ("answers", "finish_reason", 1),
        ("scores", "sample", "0"),
        ("scores", "scorer", None),
        ("scores", "passed", 1),
        ("scores", "passed", 0),
        ("scores", "passed", "true"),
        ("scores", "reason", None),
    ],
)
def test_a_wrong_type_in_an_answer_or_a_score_is_refused(items, name, value):
    raw = document()
    raw[items][0][name] = value
    assert refused(raw).startswith(f"{items}[0].{name} must be ")


@pytest.mark.parametrize("name", ["info", "answers", "scores"])
def test_a_wrong_container_is_refused(name):
    assert refused(document() | {name: "x"}).startswith(f"{name} must be ")


@pytest.mark.parametrize("name", ["answers", "scores"])
def test_an_item_that_is_not_an_object_is_refused(name):
    assert refused(document() | {name: [1]}) == f"{name}[0] must be an object, not 1"


def test_a_document_that_is_not_an_object_is_refused():
    assert refused([]) == "run file must be an object, not []"


def test_an_unknown_status_is_refused():
    raw = document()
    raw["answers"][2]["status"] = "500"
    assert refused(raw) == "answers[2].status must be one of ok, 429, 503, 504, error, not '500'"


def test_an_unknown_split_is_refused():
    raw = document()
    raw["info"]["split"] = "train"
    assert refused(raw) == "info.split must be one of dev, test, not 'train'"


def test_two_answers_for_the_same_sample_are_refused():
    raw = document()
    raw["answers"].append(raw["answers"][1] | {"text": "red"})
    assert refused(raw) == "answers: case extract-001 sample 1 appears twice"


def test_two_scores_for_the_same_sample_are_refused_even_from_two_scorers():
    raw = document()
    raw["scores"].append(raw["scores"][1] | {"scorer": "other@1"})
    assert refused(raw) == "scores: case extract-001 sample 1 appears twice"


@pytest.mark.parametrize(("case_id", "sample"), [("extract-001", 2), ("format-001", 0)])
def test_a_score_without_an_answer_is_refused(case_id, sample):
    raw = document()
    raw["scores"][0] |= {"case_id": case_id, "sample": sample}
    assert refused(raw) == f"scores: case {case_id} sample {sample} has no answer"


@pytest.mark.parametrize("status", ["429", "503", "504", "error"])
def test_a_failed_answer_with_text_is_refused(status):
    raw = document()
    raw["answers"][2] |= {"status": status, "text": "half an ans"}
    reason = refused(raw)
    assert "case math-001 sample 0" in reason
    assert "text must be empty" in reason


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_nan_and_infinity_are_refused(constant):
    text = run_to_json(SCORED)
    with pytest.raises(RunFileError, match=r"answers\[0\]\.output_tokens must be an integer"):
        run_from_json(text.replace('"output_tokens": 7', f'"output_tokens": {constant}'))
    with pytest.raises(RunFileError, match=r"info\.sampling must be"):
        run_from_json(text.replace('"temperature": "0"', f'"temperature": {constant}'))


@pytest.mark.parametrize("text", ["", "{", run_to_json(SCORED) + "{}", "[" * 200_000])
def test_invalid_json_is_refused(text):
    with pytest.raises(RunFileError, match="invalid JSON"):
        run_from_json(text)


def test_a_file_that_is_not_utf8_is_refused(tmp_path):
    path = tmp_path / "run.json"
    path.write_bytes(run_to_json(SCORED).encode("latin-1", errors="replace"))
    with pytest.raises(RunFileError, match="not UTF-8"):
        load_run(path)


# run_id becomes a file name

BAD_RUN_IDS = [
    "",
    "baseline",
    "20260102T030405Z",
    "20260102T030405Z-",
    "20260102T030405-baseline",
    "2026-01-02T03:04:05Z-baseline",
    "20260102T030405Z-Baseline",
    "20260102T030405Z-.hidden",
    "20260102T030405Z-a/b",
    "../20260102T030405Z-baseline",
    "20260102T030405Z-baseline\n",
    "20260102T030405Z-" + "a" * 65,
    "٢٠٢٦٠١٠٢T030405Z-baseline",
]


@pytest.mark.parametrize("run_id", BAD_RUN_IDS)
def test_a_bad_run_id_is_refused_when_reading(run_id):
    raw = document()
    raw["info"]["run_id"] = run_id
    assert refused(raw).startswith("info.run_id must match ")


@pytest.mark.parametrize("run_id", BAD_RUN_IDS)
def test_a_bad_run_id_is_refused_when_writing_and_nothing_is_written(tmp_path, run_id):
    directory = tmp_path / "runs"
    run = replace(SCORED, info=replace(INFO, run_id=run_id))
    with pytest.raises(ValueError, match=r"info\.run_id must match "):
        run_to_json(run)
    with pytest.raises(ValueError, match=r"info\.run_id must match "):
        FileSink(directory).write(run)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", ["a", "0", "a.b_c-d", "a" * 64])
def test_a_good_run_id_is_accepted(tmp_path, name):
    run = replace(SCORED, info=replace(INFO, run_id=f"20260102T030405Z-{name}"))
    FileSink(tmp_path).write(run)
    assert load_run(tmp_path / f"20260102T030405Z-{name}.json") == run


@pytest.mark.parametrize(
    ("run", "reason"),
    [
        (replace(SCORED, answers=(KITE, KITE)), "case extract-001 sample 0 appears twice"),
        (replace(SCORED, answers=(KITE,)), "case extract-001 sample 1 has no answer"),
        (replace(UNSCORED, answers=(replace(FAILED, text="x"),)), "text must be empty"),
        (replace(UNSCORED, answers=(replace(KITE, sample=True),)), "sample must be an integer"),
    ],
)
def test_a_run_that_could_not_be_read_back_is_not_written(tmp_path, run, reason):
    with pytest.raises(RunFileError, match=re.escape(reason)):
        FileSink(tmp_path).write(run)
    assert list(tmp_path.iterdir()) == []


# FileSink


def test_the_sink_creates_its_directory_and_writes_only_the_run_file(tmp_path):
    directory = tmp_path / "results" / "runs"
    FileSink(directory).write(UNSCORED)

    path = directory / f"{RUN_ID}.json"
    assert list(directory.iterdir()) == [path]
    assert path.read_bytes() == run_to_json(UNSCORED).encode("utf-8")
    assert load_run(path) == UNSCORED


def test_writing_the_same_run_twice_gives_the_same_bytes(tmp_path):
    path = tmp_path / f"{RUN_ID}.json"
    FileSink(tmp_path).write(UNSCORED)
    first = path.read_bytes()
    FileSink(tmp_path).write(UNSCORED)
    assert path.read_bytes() == first


def test_scores_can_be_added_to_a_saved_run(tmp_path):
    path = tmp_path / f"{RUN_ID}.json"
    sink = FileSink(tmp_path)
    sink.write(UNSCORED)
    # The answers in another order are still the same answers.
    sink.write(replace(load_run(path), answers=(FAILED, KITE, EMPTY), scores=SCORED.scores))
    assert load_run(path) == SCORED
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "changed",
    [
        replace(SCORED, answers=(replace(KITE, text="red"), EMPTY, FAILED)),
        replace(SCORED, answers=(KITE, EMPTY)),
        replace(SCORED, info=replace(INFO, commit="fff999")),
    ],
)
def test_a_saved_run_with_other_answers_or_info_is_left_alone(tmp_path, changed):
    path = tmp_path / f"{RUN_ID}.json"
    sink = FileSink(tmp_path)
    sink.write(UNSCORED)
    before = path.read_bytes()

    with pytest.raises(FileExistsError, match=RUN_ID):
        sink.write(changed)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("content", [b"", b"not a run", b"\xff"])
def test_an_existing_file_that_is_not_a_run_is_left_alone(tmp_path, content):
    path = tmp_path / f"{RUN_ID}.json"
    path.write_bytes(content)
    with pytest.raises(FileExistsError, match=RUN_ID):
        FileSink(tmp_path).write(UNSCORED)
    assert path.read_bytes() == content


def test_a_failure_while_writing_leaves_the_old_file_complete(tmp_path, monkeypatch):
    path = tmp_path / f"{RUN_ID}.json"
    FileSink(tmp_path).write(UNSCORED)
    before = path.read_bytes()

    def disk_full(self: Path, data: bytes) -> int:
        with self.open("wb") as file:
            file.write(data[: len(data) // 2])
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", disk_full)
    with pytest.raises(OSError, match="disk full"):
        FileSink(tmp_path).write(SCORED)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_a_failure_while_replacing_leaves_the_old_file_complete(tmp_path, monkeypatch):
    path = tmp_path / f"{RUN_ID}.json"
    FileSink(tmp_path).write(UNSCORED)
    before = path.read_bytes()
    replaced = []

    def fail(source: Path, target: Path) -> None:
        replaced.append((Path(source).parent, Path(target)))
        raise OSError("no")

    monkeypatch.setattr(runfile.os, "replace", fail)
    with pytest.raises(OSError, match="no"):
        FileSink(tmp_path).write(SCORED)
    assert replaced == [(tmp_path, path)]
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
