"""The root Makefile: targets, WS/OBS handling and stubs, checked with `make -n` in a temp copy."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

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
    "loop-report",
]
STUB_MSG = "not yet: arrives with workstream 01 / 00 Task 11"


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


def test_bench_stub_exits_1(repo: Path):
    result = make(repo, "bench", "WS=00")
    assert result.returncode == 2  # make reports a failed recipe (exit 1) as 2
    assert STUB_MSG in result.stderr
    assert "Error 1" in result.stderr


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


def test_no_auto_approve():
    assert "auto-approve" not in MAKEFILE.read_text()


def test_tfplan_is_git_ignored():
    gitignore = MAKEFILE.parent / ".gitignore"
    assert "tfplan" in gitignore.read_text().splitlines()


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
