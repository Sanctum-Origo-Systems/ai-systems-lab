"""``report``: run files in, one Markdown report out, one column per run.

The runs and the questions are made by hand and written to a temporary directory, so no test
needs a model or the workstream's own questions.
"""

import re
from dataclasses import replace

import pytest
from lab_evals.__main__ import main
from lab_evals.cases import dataset_sha256, write_cases
from lab_evals.noise import make_twin
from lab_evals.report import escape
from lab_evals.runfile import run_to_json
from lab_evals.stats import paired_difference
from lab_evals.types import JUDGE, Answer, Case, Run, RunInfo, Score


def extract(number: int) -> Case:
    return Case(
        id=f"extract-dev-{number:03d}",
        category="extract",
        split="dev",
        prompt=f"Fictitious receipt {number}: how many paper kites were sold?",
        max_tokens=32,
        scorer="json_match",
        expected={"value": {"kites": number}},
    )


def math(number: int) -> Case:
    return Case(
        id=f"math-dev-{number:03d}",
        category="math",
        split="dev",
        prompt=f"Fictitious orchard {number}: how many lanterns are left?",
        max_tokens=64,
        scorer="number_match",
        expected={"value": str(number), "tolerance": "0"},
    )


def open_case(number: int) -> Case:
    return Case(
        id=f"open-dev-{number:03d}",
        category="open",
        split="dev",
        prompt=f"Fictitious town {number}: describe the lantern festival.",
        max_tokens=256,
        scorer=JUDGE,
        expected={"rubric": "Mentions the lanterns."},
    )


def info(label: str, cases, **changes) -> RunInfo:
    base = RunInfo(
        run_id=f"20260304T050607Z-{label}",
        started_at="2026-03-04T05:06:07Z",
        split="dev",
        dataset_sha256=dataset_sha256(cases),
        model="example/tiny-model",
        model_revision="rev-0001",
        quantization="16bit",
        engine="vllm",
        engine_version="0.0.0",
        sampling={"temperature": "0"},
        samples=1,
        commit="0123456789abcdef",
        settings={"backend": "vllm"},
    )
    return replace(base, **changes)


def ok(case: Case, text: str = "an answer", *, sample: int = 0, finish: str = "stop") -> Answer:
    return Answer(
        case_id=case.id,
        sample=sample,
        status="ok",
        text=text,
        output_tokens=3,
        finish_reason=finish,
    )


def failed(case: Case, status: str, *, sample: int = 0) -> Answer:
    return Answer(case_id=case.id, sample=sample, status=status, text="", output_tokens=0)


def score(case: Case, passed: bool, *, sample: int = 0) -> Score:
    scorer = "judge@example/judge/rev-1/r1" if case.scorer == JUDGE else f"{case.scorer}@1"
    return Score(case_id=case.id, sample=sample, scorer=scorer, passed=passed, reason="checked")


def graded(case: Case, passed: bool, text: str = "an answer", *, sample: int = 0):
    """An ok answer and its score."""
    return ok(case, text, sample=sample), score(case, passed, sample=sample)


def make_run(run_info: RunInfo, answers=(), scores=(), pairs=()) -> Run:
    answers = [*answers, *(answer for answer, _ in pairs)]
    scores = [*scores, *(found for _, found in pairs)]
    return Run(info=run_info, answers=tuple(answers), scores=tuple(scores))


@pytest.fixture
def report(tmp_path, capsys):
    """``report(cases, *runs)``: write them, run the command, and return (code, out, err)."""

    def go(cases, *runs: Run):
        root = tmp_path / "cases"
        write_cases(root / "dev" / "cases.jsonl", cases)
        paths = []
        for index, run in enumerate(runs):
            path = tmp_path / f"run-{index}.json"
            path.write_text(run_to_json(run), encoding="utf-8")
            paths.append(str(path))
        code = main(["report", *paths, "--cases", str(root)])
        out, err = capsys.readouterr()
        return code, out, err

    return go


def row(out: str, label: str) -> str:
    """The cells of the first table row with this label, after the label."""
    for line in out.splitlines():
        if line.startswith(f"| {label} |"):
            return line[len(f"| {label} |") :].rstrip(" |").strip()
    raise AssertionError(f"no row {label!r} in:\n{out}")


def section(out: str, title: str) -> str:
    return out.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


SMALL = (
    extract(1),
    extract(2),
    extract(3),
    math(1),
    math(2),
    open_case(1),
    open_case(2),
    open_case(3),
)


def test_a_small_run_gives_exactly_this_report(report):
    e1, e2, e3, m1, m2, o1, o2, o3 = SMALL
    run = make_run(
        info("small-model", SMALL),
        answers=[failed(e3, "503"), ok(m1, finish="length"), ok(o2), failed(o3, "504")],
        scores=[score(m1, True)],
        pairs=[graded(e1, True), graded(e2, False), graded(m2, True), graded(o1, True)],
    )

    code, out, err = report(SMALL, run)

    assert (code, err) == (0, "")
    assert out == EXPECTED_SMALL


EXPECTED_SMALL = """\
# Eval report

## Setup

| | 20260304T050607Z-small-model |
|---|---|
| model | example/tiny-model |
| revision | rev-0001 |
| quantization | 16bit |
| engine | vllm 0.0.0 |
| backend | vllm |
| sampling | temperature=0 |
| split | dev |
| samples | 1 |
| commit | 0123456789abcdef |
| questions | a48f06eac71b |

## Pass rate

Each cell is passed/total, the pass rate and its 95% range (Wilson). Code-graded and \
judge-graded questions are never added together. A failed request counts as a failed answer.

| | 20260304T050607Z-small-model |
|---|---|
| extract | 1/3, 33% (6% to 79%) |
| math | 2/2, 100% (34% to 100%) |
| all code-graded | 3/5, 60% (23% to 88%) |
| open, graded by the AI judge | 1/2, 50% (9% to 91%) |
| open, not judged yet (not in the rate) | 1 |

## Answers that never came

| | 20260304T050607Z-small-model |
|---|---|
| answers asked | 8 |
| failed requests | 2 |
| status 429 | 0 |
| status 503 | 1 |
| status 504 | 1 |
| status error | 0 |
| cut off at max_tokens | 1 |

## Pass rate by answer length

The open questions the judge graded, cut by rank into thirds by characters. A judge that \
likes long answers passes more of the longest third.

| | 20260304T050607Z-small-model |
|---|---|
| shortest third | too few |
| middle third | too few |
| longest third | too few |

A run with fewer than 15 judged open answers has too few to cut.

## Failures

The questions with a failed answer, at most 20 per category.

| | 20260304T050607Z-small-model |
|---|---|
| extract | extract-dev-002, extract-dev-003 |
| math | none |
| open | open-dev-003 |
"""


def test_the_report_is_the_same_every_time(report):
    e1, *_ = SMALL
    run = make_run(info("small-model", SMALL), pairs=[graded(e1, True)])

    assert report(SMALL, run) == report(SMALL, run)


def test_82_of_100_shows_the_count_the_rate_and_its_wilson_range(report):
    cases = tuple(extract(number) for number in range(1, 101))
    run = make_run(
        info("small-model", cases),
        pairs=[graded(case, case.id > "extract-dev-018") for case in cases],
    )

    code, out, _ = report(cases, run)

    assert code == 0
    assert row(out, "extract") == "82/100, 82% (73% to 88%)"
    assert row(out, "all code-graded") == "82/100, 82% (73% to 88%)"


def test_from_1000_questions_percentages_have_one_decimal(report):
    # Ids have three digits, so 1000 questions take two categories of 500.
    numbers = range(1, 501)
    cases = (*(extract(number) for number in numbers), *(math(number) for number in numbers))
    run = make_run(
        info("small-model", cases),
        pairs=[graded(case, case.id[-3:] > "090") for case in cases],
    )

    code, out, _ = report(cases, run)

    assert code == 0
    assert row(out, "extract") == "410/500, 82% (78% to 85%)"
    assert row(out, "all code-graded") == "820/1000, 82.0% (79.5% to 84.3%)"


def test_a_failed_request_lowers_the_rate_and_an_unjudged_answer_does_not(report):
    cases = (extract(1), extract(2), open_case(1), open_case(2), open_case(3))
    e1, e2, o1, o2, o3 = cases
    run = make_run(
        info("small-model", cases),
        answers=[failed(e2, "429"), ok(o2), failed(o3, "error")],
        pairs=[graded(e1, True), graded(o1, True)],
    )

    code, out, _ = report(cases, run)

    assert code == 0
    assert row(out, "extract").startswith("1/2, 50%")  # the 429 counts as a failure
    assert row(out, "open, graded by the AI judge").startswith("1/2, 50%")  # o2 isn't in it
    assert row(out, "open, not judged yet (not in the rate)") == "1"
    assert row(out, "failed requests") == "2"
    assert row(out, "status 429") == "1"
    assert row(out, "status error") == "1"
    failures = section(out, "Failures")
    assert row(failures, "extract") == "extract-dev-002"
    assert row(failures, "open") == "open-dev-003"  # not open-dev-002, which isn't judged


def test_only_answers_that_came_can_be_cut_off(report):
    cases = (extract(1), extract(2), extract(3))
    e1, e2, e3 = cases
    run = make_run(
        info("small-model", cases),
        scores=[score(e1, False), score(e2, True)],
        answers=[ok(e1, finish="length"), ok(e2, finish="stop"), failed(e3, "504")],
    )

    code, out, _ = report(cases, run)

    assert code == 0
    assert row(out, "cut off at max_tokens") == "1"


def open_run(passes, lengths, label="small-model", **changes):
    """A run of open questions only, whose judge passes answer i when passes(i)."""
    cases = tuple(open_case(number) for number in range(1, len(lengths) + 1))
    pairs = [
        graded(case, passes(index), "x" * length)
        for index, (case, length) in enumerate(zip(cases, lengths, strict=True))
    ]
    return cases, make_run(info(label, cases, **changes), pairs=pairs)


def test_a_judge_that_passes_only_the_longest_third_shows_in_the_length_section(report):
    # Longer answers come first in case order, so the ranking must sort by length.
    lengths = [100 - number for number in range(15)]
    cases, run = open_run(lambda index: index < 5, lengths)

    code, out, _ = report(cases, run)

    assert code == 0
    lines = section(out, "Pass rate by answer length")
    assert row(lines, "shortest third") == "0/5, 0% (0% to 43%)"
    assert row(lines, "middle third") == "0/5, 0% (0% to 43%)"
    assert row(lines, "longest third") == "5/5, 100% (57% to 100%)"
    assert "too few" not in lines


def test_equal_lengths_are_ranked_by_case_id_and_the_first_thirds_get_the_extra_ones(report):
    # 17 answers of one length: thirds of 6, 6 and 5 by case id. The first 6 pass.
    cases, run = open_run(lambda index: index < 6, [10] * 17)

    code, out, _ = report(cases, run)

    lines = section(out, "Pass rate by answer length")
    assert row(lines, "shortest third").startswith("6/6, 100%")
    assert row(lines, "middle third").startswith("0/6, 0%")
    assert row(lines, "longest third").startswith("0/5, 0%")


def test_length_is_counted_in_characters_not_bytes(report):
    # The first 5 answers are 10 kites, 40 bytes in UTF-8. The other 10 are 20 ASCII letters.
    # In characters the kites are the shortest third. In bytes they would be the longest.
    cases = tuple(open_case(number) for number in range(1, 16))
    pairs = [
        graded(case, index < 5, "\U0001fa81" * 10 if index < 5 else "x" * 20)
        for index, case in enumerate(cases)
    ]
    code, out, _ = report(cases, make_run(info("small-model", cases), pairs=pairs))

    assert code == 0
    lines = section(out, "Pass rate by answer length")
    assert row(lines, "shortest third").startswith("5/5, 100%")
    assert row(lines, "longest third").startswith("0/5, 0%")


def test_thirds_count_only_judged_answers(report):
    # 15 open questions, but one not judged and one failed: 13 judged are too few.
    cases, run = open_run(lambda index: True, [10] * 15)
    answers = list(run.answers)
    answers[0] = ok(cases[0])
    answers[1] = failed(cases[1], "503")
    scores = run.scores[2:]
    run = replace(run, answers=tuple(answers), scores=scores)

    code, out, _ = report(cases, run)

    assert code == 0
    lines = section(out, "Pass rate by answer length")
    assert row(lines, "shortest third") == "too few"
    assert "fewer than 15 judged open answers" in lines


def test_with_samples_above_1_the_rate_is_over_every_sample_without_a_range(report):
    cases = (extract(1), extract(2))
    e1, e2 = cases
    run = make_run(
        info("small-model", cases, samples=2),
        pairs=[
            graded(e1, True, sample=0),
            graded(e1, True, sample=1),
            graded(e2, True, sample=0),
            graded(e2, False, sample=1),
        ],
    )

    code, out, _ = report(cases, run)

    assert code == 0
    assert row(out, "extract") == "3/4, 75%"
    assert (
        "20260304T050607Z-small-model asked each question 2 times. Its rates are over every "
        "answer and have no range, because repeated answers to one question aren't independent."
    ) in out
    assert row(section(out, "Failures"), "extract") == "extract-dev-002"


def test_runs_stay_in_the_order_given(report):
    cases = (extract(1),)
    (e1,) = cases
    first = make_run(info("zeta", cases), pairs=[graded(e1, True)])
    second = make_run(info("alpha", cases), pairs=[graded(e1, False)])

    code, out, _ = report(cases, first, second)

    assert code == 0
    assert "| | 20260304T050607Z-zeta | 20260304T050607Z-alpha |" in out
    assert row(out, "extract") == "1/1, 100% (21% to 100%) | 0/1, 0% (0% to 79%)"


def test_failures_list_at_most_20_ids_per_category_and_count_the_rest(report):
    cases = tuple(extract(number) for number in range(1, 26))
    run = make_run(info("small-model", cases), pairs=[graded(case, False) for case in cases])

    code, out, _ = report(cases, run)

    listed = ", ".join(f"extract-dev-{number:03d}" for number in range(1, 21))
    assert row(section(out, "Failures"), "extract") == f"{listed} and 5 more"


def cells(line: str) -> int:
    """How many cells a Markdown table row has: pipes split it unless a backslash escapes them."""
    return len(re.findall(r"(?<!\\)(?:\\\\)*\|", line)) - 1


def test_a_model_name_with_a_pipe_and_a_newline_keeps_the_columns_intact(report):
    cases = (extract(1),)
    (e1,) = cases
    run = make_run(
        info(
            "small-model",
            cases,
            model="tiny|model\nsecond line`x`\\",
            sampling={"temperature": "0|1", "top_p": "a\r\nb"},
            settings={"backend": "vllm", "note": "|"},
        ),
        pairs=[graded(e1, True)],
    )

    code, out, _ = report(cases, run)

    assert code == 0
    table = [line for line in out.splitlines() if line.startswith("|")]
    assert all(cells(line) == 2 for line in table)
    assert row(out, "model") == r"tiny\|model second line\`x\`\\"
    assert row(out, "sampling") == r"temperature=0\|1, top_p=a b"


def test_escape_flattens_every_line_break_and_escapes_what_could_end_a_cell():
    assert escape("a\nb\r\nc\u2028d") == "a b c d"
    assert escape("a|b`c\\") == "a\\|b\\`c\\\\"


def test_a_run_without_a_backend_shows_a_dash(report):
    cases = (extract(1),)
    (e1,) = cases
    run = make_run(info("small-model", cases, settings={}), pairs=[graded(e1, True)])

    code, out, _ = report(cases, run)

    assert code == 0
    assert row(out, "backend") == "-"


def test_an_unscored_run_exits_2_and_names_the_command(report):
    cases = (extract(1), extract(2))
    e1, e2 = cases
    run = make_run(info("small-model", cases), answers=[ok(e2)], pairs=[graded(e1, True)])

    code, out, err = report(cases, run)

    assert (code, out) == (2, "")
    assert "isn't scored" in err
    assert "python -m lab_evals score" in err


def test_runs_over_different_questions_exit_2(report):
    cases = (extract(1), extract(2))
    e1, _ = cases
    first = make_run(info("first", cases), pairs=[graded(e1, True)])
    second = make_run(info("second", cases, dataset_sha256="f" * 64), pairs=[graded(e1, True)])

    code, out, err = report(cases, first, second)

    assert (code, out) == (2, "")
    assert "different questions" in err


def test_runs_over_different_splits_exit_2(report):
    cases = (extract(1),)
    (e1,) = cases
    first = make_run(info("first", cases), pairs=[graded(e1, True)])
    second = make_run(info("second", cases, split="test"), pairs=[graded(e1, True)])

    code, out, err = report(cases, first, second)

    assert (code, out) == (2, "")
    assert "different splits" in err


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"backend": "bedrock"}, {"backend": "vllm"}),
        ({"backend": "vllm"}, {}),
        ({}, {"backend": "vllm"}),
    ],
)
def test_runs_from_different_backends_exit_2(report, first, second):
    cases = (extract(1),)
    (e1,) = cases
    one = make_run(info("first", cases, settings=first), pairs=[graded(e1, True)])
    two = make_run(info("second", cases, settings=second), pairs=[graded(e1, True)])

    code, out, err = report(cases, one, two)

    assert (code, out) == (2, "")
    assert "different backends" in err


def test_questions_that_are_not_the_ones_the_run_asked_exit_2(report):
    cases = (extract(1),)
    (e1,) = cases
    run = make_run(info("small-model", (extract(1), extract(2))), pairs=[graded(e1, True)])

    code, out, err = report(cases, run)

    assert (code, out) == (2, "")
    assert "aren't the ones" in err


def test_a_file_that_is_not_a_run_file_exits_2(tmp_path, capsys):
    path = tmp_path / "broken.json"
    path.write_text("{}", encoding="utf-8")

    code = main(["report", str(path), "--cases", str(tmp_path)])

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert "is not a valid run file" in err


def test_a_missing_file_exits_2(tmp_path, capsys):
    code = main(["report", str(tmp_path / "missing.json"), "--cases", str(tmp_path)])

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert "can't read" in err


# --- noisy twins ------------------------------------------------------------------------------


def test_a_run_with_twins_compares_each_twin_with_its_clean_question(report):
    clean = (extract(1), extract(2), extract(3), extract(4), math(1), open_case(1))
    twins = tuple(make_twin(case, 1) for case in clean)
    cases = clean + twins
    e1, e2, e3, e4, m1, o1 = clean
    n1, n2, n3, n4, nm1, no1 = twins
    run = make_run(
        info("twins", cases),
        answers=[ok(no1)],
        pairs=[
            graded(e1, True), graded(n1, True),  # passes both
            graded(e2, True), graded(n2, False),  # only clean
            graded(e3, True), graded(n3, False),  # only clean
            graded(e4, False), graded(n4, True),  # only noisy
            graded(m1, True), graded(nm1, True),
            graded(o1, True),  # its twin isn't judged yet, so the pair doesn't count
        ],
    )  # fmt: skip

    code, out, err = report(cases, run)

    assert (code, err) == (0, "")
    extract_interval = paired_difference(1, 2, 4)
    all_interval = paired_difference(1, 2, 5)
    assert row(section(out, "Clean and noisy"), "extract") == (
        "clean 3/4, noisy 2/4: -25.0 points "
        f"({extract_interval.low * 100:+.1f} to {extract_interval.high * 100:+.1f}), "
        "2 clean only, 1 noisy only, p 1"
    )
    assert row(section(out, "Clean and noisy"), "all code-graded") == (
        "clean 4/5, noisy 3/5: -20.0 points "
        f"({all_interval.low * 100:+.1f} to {all_interval.high * 100:+.1f}), "
        "2 clean only, 1 noisy only, p 1"
    )
    assert row(section(out, "Clean and noisy"), "open, graded by the AI judge") == "-"
    assert out.index("## Pass rate") < out.index("## Clean and noisy") < out.index("## Answers")


def test_a_run_without_twins_has_no_clean_and_noisy_section(report):
    run = make_run(info("plain", SMALL[:2]), pairs=[graded(SMALL[0], True), graded(SMALL[1], True)])
    code, out, _ = report(SMALL[:2], run)
    assert code == 0
    assert "## Clean and noisy" not in out


def test_a_run_with_samples_above_1_shows_no_pairs(report):
    clean = (extract(1),)
    cases = clean + (make_twin(clean[0], 1),)
    run = make_run(
        info("repeated", cases, samples=2),
        pairs=[graded(case, True, sample=s) for case in cases for s in (0, 1)],
    )
    code, out, _ = report(cases, run)
    assert code == 0
    assert row(section(out, "Clean and noisy"), "extract") == "-"
    assert "A run that asked each question more than once has no pairs" in out
