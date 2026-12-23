"""The README's "Reading the failures" section and the step that points to it (#336)."""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "02-evals" / "README.md"
RESULTS = ROOT / "02-evals" / "results"
# A committed run with failures in math and one failed request in extract.
RUN = RESULTS / "20261222T222939Z-aws-bedrock.json"


def readme() -> str:
    return README.read_text(encoding="utf-8")


def slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    return re.sub(r"[^a-z0-9 -]", "", heading.lower()).replace(" ", "-")


def section() -> str:
    text = readme()
    start = text.index("\n## Reading the failures\n")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def steps() -> list[tuple[int, str]]:
    text = readme()
    start = text.index("### The steps, in order")
    end = text.index("\n### ", start + 1)
    return [(int(n), rest) for n, rest in re.findall(r"^(\d+)\. (.*)$", text[start:end], re.M)]


def commands() -> list[str]:
    blocks = re.findall(r"(?ms)^ *```bash\n(.*?)^ *```", section())
    return [re.sub(r"(?m)^   ", "", block) for block in blocks]


def run(command: str, run_file: Path) -> list[str]:
    argv = shlex.split(command.replace("02-evals/results/<run id>.json", str(run_file)))
    assert argv[0] == "python3"
    out = subprocess.run(
        [sys.executable, "-I", *argv[1:]], capture_output=True, text=True, check=True, timeout=60
    )
    return out.stdout.splitlines()


def failed(run_file: Path, prefix: str) -> list[str]:
    data = json.loads(run_file.read_text(encoding="utf-8"))
    return [
        s["case_id"]
        for s in data["scores"]
        if s["case_id"].startswith(prefix + "-") and not s["passed"]
    ]


def test_the_section_comes_right_after_the_report():
    headings = re.findall(r"^## (.+)$", readme(), re.M)
    assert headings[headings.index("The report") + 1] == "Reading the failures"


def test_the_steps_are_numbered_in_order_and_one_reads_the_failures_before_the_gate():
    numbers = [n for n, _ in steps()]
    assert numbers == list(range(1, len(numbers) + 1))
    text = dict(steps())
    read = next(n for n, line in text.items() if "(#reading-the-failures)" in line)
    assert text[read - 1].startswith("Report on any runs")
    assert text[read + 1].startswith("Decide against the approved run")
    assert f"Steps 4 and 6 to {numbers[-1]} need no model" in readme()


def test_every_internal_link_in_the_readme_lands_on_a_heading():
    anchors = {slug(h) for h in re.findall(r"^#+ (.+)$", readme(), re.M)}
    linked = set(re.findall(r"\]\(#([a-z0-9-]+)\)", readme()))
    assert "reading-the-failures" in linked
    assert linked <= anchors


def test_the_grouping_command_prints_each_failure_with_its_reason_and_last_line():
    group, _twins = commands()
    lines = run(group, RUN)
    assert [line.split(" | ")[0] for line in lines] == failed(RUN, "math")
    assert all(len(line.split(" | ")) == 3 for line in lines)
    assert any("not one number after Answer:" in line for line in lines)


def test_the_grouping_command_prints_failed_requests_and_no_prompt_text():
    group, _twins = commands()
    errors = run(group.replace(" math\n", " extract\n"), RUN)
    requests = [line for line in errors if line.split(" | ")[1] == "no answer (error)"]
    assert len(requests) == 4
    prompt_lines = {
        line.strip()
        for path in (ROOT / "02-evals" / "cases" / "test").glob("*.jsonl")
        for case in map(json.loads, path.read_text(encoding="utf-8").splitlines())
        for line in case["prompt"].splitlines()
        if len(line.strip()) > 30
    }
    assert prompt_lines
    for category in ("extract", "math", "format", "grounded", "unanswerable"):
        out = run(group.replace(" math\n", f" {category}\n"), RUN)
        assert out == [] or not any(p in line for line in out for p in prompt_lines), category


def test_the_twins_command_prints_the_twins_that_failed_only_noisy():
    _group, twins = commands()
    data = json.loads(RUN.read_text(encoding="utf-8"))
    passed = {(s["case_id"], s["sample"]): s["passed"] for s in data["scores"]}
    expected = sorted(
        case
        for (case, sample), ok in passed.items()
        if case.endswith("-noisy") and not ok and passed.get((case.removesuffix("-noisy"), sample))
    )
    assert expected
    assert run(twins, RUN) == expected


def test_the_examples_are_invented():
    # The ids in the examples aren't failures of any committed run, so no real answer is quoted.
    shown = set(re.findall(r"^ *([a-z]+-test-\d{3}(?:-noisy)?) \|", section(), re.M))
    assert shown
    for run_file in RESULTS.glob("*.json"):
        data = json.loads(run_file.read_text(encoding="utf-8"))
        real = {s["case_id"] for s in data["scores"] if not s["passed"]}
        assert not shown & real, run_file.name
