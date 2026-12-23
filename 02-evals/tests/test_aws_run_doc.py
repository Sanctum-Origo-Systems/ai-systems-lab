"""AWS-RUN.md names commands, flags, steps and values that live elsewhere. These keep it honest."""

import argparse
import contextlib
import io
import json
import re
from pathlib import Path

from lab_evals.__main__ import build_parser, main

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "02-evals" / "AWS-RUN.md"
GUIDE_01 = ROOT / "01-inference-serving" / "AWS-RUN.md"
MAKEFILE = ROOT / "Makefile"
GPU_TF = ROOT / "deploy" / "terraform" / "01-platform" / "gpu.tf"


def subparsers() -> dict[str, argparse.ArgumentParser]:
    [action] = [a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)]
    return dict(action.choices)


def make_targets() -> set[str]:
    return set(re.findall(r"^([a-z][a-z0-9-]*):", MAKEFILE.read_text(), re.MULTILINE))


def doc() -> str:
    return DOC.read_text(encoding="utf-8")


def slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    return re.sub(r"[^a-z0-9 -]", "", heading.lower()).replace(" ", "-")


def test_every_command_the_doc_names_exists():
    named = set(re.findall(r"python -m lab_evals ([a-z][a-z-]*)", doc()))
    assert named == {"check-cases", "gate"}
    assert named <= set(subparsers())


def test_every_make_target_the_doc_names_exists():
    named = set(re.findall(r"\bmake (?:-s )?([a-z][a-z0-9-]*)", doc()))
    assert {"eval-run", "eval-score", "eval-report"} <= named
    assert named <= make_targets()


def test_every_flag_the_doc_passes_exists():
    calls = re.findall(r'make (?:-s )?eval-([a-z-]+) ARGS="([^"]*)"', doc())
    assert {command for command, _ in calls} >= {"run", "score", "report"}
    for command, args in calls:
        known = set(subparsers()[command]._option_string_actions)
        flags = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", args))
        assert flags <= known, (command, flags - known)


def test_the_run_flags_the_doc_passes_are_all_required_ones():
    required = {
        option
        for action in subparsers()["run"]._actions
        if action.required
        for option in action.option_strings
        if option.startswith("--")
    }
    for args in re.findall(r'eval-run ARGS="(--split[^"]*)"', doc()):
        assert required <= set(re.findall(r"--[a-z][a-z-]*", args))


def test_every_step_of_01_the_doc_names_exists():
    steps_01 = set(re.findall(r"^\*\*(R\d\.\d+) ", GUIDE_01.read_text(), re.MULTILINE))
    named = set(re.findall(r"\bR\d\.\d+\b", doc()))
    assert named
    assert named <= steps_01


def test_every_link_into_01s_guide_lands_on_a_heading():
    headings = re.findall(r"^#+ (.+)$", GUIDE_01.read_text(), re.MULTILINE)
    anchors = {slug(heading) for heading in headings}
    linked = set(re.findall(r"\.\./01-inference-serving/AWS-RUN\.md#([a-z0-9-]+)", doc()))
    assert linked
    assert linked <= anchors


def test_every_link_within_the_doc_lands_on_a_heading():
    text = doc()
    anchors = {slug(heading) for heading in re.findall(r"^#+ (.+)$", text, re.MULTILINE)}
    linked = set(re.findall(r"\]\(#([a-z0-9-]+)\)", text))
    assert linked
    assert linked <= anchors


def test_the_doc_names_the_test_splits_hash():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert main(["check-cases"]) == 0
    [digest] = re.findall(r"^test dataset_sha256 ([0-9a-f]{64})$", out.getvalue(), re.MULTILINE)
    assert f"test dataset_sha256 {digest}" in doc()


def test_the_extra_vllm_args_are_the_default_plus_temperature_0():
    variable = GPU_TF.read_text().split('variable "vllm_extra_args"', 1)[1]
    default = json.loads(re.search(r"default\s*=\s*(\[[^\]]*\])", variable).group(1))
    [line] = re.findall(r"^\s*echo 'vllm_extra_args = (\[.*\])' \\$", doc(), re.MULTILINE)
    extra = json.loads(line)
    assert extra == [*default, "--override-generation-config.temperature=0"]
    # The checks of gpu.tf: the form, and no argument that has its own variable.
    form = re.search(r'can\(regex\("([^"]+)", arg\)\)', variable).group(1).replace("\\\\", "\\")
    taken = re.findall(r'^\s*"(--[a-z-]+)",$', variable, re.MULTILINE)
    assert taken
    for arg in extra:
        assert re.fullmatch(form, arg), arg
        assert not any(t.startswith(arg.split("=")[0].replace("_", "-")) for t in taken), arg


def test_every_link_from_the_readme_into_the_doc_lands_on_a_heading():
    readme = (ROOT / "02-evals" / "README.md").read_text(encoding="utf-8")
    anchors = {slug(heading) for heading in re.findall(r"^#+ (.+)$", doc(), re.MULTILINE)}
    linked = set(re.findall(r"\]\(AWS-RUN\.md#([a-z0-9-]+)\)", readme))
    assert linked
    assert linked <= anchors


def test_the_doc_has_one_mermaid_diagram_before_the_steps():
    text = doc()
    assert text.count("```mermaid\n") == 1
    assert text.index("```mermaid\n") < text.index("## E0.")


def test_the_autoscaler_keys_are_settings_the_app_layer_leaves_alone():
    from lab_serving.settings import ServingSettings, env_name

    [line] = re.findall(r"^\s*autoscaler_env = \{(.*)\}$", doc(), re.MULTILINE)
    doc_env = dict(re.findall(r'(LAB_[A-Z_]+) = "([^"]*)"', line))
    assert doc_env["LAB_AUTOSCALER_MIN_REPLICAS"] == "1"
    # Every key is a setting the autoscaler reads.
    assert set(doc_env) <= {env_name(field) for field in ServingSettings.model_fields}
    # 01's R2.4 values are kept: the doc only adds to them.
    r2_4 = GUIDE_01.read_text().split("**R2.4 ", 1)[1]
    guide_line = re.search(r"^autoscaler_env = \{(.*)\}$", r2_4, re.MULTILINE)
    guide_env = dict(re.findall(r'(LAB_[A-Z_]+) = "([^"]*)"', guide_line.group(1)))
    assert guide_env
    assert {k: doc_env[k] for k in guide_env} == guide_env
    # ecs.tf merges autoscaler_env first, so a key it sets itself would win.
    ecs = (ROOT / "deploy" / "terraform" / "01-app" / "ecs.tf").read_text()
    assert not set(re.findall(r"\b(LAB_[A-Z_]+)\s*=", ecs)) & set(doc_env)
    # The minimum may not exceed the maximum, which the app layer sets from gpu_max_size.
    assert "LAB_AUTOSCALER_MAX_REPLICAS = tostring(var.gpu_max_size)" in ecs
    variable = GPU_TF.read_text().split('variable "gpu_max_size"', 1)[1]
    max_size = int(re.search(r"default\s*=\s*(\d+)", variable).group(1))
    assert int(doc_env["LAB_AUTOSCALER_MIN_REPLICAS"]) <= max_size


def test_the_policies_r2_4_expects_destroyed_are_the_bedrock_only_ones():
    iam = (ROOT / "deploy" / "terraform" / "01-app" / "iam.tf").read_text()
    block = iam.split('resource "aws_iam_role_policy" "bedrock" {', 1)[1].split("\n}\n", 1)[0]
    keys = re.search(
        r'for_each = var\.inference_backend == "bedrock" \? toset\(\[(.*?)\]\) : toset\(\[\]\)',
        block,
    )
    assert keys, "the policies must exist only for the Bedrock backend"
    assert set(re.findall(r'"([a-z]+)"', keys.group(1))) == {"admission", "worker"}
    name = re.search(r'name = "([^"]+)"', block).group(1)
    r2_4 = GUIDE_01.read_text().split("**R2.4 ", 1)[1].split("**R2.5 ", 1)[0]
    e2_2 = doc().split("**E2.2 ", 1)[1].split("**E2.3 ", 1)[0]
    for text in (r2_4, e2_2):
        for key in ("admission", "worker"):
            assert f'`aws_iam_role_policy.bedrock["{key}"]`' in text
        assert f"`{name}`" in text


def test_the_capacity_check_asks_the_group_r2_5_names():
    r2_5 = GUIDE_01.read_text().split("**R2.5 ", 1)[1].split("**R2.6 ", 1)[0]
    asg = r2_5.index('asg="$(tf_out 01-platform gpu_asg_name)"')
    check = r2_5.index(
        'aws autoscaling describe-scaling-activities --auto-scaling-group-name "$asg"'
    )
    assert asg < check
    e2_2 = doc().split("**E2.2 ", 1)[1].split("**E2.3 ", 1)[0]
    # Both guides give the same wait before sending it back.
    assert "up to 30 minutes" in " ".join(r2_5.split())
    assert "up to 30 minutes" in " ".join(e2_2.split())
    assert "01's R2.5" in e2_2
