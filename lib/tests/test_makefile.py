"""The root Makefile: targets, WS/OBS/BACKEND handling, checked with `make -n` in a temp copy."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from lab_serving.settings import ServingSettings

MAKEFILE = Path(__file__).resolve().parents[2] / "Makefile"
TARGETS = [
    "help",
    "verify",
    "check-bash32",
    "serve",
    "up",
    "down",
    "clean",
    "test-deps",
    "test-deps-down",
    "test-s3-live",
    "bench",
    "push",
    "tf-plan",
    "tf-apply",
    "tf-destroy",
    "tf-destroy-all",
    "loop-report",
]
# Stage 02's commands: each target runs the command of the same name, without `eval-`.
EVAL_COMMANDS = [
    "run",
    "score",
    "judge",
    "report",
    "gate",
    "grade-file",
    "grade-import",
    "judge-check",
    "push",
]
TARGETS += [f"eval-{command}" for command in EVAL_COMMANDS]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    shutil.copy(MAKEFILE, tmp_path / "Makefile")
    (tmp_path / ".env").write_text("FAKE=1\n")
    return tmp_path


def make(
    repo: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["make", "--no-print-directory", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def compose_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.startswith("docker compose")]


@pytest.mark.parametrize("args", [(), ("help",)])
def test_help_is_default_and_lists_every_target(repo: Path, args: tuple[str, ...]):
    result = make(repo, *args)
    assert result.returncode == 0, result.stderr
    listed = {line.split()[0] for line in result.stdout.splitlines() if line.strip()}
    assert set(TARGETS) <= listed


def test_every_target_is_phony():
    phony = re.search(r"^\.PHONY:(.*)$", MAKEFILE.read_text(), re.MULTILINE)
    assert phony
    assert set(TARGETS) <= set(phony.group(1).split())


def test_verify_runs_the_gate(repo: Path):
    assert "./scripts/verify.sh" in make(repo, "-n", "verify").stdout


def test_serve_runs_the_admission_service(repo: Path):
    result = make(repo, "-n", "serve")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "uv run --locked python -m lab_serving.admission\n"


@pytest.mark.parametrize("target", ["up", "down", "clean"])
def test_ws_is_required(repo: Path, target: str):
    result = make(repo, target)
    assert result.returncode != 0
    assert "WS is required, e.g. make up WS=00" in result.stderr


def test_up_ws00_with_obs(repo: Path):
    result = make(repo, "-n", "up", "WS=00", "OBS=1")
    assert result.returncode == 0, result.stderr
    [cmd] = compose_lines(result.stdout)
    for part in [
        "--env-file .env",
        "-f deploy/compose/base.yaml",
        "-f deploy/compose/obs.yaml",
        "--profile obs",
    ]:
        assert part in cmd
    assert cmd.endswith("up -d --wait")


@pytest.mark.parametrize(
    ("target", "obs", "profiles"),
    [
        ("up", "1", ["obs"]),
        ("up", "gpu", ["obs", "obs-gpu"]),
        ("down", "1", ["obs", "obs-gpu"]),
        ("down", "gpu", ["obs", "obs-gpu"]),
        ("clean", "1", ["obs", "obs-gpu"]),
        ("up", "0", []),
        ("down", "", []),
    ],
)
def test_the_gpu_exporter_starts_only_with_obs_gpu(
    repo: Path, target: str, obs: str, profiles: list[str]
):
    [cmd] = compose_lines(make(repo, "-n", target, "WS=00", f"OBS={obs}").stdout)
    assert re.findall(r"--profile (\S+)", cmd) == profiles
    assert ("obs.yaml" in cmd) is bool(profiles)


def test_up_ws00_without_obs(repo: Path):
    result = make(repo, "-n", "up", "WS=00")
    assert result.returncode == 0, result.stderr
    [cmd] = compose_lines(result.stdout)
    assert "--env-file .env" in cmd
    assert "-f deploy/compose/base.yaml" in cmd
    assert "obs.yaml" not in cmd
    assert "--profile obs" not in cmd


@pytest.mark.parametrize(("target", "suffix"), [("down", " down"), ("clean", " down -v")])
def test_down_and_clean_ws00(repo: Path, target: str, suffix: str):
    result = make(repo, "-n", target, "WS=00")
    assert result.returncode == 0, result.stderr
    [cmd] = compose_lines(result.stdout)
    assert "-f deploy/compose/base.yaml" in cmd
    assert cmd.endswith(suffix)


def test_other_ws_uses_its_compose_file(repo: Path):
    (repo / "07-example").mkdir()
    (repo / "07-example" / "compose.yaml").write_text("services: {}\n")
    result = make(repo, "-n", "up", "WS=07")
    assert result.returncode == 0, result.stderr
    [cmd] = compose_lines(result.stdout)
    assert "--env-file .env -f 07-example/compose.yaml" in cmd
    assert "base.yaml" not in cmd


def test_other_ws_without_compose_file_fails(repo: Path):
    result = make(repo, "up", "WS=07")
    assert result.returncode != 0
    assert "no compose.yaml for workstream 07 yet" in result.stderr


def test_missing_env_file_fails(repo: Path):
    (repo / ".env").unlink()
    result = make(repo, "up", "WS=00")
    assert result.returncode != 0
    assert "cp .env.example .env" in result.stderr
    assert "docker compose" not in result.stdout


def test_test_deps(repo: Path):
    up = make(repo, "-n", "test-deps").stdout
    assert "docker compose -f deploy/compose/test.yaml up -d --wait" in up
    down = make(repo, "-n", "test-deps-down").stdout
    assert "docker compose -f deploy/compose/test.yaml down" in down


def test_s3_live_starts_runs_and_always_tears_down(repo: Path):
    out = make(repo, "-n", "test-s3-live").stdout
    up = out.index("docker compose -f deploy/compose/test-s3.yaml up -d --wait")
    run = out.index("pytest lib/live/tests")
    down = out.index("docker compose -f deploy/compose/test-s3.yaml down -v")
    assert up < run < down
    assert "S3_ENDPOINT=http://127.0.0.1:57070" in out
    assert out.rstrip().endswith("exit $status")


def test_bench_runs_the_sweep_against_the_local_service(repo: Path):
    result = make(repo, "-n", "bench", "WS=01")
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "uv run --locked python -m lab_serving.bench --url http://127.0.0.1:8080"
        " --out 01-inference-serving/results/\n"
    )


@pytest.mark.parametrize("args", [(), ("WS=",), ("WS=00",), ("WS=02",), ("WS=base",)])
def test_bench_refuses_other_workstreams(repo: Path, args: tuple[str, ...]):
    result = make(repo, "-n", "bench", *args)
    assert result.returncode != 0
    assert "WS must be 01, e.g. make bench WS=01" in result.stderr
    assert result.stdout == ""


EVALS = "uv run --locked python -m lab_evals"
EVALS_LANGFUSE = "uv run --locked --package lab-evals --extra langfuse python -m lab_evals"
# Several options, one with a value that starts with "-" and one of shell quoting.
EVAL_ARGS = "02-evals/results/20260304T050607Z-small.json --cases '02-evals/my cases' --limit 5"


def eval_command(command: str) -> str:
    return f"{EVALS_LANGFUSE if command == 'push' else EVALS} {command}"


@pytest.mark.parametrize("command", EVAL_COMMANDS)
def test_an_eval_target_without_args_runs_only_its_command(repo: Path, command: str):
    result = make(repo, "-n", f"eval-{command}")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{eval_command(command)}\n"


@pytest.mark.parametrize("command", EVAL_COMMANDS)
def test_an_eval_target_passes_args_on_unquoted(repo: Path, command: str):
    result = make(repo, "-n", f"eval-{command}", f"ARGS={EVAL_ARGS}")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{eval_command(command)} {EVAL_ARGS}\n"


@pytest.mark.parametrize("command", EVAL_COMMANDS)
def test_an_eval_target_needs_neither_ws_nor_env(repo: Path, command: str):
    (repo / ".env").unlink()
    result = make(repo, "-n", f"eval-{command}", "WS=02")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{eval_command(command)}\n"


@pytest.mark.parametrize("command", EVAL_COMMANDS)
def test_an_eval_target_is_in_help(repo: Path, command: str):
    out = make(repo, "help").stdout
    [line] = [line for line in out.splitlines() if line.split()[:1] == [f"eval-{command}"]]
    assert len(line.split()) > 1


def test_eval_gate_help_names_its_exit_codes(repo: Path):
    out = make(repo, "help").stdout
    [line] = [line for line in out.splitlines() if line.split()[:1] == ["eval-gate"]]
    assert "0 pass, 1 fail, 3 can't tell" in line


@pytest.mark.parametrize(("exit_code", "make_code"), [(0, 0), (1, 2), (3, 2)])
def test_eval_gate_runs_the_gate_and_keeps_its_exit_code_visible(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, exit_code: int, make_code: int
):
    # A fake uv on PATH: logs its args, one per line, and exits with the gate's code.
    bin_dir = tmp_path_factory.mktemp("bin")
    fake = bin_dir / "uv"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{bin_dir}/args"\nexit {exit_code}\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = make(repo, "eval-gate", f"ARGS={EVAL_ARGS}", env=env)
    assert result.returncode == make_code, result.stderr
    assert (bin_dir / "args").read_text().splitlines() == [
        *EVALS.split()[1:],
        "gate",
        "02-evals/results/20260304T050607Z-small.json",
        "--cases",
        "02-evals/my cases",
        "--limit",
        "5",
    ]
    # make names the command's own code, so can't tell (3) stays apart from fail (1).
    assert (f"Error {exit_code}" in result.stderr) is (exit_code != 0)


ROOT = MAKEFILE.parent
PRESETS = ROOT / "deploy" / "env"
BACKENDS = ["fake", "gpu", "ec2"]
PRESET_NAMES = [*(f"local-{name}.env" for name in BACKENDS), "aws-ec2.env", "aws-bedrock.env"]
PRESET_HEADER = "# This file is committed, so it must hold no secrets."
COMPOSE_01 = "01-inference-serving/compose.yaml"


@pytest.fixture
def serving(repo: Path) -> Path:
    """The temp copy with the real presets, and a compose file for 01 and for 07."""
    shutil.copytree(PRESETS, repo / "deploy" / "env")
    for name in (COMPOSE_01, "07-example/compose.yaml"):
        (repo / name).parent.mkdir()
        (repo / name).write_text("services: {}\n")
    return repo


def compose_command(repo: Path, *args: str, backend_env: str | None = None) -> str:
    """The one docker command `make -n` prints. BACKEND in the caller's shell never counts."""
    env = {k: v for k, v in os.environ.items() if k != "BACKEND"}
    if backend_env is not None:
        env["BACKEND"] = backend_env
    result = make(repo, "-n", *args, env=env)
    assert result.returncode == 0, result.stderr
    [command] = [line for line in result.stdout.splitlines() if "docker" in line]
    return command


def up_command(backend: str, profiles: str) -> str:
    return (
        f"docker compose --env-file deploy/env/local-{backend}.env --env-file .env"
        f" -f {COMPOSE_01} {profiles} up -d --wait"
    )


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((), up_command("fake", "--profile serving")),
        (("BACKEND=fake",), up_command("fake", "--profile serving")),
        (("BACKEND=gpu",), up_command("gpu", "--profile serving --profile vllm")),
        (("BACKEND=ec2",), up_command("ec2", "--profile serving")),
    ],
)
def test_up_ws01_reads_the_preset_before_env(serving: Path, args: tuple[str, ...], expected: str):
    assert compose_command(serving, "up", "WS=01", *args) == expected


def test_backend_can_come_from_the_environment(serving: Path):
    command = compose_command(serving, "up", "WS=01", backend_env="ec2")
    assert command == up_command("ec2", "--profile serving")


VLLM_HERE = "LAB_INFERENCE_BACKEND=vllm\nLAB_VLLM_BASE_URL=http://vllm:8000\n"


@pytest.mark.parametrize(
    ("backend", "preset", "starts_vllm"),
    [
        ("gpu", "LAB_INFERENCE_BACKEND=bedrock\n", False),
        ("gpu", "LAB_INFERENCE_BACKEND=bedrock\nLAB_VLLM_BASE_URL=http://vllm:8000\n", False),
        ("gpu", "LAB_INFERENCE_BACKEND=vllm\n", False),
        ("gpu", VLLM_HERE.replace("//vllm:", "//vllm.example.invalid:"), False),
        ("gpu", VLLM_HERE.replace("LAB_", "# LAB_"), False),
        ("gpu", f"{VLLM_HERE}LAB_INFERENCE_BACKEND=fake\n", False),
        ("gpu", "", False),
        ("fake", VLLM_HERE, True),
    ],
)
def test_the_vllm_profile_follows_the_file_not_the_name(
    serving: Path, backend: str, preset: str, starts_vllm: bool
):
    (serving / "deploy" / "env" / f"local-{backend}.env").write_text(preset)
    # .env never adds the profile: only the preset itself does.
    (serving / ".env").write_text(VLLM_HERE)
    command = compose_command(serving, "up", "WS=01", f"BACKEND={backend}")
    profiles = "--profile serving --profile vllm" if starts_vllm else "--profile serving"
    assert command == up_command(backend, profiles)


@pytest.mark.parametrize(
    "backend",
    [
        "nonexistent",
        "../x",
        "",
        " ",
        "fake gpu",
        "fake x",
        "%",
        "*",
        "local-fake",
        "$(shell touch pwned)",
        "$(WS:01=fake)",  # One word, which make would expand to "fake".
        "'; touch pwned; '",
    ],
)
def test_up_refuses_an_unknown_backend(serving: Path, backend: str):
    (serving / "deploy" / "x.env").write_text(VLLM_HERE)
    for flags in ([], ["-n"]):
        result = make(serving, *flags, "up", "WS=01", f"BACKEND={backend}")
        assert result.returncode != 0
        assert "unknown BACKEND" in result.stderr
        listed = result.stderr.split("use one of: ")[1].split(".  Stop.")[0]
        assert sorted(listed.split()) == sorted(BACKENDS)
        assert result.stdout == ""
    assert not (serving / "pwned").exists()


def test_bedrock_is_not_a_local_backend(serving: Path):
    # Local containers never get real AWS keys (#215), so Bedrock can't answer them. make
    # refuses before Docker starts, and names the presets that work.
    for flags in ([], ["-n"]):
        result = make(serving, *flags, "up", "WS=01", "BACKEND=bedrock")
        assert result.returncode != 0
        assert "unknown BACKEND 'bedrock': use one of: ec2 fake gpu" in result.stderr
        assert result.stdout == ""
    assert (serving / "deploy" / "env" / "aws-bedrock.env").exists()


@pytest.mark.parametrize("backend", [None, *BACKENDS, "nonexistent", ""])
@pytest.mark.parametrize(("target", "suffix"), [("down", "down"), ("clean", "down -v")])
def test_down_and_clean_ws01_pass_every_profile(
    serving: Path, target: str, suffix: str, backend: str | None
):
    args = [] if backend is None else [f"BACKEND={backend}"]
    assert compose_command(serving, target, "WS=01", *args) == (
        f"docker compose --env-file .env -f {COMPOSE_01} --profile serving --profile vllm {suffix}"
    )


@pytest.mark.parametrize("args", [(), ("BACKEND=gpu",), ("BACKEND=nonexistent",)])
@pytest.mark.parametrize(
    ("ws", "files"),
    [
        (("WS=00",), "-p ai-systems-lab -f deploy/compose/base.yaml"),
        (
            ("WS=00", "OBS=1"),
            "-p ai-systems-lab -f deploy/compose/base.yaml"
            " -f deploy/compose/obs.yaml --profile obs",
        ),
        (("WS=07",), "-f 07-example/compose.yaml"),
    ],
)
@pytest.mark.parametrize(
    ("target", "suffix"), [("up", "up -d --wait"), ("down", "down"), ("clean", "down -v")]
)
def test_backend_changes_nothing_for_other_workstreams(
    serving: Path, target: str, suffix: str, ws: tuple[str, ...], files: str, args: tuple[str, ...]
):
    command = compose_command(serving, target, *ws, *args)
    if "OBS=1" in ws and target != "up":
        files += " --profile obs-gpu"  # or a running GPU exporter would be left behind
    assert command == f"docker compose --env-file .env {files} {suffix}"


def preset_variables(name: str) -> dict[str, str]:
    """The variables a preset sets. Every other line must be blank or a comment."""
    lines = (PRESETS / name).read_text().splitlines()
    pairs = [line.split("=", 1) for line in lines if line and not line.startswith("#")]
    assert all(len(pair) == 2 for pair in pairs), f"{name} has a line that sets nothing"
    assert len({key for key, _ in pairs}) == len(pairs), f"{name} sets a variable twice"
    return dict(pairs)


def test_the_presets_are_exactly_the_five_files():
    assert sorted(path.name for path in PRESETS.iterdir()) == sorted(PRESET_NAMES)


@pytest.mark.parametrize("name", PRESET_NAMES)
def test_preset_holds_only_known_settings_and_no_secrets(name: str):
    assert (PRESETS / name).read_text().startswith(PRESET_HEADER)
    # Fields with an alias, such as QUEUE_ENDPOINT, aren't read from LAB_<FIELD>.
    known = {
        f"LAB_{field}".upper()
        for field, info in ServingSettings.model_fields.items()
        if info.validation_alias is None
    }
    # Those of the vllm container, which compose.yaml puts into its command.
    compose = (ROOT / "01-inference-serving" / "compose.yaml").read_text()
    known |= set(re.findall(r"\$\{(LAB_ENGINE_\w+):-", compose))
    variables = preset_variables(name)
    assert variables
    assert set(variables) <= known
    for variable, value in variables.items():
        assert not re.search("PASSWORD|SECRET|ACCESS_KEY|API_KEY", variable)
        # Make and compose must read the same value, so no quotes, spaces or inline comments.
        assert re.fullmatch(r"[\w.:/-]+", value), variable


def test_presets_use_placeholders_for_what_only_the_user_knows():
    assert ".example.invalid:" in preset_variables("local-ec2.env")["LAB_VLLM_BASE_URL"]
    assert preset_variables("aws-bedrock.env")["LAB_BEDROCK_MODEL_ID"] == "example.text-model-v1:0"


@pytest.mark.parametrize("name", ["aws-ec2.env", "aws-bedrock.env"])
def test_aws_presets_leave_out_what_terraform_sets(name: str):
    ecs = (ROOT / "deploy" / "terraform" / "01-app" / "ecs.tf").read_text()
    set_by_terraform = set(re.findall(r"^\s*(LAB_\w+)\s*=", ecs, re.MULTILINE))
    assert {"LAB_INFERENCE_BACKEND", "LAB_VLLM_BASE_URL"} <= set_by_terraform
    assert not set(preset_variables(name)) & set_by_terraform


@pytest.mark.parametrize("name", PRESET_NAMES)
def test_git_does_not_ignore_the_presets(name: str):
    # --no-index, because git never reports a tracked file as ignored.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", f"deploy/env/{name}"],
        cwd=ROOT,
        env=env | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        check=False,
    )
    assert result.returncode == 1  # 0 means ignored, 128 means git failed


def recipes_by_target() -> dict[str, list[str]]:
    recipes: dict[str, list[str]] = {}
    current = None
    for line in MAKEFILE.read_text().splitlines():
        if line.startswith("\t") and current:
            recipes[current].append(line)
        elif m := re.match(r"^([a-z][a-z0-9-]*):", line):
            current = m.group(1)
            recipes[current] = []
        elif line and not line.startswith("#"):
            current = None
    return recipes


def test_no_terraform_or_aws_invocations():
    recipes = recipes_by_target()
    assert set(TARGETS) <= set(recipes)
    other = {t: lines for t, lines in recipes.items() if not t.startswith("tf-")}
    assert not [line for lines in other.values() for line in lines if "terraform" in line]
    assert {t for t, lines in other.items() for line in lines if "aws " in line} == {"push"}


TF_TARGETS = ["tf-plan", "tf-apply", "tf-destroy"]


def tf_root(repo: Path, name: str, inputs: tuple[str, ...] = ("backend.hcl", "terraform.tfvars")):
    root = repo / "deploy" / "terraform" / name
    root.mkdir(parents=True)
    for f in inputs:
        (root / f).write_text("fake = 1\n")
    return root


def tf_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.startswith("terraform")]


def test_tf_plan_ws_base(repo: Path):
    tf_root(repo, "base")
    result = make(repo, "-n", "tf-plan", "WS=base")
    assert result.returncode == 0, result.stderr
    assert tf_lines(result.stdout) == [
        "terraform -chdir=deploy/terraform/base init -backend-config=backend.hcl -input=false",
        "terraform -chdir=deploy/terraform/base plan -out=tfplan",
    ]


def test_tf_plan_numbered_ws(repo: Path):
    tf_root(repo, "07-example")
    result = make(repo, "-n", "tf-plan", "WS=07")
    assert result.returncode == 0, result.stderr
    assert all(
        line.startswith("terraform -chdir=deploy/terraform/07-example ")
        for line in tf_lines(result.stdout)
    )
    assert len(tf_lines(result.stdout)) == 2


@pytest.mark.parametrize("target", TF_TARGETS)
def test_tf_ws_is_required(repo: Path, target: str):
    result = make(repo, "-n", target)
    assert result.returncode != 0
    assert "WS is required, e.g. make tf-plan WS=base" in result.stderr
    assert "terraform" not in result.stdout


@pytest.mark.parametrize("target", TF_TARGETS)
def test_tf_unknown_ws_fails(repo: Path, target: str):
    tf_root(repo, "base")
    result = make(repo, "-n", target, "WS=07")
    assert result.returncode != 0
    assert "no single Terraform root deploy/terraform/07-* for workstream 07" in result.stderr
    assert "terraform" not in result.stdout


def test_tf_ambiguous_numbered_ws_fails(repo: Path):
    tf_root(repo, "07-one")
    tf_root(repo, "07-two")
    result = make(repo, "-n", "tf-plan", "WS=07")
    assert result.returncode != 0
    assert "no single Terraform root deploy/terraform/07-* for workstream 07" in result.stderr


@pytest.mark.parametrize("target", TF_TARGETS)
@pytest.mark.parametrize("missing", ["backend.hcl", "terraform.tfvars"])
def test_tf_missing_input_names_the_example(repo: Path, target: str, missing: str):
    root = tf_root(repo, "base")
    (root / "tfplan").write_text("fake plan\n")
    (root / missing).unlink()
    result = make(repo, "-n", target, "WS=base")
    assert result.returncode != 0
    assert f"missing deploy/terraform/base/{missing}" in result.stderr
    assert f"deploy/terraform/base/{missing}.example" in result.stderr
    assert "terraform" not in result.stdout


def test_tf_apply_without_saved_plan_fails(repo: Path):
    tf_root(repo, "base")
    result = make(repo, "-n", "tf-apply", "WS=base")
    assert result.returncode != 0
    assert (
        "no saved plan deploy/terraform/base/tfplan: run make tf-plan WS=base first"
        in result.stderr
    )
    assert "terraform" not in result.stdout


def test_tf_apply_applies_only_the_saved_plan_then_removes_it(repo: Path):
    root = tf_root(repo, "base")
    (root / "tfplan").write_text("fake plan\n")
    result = make(repo, "-n", "tf-apply", "WS=base")
    assert result.returncode == 0, result.stderr
    [cmd] = tf_lines(result.stdout)
    assert cmd.startswith("terraform -chdir=deploy/terraform/base apply tfplan;")
    assert "rm -f deploy/terraform/base/tfplan" in cmd
    assert cmd.endswith("exit $status")


@pytest.mark.parametrize("exit_code", [0, 1])
def test_tf_apply_removes_the_used_plan(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, exit_code: int
):
    # A fake terraform on PATH: records its args and exits with exit_code. No real terraform runs.
    bin_dir = tmp_path_factory.mktemp("bin")
    fake = bin_dir / "terraform"
    fake.write_text(f'#!/bin/sh\necho "$@" > "{bin_dir}/args"\nexit {exit_code}\n')
    fake.chmod(0o755)
    root = tf_root(repo, "base")
    (root / "tfplan").write_text("fake plan\n")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = make(repo, "tf-apply", "WS=base", env=env)
    assert (result.returncode == 0) == (exit_code == 0), result.stderr
    assert (bin_dir / "args").read_text().split() == [
        "-chdir=deploy/terraform/base",
        "apply",
        "tfplan",
    ]
    assert not (root / "tfplan").exists()
    again = make(repo, "tf-apply", "WS=base", env=env)
    assert again.returncode != 0
    assert "no saved plan" in again.stderr


def test_tf_destroy_keeps_confirmation(repo: Path):
    tf_root(repo, "base")
    result = make(repo, "-n", "tf-destroy", "WS=base")
    assert result.returncode == 0, result.stderr
    assert tf_lines(result.stdout)[-1] == "terraform -chdir=deploy/terraform/base destroy"


SCRIPT_CMD = "uv run --locked python scripts/tf_layers.py"
APP_DIR = "deploy/terraform/07-app"


@pytest.fixture
def layered(repo: Path) -> Path:
    """Stage 07 in two layers, each with its inputs and a saved plan."""
    for name in ("07-data", "07-app"):
        (tf_root(repo, name) / "tfplan").write_text("fake plan\n")
    return repo


def test_tf_plan_layer_hands_off_first(layered: Path):
    result = make(layered, "-n", "tf-plan", "WS=07", "LAYER=app")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"{SCRIPT_CMD} handoff 07 app",
        f"terraform -chdir={APP_DIR} init -backend-config=backend.hcl -input=false",
        f"terraform -chdir={APP_DIR} plan -out=tfplan",
    ]


def test_tf_destroy_layer_checks_then_hands_off_first(layered: Path):
    result = make(layered, "-n", "tf-destroy", "WS=07", "LAYER=app")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"{SCRIPT_CMD} check-destroy 07 app",
        f"{SCRIPT_CMD} handoff 07 app",
        f"terraform -chdir={APP_DIR} init -backend-config=backend.hcl -input=false",
        f"terraform -chdir={APP_DIR} destroy",
    ]


def test_tf_apply_layer_runs_only_the_saved_plan(layered: Path):
    result = make(layered, "-n", "tf-apply", "WS=07", "LAYER=app")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"terraform -chdir={APP_DIR} apply tfplan; status=$?; rm -f {APP_DIR}/tfplan; exit $status"
    ]


@pytest.mark.parametrize("ws", ["base", "07"])
@pytest.mark.parametrize("target", TF_TARGETS)
def test_tf_without_layer_never_runs_the_layer_script(repo: Path, target: str, ws: str):
    root = tf_root(repo, "base" if ws == "base" else "07-example")
    (root / "tfplan").write_text("fake plan\n")
    result = make(repo, "-n", target, f"WS={ws}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == tf_lines(result.stdout)


@pytest.mark.parametrize("target", TF_TARGETS)
@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ("WS=07",),
            "no single Terraform root deploy/terraform/07-* for workstream 07: "
            "set LAYER to one of: app data",
        ),
        (("WS=07", "LAYER=web"), "no Terraform root deploy/terraform/07-web"),
        (("WS=07", "LAYER=*"), "no Terraform root deploy/terraform/07-*"),
        (("WS=base", "LAYER=app"), "LAYER can't be used with WS=base"),
        (("LAYER=app",), "WS is required"),
    ],
)
def test_tf_layer_errors_run_no_terraform(
    layered: Path, target: str, args: tuple[str, ...], message: str
):
    tf_root(layered, "base")
    result = make(layered, "-n", target, *args)
    assert result.returncode != 0
    assert message in result.stderr
    assert result.stdout == ""


def test_tf_stage_without_roots_does_not_suggest_layers(repo: Path):
    result = make(repo, "-n", "tf-plan", "WS=07")
    assert result.returncode != 0
    assert "set LAYER" not in result.stderr


def test_tf_apply_layer_without_saved_plan_names_the_layer(layered: Path):
    (layered / APP_DIR / "tfplan").unlink()
    result = make(layered, "-n", "tf-apply", "WS=07", "LAYER=app")
    assert result.returncode != 0
    assert (
        f"no saved plan {APP_DIR}/tfplan: run make tf-plan WS=07 LAYER=app first" in result.stderr
    )


@pytest.mark.parametrize(
    ("target", "failing", "expected"),
    [
        ("tf-plan", "handoff", ["handoff"]),
        ("tf-destroy", "check-destroy", ["check-destroy"]),
        ("tf-destroy", "handoff", ["check-destroy", "handoff"]),
    ],
)
def test_tf_layer_script_failure_stops_before_terraform(
    layered: Path,
    tmp_path_factory: pytest.TempPathFactory,
    target: str,
    failing: str,
    expected: list[str],
):
    # Fake uv and terraform on PATH: both log their args; uv fails for the `failing` command.
    bin_dir = tmp_path_factory.mktemp("bin")
    log = bin_dir / "calls"
    for name in ("uv", "terraform"):
        fake = bin_dir / name
        fake.write_text(
            f'#!/bin/sh\necho "{name} $*" >> "{log}"\n'
            f'case " $* " in *" {failing} "*) exit 1;; esac\n'
        )
        fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = make(layered, target, "WS=07", "LAYER=app", env=env)
    assert result.returncode != 0
    assert log.read_text().splitlines() == [f"{SCRIPT_CMD} {cmd} 07 app" for cmd in expected]


DESTROY_ALL = f"{SCRIPT_CMD} destroy-all"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("WS=01",), f"{DESTROY_ALL} 01"),
        (("WS=07",), f"{DESTROY_ALL} 07"),
        (("WS=01", "INCLUDE_BASE=1"), f"{DESTROY_ALL} 01 --include-base"),
        (("WS=01", "INCLUDE_BASE="), f"{DESTROY_ALL} 01"),
    ],
)
def test_tf_destroy_all_hands_the_stage_to_the_layer_script(
    repo: Path, args: tuple[str, ...], expected: str
):
    result = make(repo, "-n", "tf-destroy-all", *args)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [expected]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "WS is required, e.g. make tf-destroy-all WS=01"),
        (("WS=base",), "WS=base has no layers"),
        (("WS=01", "LAYER=app"), "LAYER can't be used with tf-destroy-all"),
        (("WS=01", "INCLUDE_BASE=yes"), "INCLUDE_BASE must be 1 or unset"),
        (("WS=01", "INCLUDE_BASE=0"), "INCLUDE_BASE must be 1 or unset"),
    ],
)
def test_tf_destroy_all_errors_run_nothing(repo: Path, args: tuple[str, ...], message: str):
    result = make(repo, "-n", "tf-destroy-all", *args)
    assert result.returncode != 0
    assert message in result.stderr
    assert result.stdout == ""


def test_tf_destroy_all_never_expands_include_base(repo: Path):
    marker = repo / "expanded"
    result = make(repo, "-n", "tf-destroy-all", "WS=01", f"INCLUDE_BASE=$(shell touch {marker})")
    assert result.returncode != 0
    assert not marker.exists()


@pytest.mark.parametrize("exit_code", [0, 1])
def test_tf_destroy_all_passes_the_answer_and_the_status_through(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, exit_code: int
):
    # A fake uv on PATH: logs its args and the line it reads from stdin, the person's answer.
    bin_dir = tmp_path_factory.mktemp("bin")
    fake = bin_dir / "uv"
    fake.write_text(
        f'#!/bin/sh\necho "uv $*" > "{bin_dir}/args"\nread -r answer\n'
        f'echo "$answer" > "{bin_dir}/answer"\nexit {exit_code}\n'
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        ["make", "--no-print-directory", "-C", str(repo), "tf-destroy-all", "WS=01"],
        input="yes\n",
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert (result.returncode == 0) == (exit_code == 0), result.stderr
    assert (bin_dir / "args").read_text().strip() == f"{DESTROY_ALL} 01"
    assert (bin_dir / "answer").read_text().strip() == "yes"


def test_no_auto_approve():
    assert "auto-approve" not in MAKEFILE.read_text()


def test_tfplan_is_git_ignored():
    gitignore = MAKEFILE.parent / ".gitignore"
    assert {"tfplan", "tfdestroy"} <= set(gitignore.read_text().splitlines())


REGISTRY = "000000000000.dkr.ecr.eu-west-1.amazonaws.com"
DOCKERFILE = "01-inference-serving/services/serving/Dockerfile"
FAKE_PASSWORD = "fake-ecr-password-not-real"
FAKE_DIGEST = f"{REGISTRY}/ai-systems-lab/serving@sha256:{'0' * 64}"


class PushRepo:
    """A clean git repository holding the Makefile, with fake docker and aws first on PATH.

    The fakes append each call to `log` and fail when the call starts with FAKE_FAIL. `docker login`
    reads the password to its end before it logs, so the order of the pipe's two calls is fixed.
    """

    def __init__(self, root: Path, bin_dir: Path):
        self.root = root
        self.log = bin_dir / "calls"
        self.stdin = bin_dir / "stdin"
        # A hook's GIT_DIR would point git at the real repository; a user's config could hide files.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(root.resolve().parent),
            "LAB_ECR_REGISTRY": REGISTRY,
            "AWS_PROFILE": "fake-profile",
        }
        fail = (
            f'echo "$call" >> "{self.log}"\n'
            'case "$call" in "${FAKE_FAIL:-none}"*) exit 1;; esac\n'
        )
        fakes = {
            "docker": f'case "$call" in "docker login"*) cat > "{self.stdin}";; esac\n{fail}'
            f'case "$call" in "docker inspect"*) echo "{FAKE_DIGEST}";; esac\n',
            "aws": f'{fail}echo "{FAKE_PASSWORD}"\n',
        }
        for name, body in fakes.items():
            (bin_dir / name).write_text(f'#!/bin/sh\ncall="{name} $*"\n{body}')
            (bin_dir / name).chmod(0o755)

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=Fake", "-c", "user.email=fake@example.com"]
        return subprocess.run(
            ["git", "-C", str(self.root), *identity, *args],
            capture_output=True,
            text=True,
            check=True,
            env=self.env,
        ).stdout.strip()

    def push(self, *args: str, ws: str | None = "01") -> subprocess.CompletedProcess[str]:
        ws_args = [] if ws is None else [f"WS={ws}"]
        return make(self.root, *args, "push", *ws_args, env=self.env)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def image(self) -> str:
        return f"{REGISTRY}/ai-systems-lab/serving:{self.git('rev-parse', '--short=12', 'HEAD')}"


@pytest.fixture
def push_repo(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> PushRepo:
    shutil.copy(MAKEFILE, tmp_path / "Makefile")
    dockerfile = tmp_path / DOCKERFILE
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text("FROM scratch\n")
    repo = PushRepo(tmp_path, tmp_path_factory.mktemp("bin"))
    repo.git("init", "-q")
    repo.git("add", ".")
    repo.git("commit", "-q", "-m", "fake")
    return repo


def test_push_dry_run_prints_exactly_the_four_commands(push_repo: PushRepo):
    result = push_repo.push("-n")
    assert result.returncode == 0, result.stderr
    image = push_repo.image()
    assert re.fullmatch(r".*:[0-9a-f]{12}", image)
    assert result.stdout.splitlines() == [
        f"docker build --platform linux/amd64 -f {DOCKERFILE} -t {image} .",
        "aws ecr get-login-password --region eu-west-1"
        f" | docker login --username AWS --password-stdin {REGISTRY}",
        f"docker push {image}",
        f"docker inspect --format '{{{{index .RepoDigests 0}}}}' {image}",
    ]
    assert "latest" not in result.stdout
    assert push_repo.calls() == []


def push_calls(image: str) -> list[str]:
    return [
        f"docker build --platform linux/amd64 -f {DOCKERFILE} -t {image} .",
        "aws ecr get-login-password --region eu-west-1",
        f"docker login --username AWS --password-stdin {REGISTRY}",
        f"docker push {image}",
        f"docker inspect --format {{{{index .RepoDigests 0}}}} {image}",
    ]


def test_push_prints_the_digest_and_never_the_password(push_repo: PushRepo):
    result = push_repo.push()
    assert result.returncode == 0, result.stderr
    assert push_repo.calls() == push_calls(push_repo.image())
    assert result.stdout.splitlines()[-1] == FAKE_DIGEST
    assert push_repo.stdin.read_text() == f"{FAKE_PASSWORD}\n"
    assert FAKE_PASSWORD not in result.stdout + result.stderr + push_repo.log.read_text()


@pytest.mark.parametrize(
    ("failing", "ran"),
    [
        ("docker build", 1),
        ("aws ecr", 3),  # both sides of the pipe start
        ("docker login", 3),
        ("docker push", 4),
        ("docker inspect", 5),
    ],
)
def test_push_stops_at_the_first_failure(push_repo: PushRepo, failing: str, ran: int):
    push_repo.env["FAKE_FAIL"] = failing
    result = push_repo.push()
    assert result.returncode != 0
    assert push_repo.calls() == push_calls(push_repo.image())[:ran]


def assert_push_refused(push_repo: PushRepo, message: str, ws: str | None = "01"):
    for flags in ([], ["-n"]):
        result = push_repo.push(*flags, ws=ws)
        assert result.returncode != 0
        assert message in result.stderr
        assert result.stdout == ""
        assert push_repo.calls() == []


@pytest.mark.parametrize("ws", [None, "", "00", "02", "1", "base", "01 02"])
def test_push_refuses_other_workstreams(push_repo: PushRepo, ws: str | None):
    assert_push_refused(push_repo, "WS must be 01", ws=ws)


@pytest.mark.parametrize("name", ["LAB_ECR_REGISTRY", "AWS_PROFILE"])
@pytest.mark.parametrize("value", [None, ""])
def test_push_requires_its_variables(push_repo: PushRepo, name: str, value: str | None):
    del push_repo.env[name]
    if value is not None:
        push_repo.env[name] = value
    assert_push_refused(push_repo, f"{name} is required")


@pytest.mark.parametrize(
    "registry",
    [
        REGISTRY[1:],
        f"0{REGISTRY}",
        f"https://{REGISTRY}",
        f"{REGISTRY}/",
        f"{REGISTRY}/ai-systems-lab",
        f"{REGISTRY}:latest",
        f"{REGISTRY}.cn",
        f"{REGISTRY} ",
        f"{REGISTRY}\nexample.com",
        REGISTRY.replace("eu-west-1", ""),
        REGISTRY.replace("eu-west-1", "EU-WEST-1"),
        REGISTRY.replace(".ecr.", "-ecr."),
        REGISTRY.replace("eu-west-1", "'; touch pwned; '"),
        REGISTRY.replace("eu-west-1", "$(shell touch pwned)"),
        "registry.example.com",
    ],
)
def test_push_refuses_a_malformed_registry(push_repo: PushRepo, registry: str):
    push_repo.env["LAB_ECR_REGISTRY"] = registry
    assert_push_refused(
        push_repo,
        "LAB_ECR_REGISTRY must be <12 digits>.dkr.ecr.<region>.amazonaws.com with nothing after it",
    )
    assert not (push_repo.root / "pwned").exists()


def test_push_refuses_without_the_dockerfile(push_repo: PushRepo):
    push_repo.git("rm", "-q", DOCKERFILE)
    push_repo.git("commit", "-q", "--allow-empty", "-m", "no dockerfile")
    assert_push_refused(push_repo, f"missing {DOCKERFILE}")


@pytest.mark.parametrize("change", ["modified", "staged", "untracked", "untracked-hidden"])
def test_push_refuses_a_dirty_tree(push_repo: PushRepo, change: str):
    if change.startswith("untracked"):
        new = push_repo.root / "01-inference-serving" / "src" / "new.py"
        new.parent.mkdir()
        new.write_text("")
    else:
        (push_repo.root / DOCKERFILE).write_text("FROM scratch\nUSER 1000\n")
    if change == "staged":
        push_repo.git("add", ".")
    if change == "untracked-hidden":
        push_repo.git("config", "status.showUntrackedFiles", "no")
    assert_push_refused(push_repo, "the git tree is dirty")


def test_push_refuses_outside_a_git_repository(push_repo: PushRepo):
    shutil.rmtree(push_repo.root / ".git")
    assert_push_refused(push_repo, "not a git repository")


EVAL_CMD = "autoloop eval --publish --pr"
JEV_CMD = "autoloop jev-report --publish --pr"
FAKE_KEY = "fake-openrouter-key-not-real"
JEV_SKIP_MSG = "skipping the Jev report"


def key_env(key: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "OPENROUTER_API_KEY"}
    if key is not None:
        env["OPENROUTER_API_KEY"] = key
    return env


def test_loop_report_is_in_help(repo: Path):
    out = make(repo, "help").stdout
    [line] = [line for line in out.splitlines() if line.split()[:1] == ["loop-report"]]
    assert "EVAL.md" in line
    assert "JEV.md" in line


def test_loop_report_with_key_publishes_eval_then_jev(repo: Path):
    result = make(repo, "-n", "loop-report", env=key_env(FAKE_KEY))
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert out.index(EVAL_CMD) < out.index(JEV_CMD)
    assert JEV_SKIP_MSG not in out
    assert FAKE_KEY not in out + result.stderr


@pytest.mark.parametrize("key", [None, "", "   "])
def test_loop_report_without_key_skips_jev(repo: Path, key: str | None):
    result = make(repo, "-n", "loop-report", env=key_env(key))
    assert result.returncode == 0, result.stderr
    assert EVAL_CMD in result.stdout
    assert "jev-report" not in result.stdout
    assert JEV_SKIP_MSG in result.stdout


def test_loop_report_key_with_make_syntax_is_not_expanded(repo: Path):
    # A key that looks like make syntax must neither run nor reach the recipe text.
    key = "$(error leaked)$(shell echo leaked)"
    result = make(repo, "-n", "loop-report", env=key_env(key))
    assert result.returncode == 0, result.stderr
    assert JEV_CMD in result.stdout
    assert "leaked" not in result.stdout + result.stderr


@pytest.mark.parametrize("key", [None, FAKE_KEY])
def test_loop_report_runs_from_repo_root_and_never_prints_the_key(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, key: str | None
):
    # A fake autoloop on PATH: logs its cwd and args, then exits 0. No real autoloop runs.
    bin_dir = tmp_path_factory.mktemp("bin")
    log = bin_dir / "calls"
    fake = bin_dir / "autoloop"
    fake.write_text(f'#!/bin/sh\necho "$(pwd -P) $*" >> "{log}"\n')
    fake.chmod(0o755)
    env = key_env(key)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    result = make(repo, "loop-report", env=env)
    assert result.returncode == 0, result.stderr
    root = repo.resolve()
    expected = [f"{root} eval --publish --pr"]
    if key:
        expected.append(f"{root} jev-report --publish --pr")
    else:
        assert JEV_SKIP_MSG in result.stderr
    assert log.read_text().splitlines() == expected
    assert FAKE_KEY not in result.stdout + result.stderr
