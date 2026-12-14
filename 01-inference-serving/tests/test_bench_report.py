import io
import json
import subprocess
import sys

import pytest
from lab_serving.bench.report import (
    format_delta,
    format_ms,
    format_ok_pct,
    format_rate,
    main,
)


def level(concurrency, count, ok, ttft50, ttft99, tpot50, tpot99, tok_s):
    statuses = {"ok": ok, "429": 0, "503": 0, "504": 0, "error": count - ok}
    return {
        "concurrency": concurrency,
        "count": count,
        "statuses": statuses,
        "ttft_p50_s": ttft50,
        "ttft_p99_s": ttft99,
        "tpot_p50_s": tpot50,
        "tpot_p99_s": tpot99,
        "output_tokens_per_s": tok_s,
        "elapsed_s": 1.0,
        "requests": [],
    }


# Levels out of order on purpose. Several values sit exactly half way after scaling to
# ms (0.00125 s, 0.12345 s) or on a whole-number boundary (812.5 tok/s), where float
# formatting would round down.
BASELINE = {
    "meta": {
        "backend": "fake",
        "settings": {"step_ms": 10, "max_num_seqs": 8, "admission": "token_budget"},
        "python": "3.13.1",
        "packages": {"labkit": "0.1.0", "lab-serving": None},
        "prompt_file_sha256": "0123456789abcdef" * 4,
        "started_at": 1000.0,
    },
    "levels": [
        level(4, 8, 7, 0.0333, 0.12345, None, 0.015, 2047.49),
        level(16, 0, 0, None, None, None, None, None),
        level(1, 8, 8, 0.00125, 0.04, 0.01005, 0.0121, 812.5),
        level(8, 3, 2, 0.05, 0.2, 0.02, 0.025, 1499.5),
    ],
}

CANDIDATE = {
    "meta": {
        "backend": "vllm",
        "settings": {},
        "python": "3.13.1",
        "packages": {"lab-serving": "0.2.0", "labkit": "0.1.0"},
        "prompt_file_sha256": "fedcba9876543210" * 4,
        "started_at": 2000.0,
    },
    "levels": [
        level(32, 10, 10, 0.25, 0.75, 0.01, 0.02, 3000),
        level(1, 8, 8, 0.001, 0.0523, 0.009, None, 900.0),
        level(4, 8, 6, 0.04, 0.1, 0.011, 0.013, 2500.4),
    ],
}

BASELINE_MD = """\
**baseline.json**: backend fake; settings admission=token_budget, max_num_seqs=8, \
step_ms=10; python 3.13.1; packages lab-serving n/a, labkit 0.1.0; prompts sha256 0123456789ab
| backend | concurrency | requests | ok % | p50 TTFT (ms) | p99 TTFT (ms) | p50 TPOT (ms) \
| p99 TPOT (ms) | output tok/s |
|---|---|---|---|---|---|---|---|---|
| fake | 1 | 8 | 100.0 | 1.3 | 40.0 | 10.1 | 12.1 | 813 |
| fake | 4 | 8 | 87.5 | 33.3 | 123.5 | n/a | 15.0 | 2047 |
| fake | 8 | 3 | 66.7 | 50.0 | 200.0 | 20.0 | 25.0 | 1500 |
| fake | 16 | 0 | n/a | n/a | n/a | n/a | n/a | n/a |
"""

CANDIDATE_MD = """\
**candidate.json**: backend vllm; settings none; python 3.13.1; \
packages lab-serving 0.2.0, labkit 0.1.0; prompts sha256 fedcba987654
| backend | concurrency | requests | ok % | p50 TTFT (ms) | p99 TTFT (ms) | p50 TPOT (ms) \
| p99 TPOT (ms) | output tok/s |
|---|---|---|---|---|---|---|---|---|
| vllm | 1 | 8 | 100.0 | 1.0 | 52.3 | 9.0 | n/a | 900 |
| vllm | 4 | 8 | 75.0 | 40.0 | 100.0 | 11.0 | 13.0 | 2500 |
| vllm | 32 | 10 | 100.0 | 250.0 | 750.0 | 10.0 | 20.0 | 3000 |
"""

# Δ at c=1: 52.3 - 40.0 = +12.3 ms, 12.3 / 40.0 = +30.75% -> +30.8%.
# Δ at c=4: 100.0 - 123.45 = -23.45 ms -> -23.5, -23.45 / 123.45 = -18.9955% -> -19.0%.
COMPARE_MD = """\
A: **baseline.json**: backend fake; settings admission=token_budget, max_num_seqs=8, \
step_ms=10; python 3.13.1; packages lab-serving n/a, labkit 0.1.0; prompts sha256 0123456789ab
B: **candidate.json**: backend vllm; settings none; python 3.13.1; \
packages lab-serving 0.2.0, labkit 0.1.0; prompts sha256 fedcba987654
| concurrency | A ok % | A p50 TTFT (ms) | A p99 TTFT (ms) | A tok/s \
| B ok % | B p50 TTFT (ms) | B p99 TTFT (ms) | B tok/s | Δ p99 TTFT |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 100.0 | 1.3 | 40.0 | 813 | 100.0 | 1.0 | 52.3 | 900 | +12.3 ms (+30.8%) |
| 4 | 87.5 | 33.3 | 123.5 | 2047 | 75.0 | 40.0 | 100.0 | 2500 | -23.5 ms (-19.0%) |
| 8 | 66.7 | 50.0 | 200.0 | 1500 | n/a | n/a | n/a | n/a | n/a |
| 16 | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a |
| 32 | n/a | n/a | n/a | n/a | 100.0 | 250.0 | 750.0 | 3000 | n/a |
"""


@pytest.fixture
def files(tmp_path):
    paths = {}
    for name, data in (("baseline.json", BASELINE), ("candidate.json", CANDIDATE)):
        path = tmp_path / name
        path.write_text(json.dumps(data))
        paths[name] = path
    return paths


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    code = main([str(a) for a in argv], out=out, err=err)
    return code, out.getvalue(), err.getvalue()


# Single file and several files


def test_single_file_matches_golden_markdown(files):
    assert run([files["baseline.json"]]) == (0, BASELINE_MD, "")


def test_several_files_print_one_header_and_table_each_in_the_order_given(files):
    code, out, _ = run([files["candidate.json"], files["baseline.json"]])
    assert code == 0
    assert out == CANDIDATE_MD + "\n" + BASELINE_MD


def test_rows_sorted_by_concurrency_whatever_the_input_order(tmp_path):
    data = {
        "meta": {"backend": "fake"},
        "levels": [level(c, 1, 1, 0.01, 0.01, 0.01, 0.01, 1.0) for c in (64, 2, 16, 1)],
    }
    path = tmp_path / "shuffled.json"
    path.write_text(json.dumps(data))
    _, out, _ = run([path])
    rows = out.splitlines()[3:]
    assert [row.split(" | ")[1] for row in rows] == ["1", "2", "16", "64"]


def test_output_is_byte_stable_regardless_of_key_order(files, tmp_path):
    reordered = json.loads(json.dumps(BASELINE))
    reordered["meta"]["settings"] = dict(reversed(list(reordered["meta"]["settings"].items())))
    reordered["meta"]["packages"] = dict(reversed(list(reordered["meta"]["packages"].items())))
    path = tmp_path / "other" / "baseline.json"
    path.parent.mkdir()
    path.write_text(json.dumps(reordered, indent=2))
    first = run([files["baseline.json"]])
    assert run([files["baseline.json"]]) == first
    assert run([path]) == first


def test_missing_meta_fields_render_na(tmp_path):
    path = tmp_path / "bare.json"
    path.write_text(json.dumps({"meta": {}, "levels": []}))
    _, out, _ = run([path])
    assert out.splitlines()[0] == (
        "**bare.json**: backend n/a; settings n/a; python n/a; packages n/a; prompts sha256 n/a"
    )


# Rounding


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.00125, "1.3"),  # half way: half up, not half even
        (0.01005, "10.1"),  # the float is just below 0.01005; the decimal string is not
        (0.12345, "123.5"),
        (0.0333, "33.3"),
        (0.05, "50.0"),
        (2, "2000.0"),
        (0.0, "0.0"),
        (None, "n/a"),
    ],
)
def test_format_ms_rounds_half_up_to_one_decimal_place(seconds, expected):
    assert format_ms(seconds) == expected


@pytest.mark.parametrize(
    ("per_s", "expected"),
    [(812.5, "813"), (2047.49, "2047"), (1499.5, "1500"), (3000, "3000"), (None, "n/a")],
)
def test_format_rate_rounds_half_up_to_a_whole_number(per_s, expected):
    assert format_rate(per_s) == expected


@pytest.mark.parametrize(
    ("ok", "count", "expected"),
    [
        (8, 8, "100.0"),
        (7, 8, "87.5"),
        (2, 3, "66.7"),
        (1, 3, "33.3"),
        (1, 8, "12.5"),
        (0, 0, "n/a"),
        (None, 4, "n/a"),
    ],
)
def test_format_ok_pct(ok, count, expected):
    assert format_ok_pct(ok, count) == expected


# Compare


def test_compare_matches_golden_markdown(files):
    argv = ["--compare", files["baseline.json"], files["candidate.json"]]
    assert run(argv) == (0, COMPARE_MD, "")


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (0.04, 0.0523, "+12.3 ms (+30.8%)"),
        (0.12345, 0.1, "-23.5 ms (-19.0%)"),
        (0.1, 0.1, "+0.0 ms (+0.0%)"),
        (0.2, 0.21, "+10.0 ms (+5.0%)"),
        (0.0, 0.01, "+10.0 ms (n/a)"),
        (None, 0.01, "n/a"),
        (0.01, None, "n/a"),
    ],
)
def test_format_delta_is_b_minus_a_with_sign_and_percentage(a, b, expected):
    assert format_delta(a, b) == expected


def test_compare_rejects_a_concurrency_repeated_in_one_file(files, tmp_path):
    data = {"meta": {}, "levels": [level(1, 1, 1, 0.01, 0.01, None, None, 1.0)] * 2}
    dup = tmp_path / "dup.json"
    dup.write_text(json.dumps(data))
    code, out, err = run(["--compare", files["baseline.json"], dup])
    assert (code, out) == (2, "")
    assert err == f"error: {dup}: concurrency 1 appears more than once\n"


# Errors


def test_missing_levels_names_the_file_and_exits_2(files, tmp_path):
    bad = tmp_path / "no_levels.json"
    bad.write_text(json.dumps({"meta": BASELINE["meta"]}))
    code, out, err = run([files["baseline.json"], bad])
    assert (code, out) == (2, "")
    assert err == f"error: {bad}: missing 'levels' key\n"


def test_missing_levels_in_compare_names_the_file(files, tmp_path):
    bad = tmp_path / "no_levels.json"
    bad.write_text(json.dumps({"meta": {}}))
    code, out, err = run(["--compare", files["baseline.json"], bad])
    assert (code, out) == (2, "")
    assert err == f"error: {bad}: missing 'levels' key\n"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "No such file or directory"),
        ("{not json", "invalid JSON: "),
        ("[1, 2]", "expected a JSON object"),
        ('{"levels": {}}', "'levels' must be a list"),
        ('{"levels": [{"count": 1}]}', "levels[0]: concurrency must be an integer"),
        ('{"levels": [{"concurrency": 1, "ttft_p99_s": "fast"}]}', "levels[0]: ttft_p99_s"),
    ],
)
def test_unreadable_input_prints_one_error_line_naming_the_file(tmp_path, content, reason):
    path = tmp_path / "broken.json"
    if content is not None:
        path.write_text(content)
    code, out, err = run([path])
    assert (code, out) == (2, "")
    assert err.startswith(f"error: {path}: {reason}")
    assert err.count("\n") == 1


def test_module_entry_point_reports_missing_levels_without_traceback(tmp_path):
    bad = tmp_path / "no_levels.json"
    bad.write_text(json.dumps({"meta": {}}))
    proc = subprocess.run(
        [sys.executable, "-m", "lab_serving.bench.report", str(bad)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr == f"error: {bad}: missing 'levels' key\n"


def test_delta_that_rounds_to_zero_has_no_negative_sign():
    # -0.04 ms rounds to zero, which must print as +0.0, never -0.0.
    assert format_delta(0.1, 0.09996) == "+0.0 ms (+0.0%)"


# --pool


def request(first, tokens=10, status="ok", tpot=0.02, gap=0.1):
    return {
        "status": status,
        "first_token_s": first,
        "tpot_s": tpot,
        "max_gap_s": gap,
        "output_tokens": tokens,
    }


def repeat_file(tmp_path, number, requests, elapsed=10.0, arm="off", monitor=None, name="overload"):
    path = tmp_path / f"{name}-{arm}-{number}.json"
    entry = level(8, len(requests), 0, None, None, None, None, None) | {
        "load": "service",
        "elapsed_s": elapsed,
        "requests": requests,
        "monitor": {"engine": monitor or {}},
    }
    settings = {"experiment": name, "arm": arm, "repeat": number}
    path.write_text(json.dumps({"meta": {"settings": settings}, "levels": [entry]}))
    return str(path)


def pool(*paths):
    out, err = io.StringIO(), io.StringIO()
    status = main(["--pool", *paths], out, err)
    return status, out.getvalue(), err.getvalue()


def test_pool_takes_rates_per_repeat_and_percentiles_over_all(tmp_path):
    seen = {"kv_usage_max": 0.32, "waiting_max": 4.0, "preemptions": 1.0}
    paths = [
        repeat_file(tmp_path, 1, [request(1.0), request(3.0, tokens=90)], monitor=seen),
        repeat_file(tmp_path, 2, [request(2.0, tokens=200), request(1.0, status="504", tokens=7)]),
        repeat_file(
            tmp_path,
            3,
            [request(1.5, tokens=25)],
            elapsed=5.0,
            monitor=seen | {"kv_usage_max": 0.5},
        ),
    ]
    status, out, _ = pool(*paths)
    assert status == 0
    row = out.splitlines()[-1]
    # 10, 20 and 5 tokens a second. A 504's tokens count nowhere, 3 s isn't goodput and 2 s is.
    assert row == (
        "| off | service | 8 | 5 | 80.0 | 1.50 | n/a | 20.0 | 0.10 | 10 (5 to 20) | 5 (1 to 20) "
        "| 4 | 50 | 2 |"
    )


def test_pool_prints_a_p99_only_from_100_requests(tmp_path):
    times = [i / 100 for i in range(1, 101)]
    enough = repeat_file(tmp_path, 1, [request(t) for t in times], arm="enough")
    short = repeat_file(tmp_path, 1, [request(t) for t in times[1:]], arm="short")
    _, out, _ = pool(enough, short)
    [a, b] = out.splitlines()[-2:]
    assert a.split(" | ")[5:7] == ["0.50", "0.99"]
    assert b.split(" | ")[6] == "n/a"


def test_pool_makes_one_table_per_experiment_in_the_order_given(tmp_path):
    paths = [
        repeat_file(tmp_path, 1, [request(1.0)], name="second"),
        repeat_file(tmp_path, 1, [request(1.0)], name="first"),
        repeat_file(tmp_path, 1, [request(1.0)], arm="on", name="second"),
    ]
    _, out, _ = pool(*paths)
    assert [line for line in out.splitlines() if line.startswith("**")] == [
        "**second**",
        "**first**",
    ]
    assert out.count("| arm |") == 2


def test_pool_shows_a_level_where_nothing_succeeded(tmp_path):
    _, out, _ = pool(repeat_file(tmp_path, 1, [request(None, 0, "503", None, None)]))
    assert out.splitlines()[-1] == (
        "| off | service | 8 | 1 | 0.0 | n/a | n/a | n/a | n/a | 0 | 0 | 0 | n/a | 0 |"
    )


def test_pool_refuses_other_results_and_bad_files(tmp_path):
    path = tmp_path / "sweep.json"
    path.write_text(json.dumps(BASELINE))
    status, out, err = pool(str(path))
    assert (status, out) == (2, "")
    assert "sweep.json: not written by bench/experiments.py" in err
    assert pool(str(tmp_path / "missing.json"))[0] == 2
