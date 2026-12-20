"""tf_layers.py against a temporary repo and a fake terraform on PATH. No real terraform runs."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tf_layers.py"
_spec = importlib.util.spec_from_file_location("tf_layers", SCRIPT)
tfl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tfl)

EMPTY_STATE = {"format_version": "1.0"}
OLD_HANDOFF = '{"old": "handoff"}\n'
SECRET = "fake-secret-not-real"

# Logs its arguments, then replays <layer root name>.<subcommand>.{out,err,exit}.
FAKE_TERRAFORM = """#!/bin/sh
here=$(dirname "$0")
echo "$*" >> "$here/calls"
canned="$here/$(basename "${1#-chdir=}").$2"
if [ -f "$canned.out" ]; then cat "$canned.out"; fi
if [ -f "$canned.err" ]; then cat "$canned.err" >&2; fi
if [ -f "$canned.exit" ]; then exit "$(cat "$canned.exit")"; fi
"""


class Lab:
    """A temporary repo with stage 07 in three layers (net, data, app) and a fake terraform."""

    def __init__(self, root: Path, bin_dir: Path):
        self.root = root
        self.bin_dir = bin_dir
        (root / "deploy" / "terraform").mkdir(parents=True)
        self.layers_file.write_text('[workstreams]\n"07" = ["net", "data", "app"]\n')
        for layer in ("net", "data", "app"):
            self.dir(layer).mkdir()
            (self.dir(layer) / "backend.hcl").write_text("fake = 1\n")

    @property
    def layers_file(self) -> Path:
        return self.root / "deploy" / "terraform" / "layers.toml"

    @property
    def handoff_file(self) -> Path:
        return self.dir("app") / "upstream.auto.tfvars.json"

    def dir(self, layer: str) -> Path:
        return self.root / "deploy" / "terraform" / f"07-{layer}"

    def declare(self, *names: str) -> None:
        (self.dir("app") / "variables.tf").write_text(
            "".join(f'variable "{name}" {{\n  type = any\n}}\n\n' for name in names)
        )

    def canned(self, layer: str, command: str, out: object = "", err: str = "", code: int = 0):
        base = self.bin_dir / f"07-{layer}.{command}"
        Path(f"{base}.out").write_text(out if isinstance(out, str) else json.dumps(out))
        Path(f"{base}.err").write_text(err)
        Path(f"{base}.exit").write_text(str(code))

    def calls(self) -> list[str]:
        log = self.bin_dir / "calls"
        return log.read_text().splitlines() if log.exists() else []

    def run(self, command: str, layer: str, ws: str = "07") -> int:
        return tfl.main([command, ws, layer], self.root)


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Lab:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "terraform"
    fake.write_text(FAKE_TERRAFORM)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return Lab(tmp_path / "repo", bin_dir)


def output(value: object, sensitive: bool = False) -> dict:
    return {"sensitive": sensitive, "type": "dynamic", "value": value}


def init_and(command: str, *layers: str) -> list[str]:
    return [
        f"-chdir=deploy/terraform/07-{layer} {args}"
        for layer in layers
        for args in ("init -backend-config=backend.hcl -input=false", f"{command} -json")
    ]


# --- handoff ---------------------------------------------------------------------------------


@pytest.fixture
def applied(lab: Lab) -> Lab:
    """net and data are applied, app declares one output of each, and an old handoff exists."""
    lab.canned("net", "output", {"vpc_name": output("example-vpc"), "spare": output("x")})
    lab.canned("data", "output", {"bucket_name": output("example-bucket")})
    lab.declare("vpc_name", "bucket_name")
    lab.handoff_file.write_text(OLD_HANDOFF)
    return lab


def assert_handoff_fails(lab: Lab, capsys: pytest.CaptureFixture[str], *parts: str) -> None:
    assert lab.run("handoff", "app") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines()[-1].startswith("error: ")
    for part in parts:
        assert part in captured.err
    assert lab.handoff_file.read_text() == OLD_HANDOFF
    assert sorted(p.name for p in lab.dir("app").glob("upstream*")) == [lab.handoff_file.name]


def test_handoff_writes_exactly_the_declared_outputs_and_keeps_types(lab: Lab, capsys):
    net = {"zones": ["zone-one", "zone-two"], "names": {"b": "bee", "a": "ay"}, "extra": "unused"}
    data = {"bucket": "example-${bucket}", "port": 57432, "ratio": 0.25, "encrypted": True}
    lab.canned("net", "output", {k: output(v) for k, v in net.items()})
    lab.canned("data", "output", {k: output(v) for k, v in data.items()})
    lab.declare("zones", "names", "bucket", "port", "ratio", "encrypted", "typed_by_hand")

    assert lab.run("handoff", "app") == 0

    text = lab.handoff_file.read_text()
    written = json.loads(text)
    assert written == {k: v for k, v in (net | data).items() if k != "extra"}
    assert written["encrypted"] is True
    assert list(written) == sorted(written)
    assert list(written["names"]) == ["a", "b"]
    assert lab.calls() == init_and("output", "net", "data")

    captured = capsys.readouterr()
    for name in written:
        assert name in captured.out
    assert "extra" not in captured.out
    for value in ("zone-one", "bee", "example-", "57432", "0.25", "True", "true"):
        assert value not in captured.out + captured.err


def test_handoff_replaces_the_old_file(applied: Lab):
    assert applied.run("handoff", "app") == 0
    assert json.loads(applied.handoff_file.read_text()) == {
        "bucket_name": "example-bucket",
        "vpc_name": "example-vpc",
    }


def test_handoff_reads_only_the_layers_before_the_target(applied: Lab):
    (applied.dir("data") / "main.tf").write_text('variable "vpc_name" {}\n')
    assert applied.run("handoff", "data") == 0
    assert applied.calls() == init_and("output", "net")
    written = json.loads((applied.dir("data") / "upstream.auto.tfvars.json").read_text())
    assert written == {"vpc_name": "example-vpc"}


def test_handoff_finds_variables_in_every_tf_file_but_not_in_comments(applied: Lab):
    (applied.dir("app") / "variables.tf").write_text(
        '# variable "spare" {}\n'
        '/*\nvariable "spare" {}\n*/\n'
        'locals {\n  arn = "arn:aws:s3:::example/*"\n}\n'
        'variable "bucket_name" {}\n'
        'locals {\n  other = "example/*/"\n}\n'
    )
    (applied.dir("app") / "more.tf").write_text('variable "vpc_name" {\n  type = string\n}\n')
    (applied.dir("app") / "notes.txt").write_text('variable "spare" {}\n')
    assert applied.run("handoff", "app") == 0
    assert set(json.loads(applied.handoff_file.read_text())) == {"bucket_name", "vpc_name"}


def test_handoff_with_no_declared_output_writes_an_empty_object(applied: Lab):
    applied.declare("typed_by_hand")
    assert applied.run("handoff", "app") == 0
    assert json.loads(applied.handoff_file.read_text()) == {}


def test_first_layer_runs_no_terraform_and_writes_nothing(lab: Lab):
    before = sorted(lab.root.rglob("*"))
    assert lab.run("handoff", "net") == 0
    assert lab.calls() == []
    assert sorted(lab.root.rglob("*")) == before


def test_handoff_missing_upstream_backend_fails(applied: Lab, capsys):
    (applied.dir("data") / "backend.hcl").unlink()
    assert_handoff_fails(applied, capsys, "missing deploy/terraform/07-data/backend.hcl")
    assert applied.calls() == init_and("output", "net")


def test_handoff_from_an_unapplied_layer_names_the_commands_that_apply_it(applied: Lab, capsys):
    applied.canned("data", "output", {})
    assert_handoff_fails(
        applied,
        capsys,
        "07-data",
        "make tf-plan WS=07 LAYER=data",
        "make tf-apply WS=07 LAYER=data",
    )


def test_handoff_of_a_declared_sensitive_output_fails(applied: Lab, capsys):
    applied.canned("data", "output", {"bucket_name": output(SECRET, sensitive=True)})
    assert applied.run("handoff", "app") == 1
    captured = capsys.readouterr()
    assert "bucket_name" in captured.err
    assert "07-data" in captured.err
    assert SECRET not in captured.out + captured.err
    assert applied.handoff_file.read_text() == OLD_HANDOFF


def test_handoff_skips_an_undeclared_sensitive_output(applied: Lab, capsys):
    applied.canned(
        "data",
        "output",
        {"bucket_name": output("example-bucket"), "password": output(SECRET, sensitive=True)},
    )
    assert applied.run("handoff", "app") == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert "password" not in applied.handoff_file.read_text()
    assert SECRET not in applied.handoff_file.read_text()


def test_handoff_of_one_name_from_two_layers_fails(applied: Lab, capsys):
    applied.canned("data", "output", {"vpc_name": output("other-vpc")})
    assert_handoff_fails(applied, capsys, "vpc_name", "07-net", "07-data")


def test_undeclared_name_in_two_layers_is_fine(applied: Lab):
    applied.canned(
        "data", "output", {"bucket_name": output("example-bucket"), "spare": output("y")}
    )
    assert applied.run("handoff", "app") == 0


@pytest.mark.parametrize("command", ["init", "output"])
def test_handoff_passes_on_the_stderr_of_a_failed_terraform(applied: Lab, capsys, command: str):
    applied.canned("data", command, out=SECRET, err="fake backend failure\n", code=1)
    assert_handoff_fails(applied, capsys, "fake backend failure", "07-data")
    assert applied.calls()[-1].split()[1] == command


@pytest.mark.parametrize("out", ["", SECRET, f'["{SECRET}"]'])
def test_handoff_fails_on_unreadable_output_without_printing_it(applied: Lab, capsys, out: str):
    applied.canned("data", "output", out)
    assert applied.run("handoff", "app") == 1
    captured = capsys.readouterr()
    assert "07-data" in captured.err
    assert SECRET not in captured.out + captured.err
    assert applied.handoff_file.read_text() == OLD_HANDOFF


def test_missing_terraform_is_an_error(applied: Lab, capsys, monkeypatch):
    monkeypatch.setenv("PATH", str(applied.root))
    assert_handoff_fails(applied, capsys, "can't run terraform", "07-net")


def test_handoff_to_a_layer_without_a_root_fails(lab: Lab, capsys):
    lab.dir("app").joinpath("backend.hcl").unlink()
    lab.dir("app").rmdir()
    assert lab.run("handoff", "app") == 1
    assert "no Terraform root deploy/terraform/07-app" in capsys.readouterr().err
    assert lab.calls() == []


# --- check-destroy ---------------------------------------------------------------------------


def state(*modes: str, children: tuple[dict, ...] = ()) -> dict:
    return {
        "format_version": "1.0",
        "values": {"root_module": module(*modes, children=children)},
    }


def module(*modes: str, children: tuple[dict, ...] = ()) -> dict:
    resources = [{"mode": mode, "values": {"password": SECRET}} for mode in modes]
    return {"resources": resources, "child_modules": list(children)}


IN_USE = [
    pytest.param(state("managed", "managed", "data"), id="root"),
    pytest.param(
        state("data", children=(module("data", children=(module("managed", "managed"),)),)),
        id="nested",
    ),
]
NOT_IN_USE = [
    pytest.param(EMPTY_STATE, id="empty"),
    pytest.param(state("data", children=(module("data"),)), id="data-only"),
    pytest.param({"format_version": "1.0", "values": {"root_module": {}}}, id="outputs-only"),
]


@pytest.mark.parametrize("app_state", IN_USE)
def test_check_destroy_refuses_while_a_later_layer_has_resources(lab: Lab, capsys, app_state: dict):
    lab.canned("app", "show", app_state)
    lab.canned("data", "show", EMPTY_STATE)
    assert lab.run("check-destroy", "net") == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("error: deploy/terraform/07-app still has 2 resource(s)")
    assert "make tf-destroy WS=07 LAYER=app" in captured.err
    assert SECRET not in captured.out + captured.err
    assert lab.calls() == init_and("show", "app")  # last layer first


@pytest.mark.parametrize("app_state", NOT_IN_USE)
def test_check_destroy_passes_when_later_layers_hold_nothing_managed(lab: Lab, app_state: dict):
    lab.canned("app", "show", app_state)
    lab.canned("data", "show", EMPTY_STATE)
    assert lab.run("check-destroy", "net") == 0
    assert lab.calls() == init_and("show", "app", "data")


def test_check_destroy_checks_every_later_layer(lab: Lab, capsys):
    lab.canned("app", "show", EMPTY_STATE)
    lab.canned("data", "show", state("managed"))
    assert lab.run("check-destroy", "net") == 1
    assert "make tf-destroy WS=07 LAYER=data" in capsys.readouterr().err


def test_check_destroy_ignores_the_layer_itself_and_earlier_ones(lab: Lab):
    lab.canned("app", "show", EMPTY_STATE)
    assert lab.run("check-destroy", "data") == 0
    assert lab.calls() == init_and("show", "app")


def test_check_destroy_of_the_last_layer_runs_no_terraform(lab: Lab):
    assert lab.run("check-destroy", "app") == 0
    assert lab.calls() == []


def test_check_destroy_refuses_when_a_later_backend_is_missing(lab: Lab, capsys):
    (lab.dir("app") / "backend.hcl").unlink()
    assert lab.run("check-destroy", "data") == 1
    assert "missing deploy/terraform/07-app/backend.hcl" in capsys.readouterr().err
    assert lab.calls() == []


@pytest.mark.parametrize("command", ["init", "show"])
def test_check_destroy_refuses_when_terraform_fails(lab: Lab, capsys, command: str):
    lab.canned("app", "show", EMPTY_STATE)
    lab.canned("app", command, out=EMPTY_STATE, err="fake backend failure\n", code=1)
    assert lab.run("check-destroy", "data") == 1
    err = capsys.readouterr().err
    assert "fake backend failure" in err
    assert "07-app" in err.splitlines()[-1]


@pytest.mark.parametrize(
    "out",
    [
        "",
        SECRET,
        "[]",
        "{}",
        '{"format_version": "1.0", "values": null}',
        '{"format_version": "1.0", "values": {}}',
    ],
)
def test_check_destroy_refuses_a_state_it_cannot_read(lab: Lab, capsys, out: str):
    lab.canned("app", "show", out)
    assert lab.run("check-destroy", "data") == 1
    captured = capsys.readouterr()
    assert "07-app" in captured.err
    assert SECRET not in captured.out + captured.err


# --- layers.toml and arguments ---------------------------------------------------------------


@pytest.mark.parametrize("command", ["handoff", "check-destroy"])
@pytest.mark.parametrize(
    ("layers", "ws", "layer", "message"),
    [
        (None, "07", "app", "missing deploy/terraform/layers.toml"),
        ("[workstreams\n", "07", "app", "not valid TOML"),
        ("", "07", "app", "workstream 07 is not in"),
        ('[workstreams]\n"07" = "app"\n', "07", "app", "must be a list of layer names"),
        ('[workstreams]\n"07" = ["net", "app"]\n', "08", "app", "workstream 08 is not in"),
        ('[workstreams]\n"07" = ["net", "app"]\n', "07", "web", "layer web of workstream 07"),
    ],
)
def test_layers_file_errors(
    lab: Lab, capsys, command: str, layers: str | None, ws: str, layer: str, message: str
):
    if layers is None:
        lab.layers_file.unlink()
    else:
        lab.layers_file.write_text(layers)
    assert lab.run(command, layer, ws=ws) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ")
    assert message in err
    assert lab.calls() == []


@pytest.mark.parametrize("argv", [[], ["handoff", "07"], ["apply", "07", "app"]])
def test_bad_arguments_return_1_with_usage(lab: Lab, capsys, argv: list[str]):
    assert tfl.main(argv, lab.root) == 1
    assert capsys.readouterr().err.startswith("error: usage: tf_layers.py")


# --- as a command ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "error: usage: tf_layers.py"),
        # No stage 99 exists, so this stops at layers.toml, before any terraform command.
        (["check-destroy", "99", "data"], "layers.toml"),
    ],
)
def test_run_as_a_command_a_failure_is_the_exit_status(args, message):
    # The Makefile runs the file. If that did nothing, every destroy would look safe.
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 1
    assert message in result.stderr
    assert result.stdout == ""


# --- destroy-all -----------------------------------------------------------------------------

# Like FAKE_TERRAFORM, plus state: `plan -out=F` writes F, and a successful apply empties the
# layer's state, unless <root>.apply.keep exists.
FAKE_TERRAFORM_STATEFUL = """#!/bin/sh
here=$(dirname "$0")
echo "$*" >> "$here/calls"
dir="${1#-chdir=}"
name=$(basename "$dir")
canned="$here/$name.$2"
if [ -f "$canned.out" ]; then cat "$canned.out"; fi
if [ -f "$canned.err" ]; then cat "$canned.err" >&2; fi
code=0
if [ -f "$canned.exit" ]; then code=$(cat "$canned.exit"); fi
if [ "$code" = 0 ] && [ "$2" = plan ]; then
  for arg; do case "$arg" in -out=*) echo "fake plan" > "$dir/${arg#-out=}";; esac; done
fi
if [ "$code" = 0 ] && [ "$2" = apply ] && [ ! -f "$canned.keep" ]; then
  echo '{"format_version": "1.0"}' > "$here/$name.show.out"
fi
exit "$code"
"""
ORDER = ("app", "data", "net")
PLAN = "plan -destroy -input=false -out=tfdestroy"
APPLY = "apply -input=false tfdestroy"


@pytest.fixture
def stage(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> Lab:
    """Every layer of 07 holds resources and has its inputs; base exists too."""
    (lab.bin_dir / "terraform").write_text(FAKE_TERRAFORM_STATEFUL)
    base = lab.root / "deploy" / "terraform" / "base"
    base.mkdir()
    for directory in (*(lab.dir(layer) for layer in ORDER), base):
        (directory / "backend.hcl").write_text("fake = 1\n")
        (directory / "terraform.tfvars").write_text("fake = 1\n")
    for layer in (*ORDER, "base"):
        name = layer if layer == "base" else f"07-{layer}"
        Path(lab.bin_dir / f"{name}.show.out").write_text(json.dumps(state("managed", "managed")))
    lab.canned("net", "output", {"vpc_name": output("example-vpc")})
    lab.canned("data", "output", {"bucket_name": output("example-bucket")})
    lab.answers = []
    lab.prompts = []

    def fake_input(prompt: str) -> str:
        lab.prompts.append(prompt)
        if not lab.answers:
            raise EOFError
        return lab.answers.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    return lab


def destroy_all(lab: Lab, *extra: str) -> int:
    return tfl.main(["destroy-all", "07", *extra], lab.root)


def tf_steps(lab: Lab) -> list[str]:
    """The plan and apply calls only, as '<root> <args>'."""
    return [
        call.removeprefix("-chdir=deploy/terraform/")
        for call in lab.calls()
        if call.split()[1] in ("plan", "apply")
    ]


def plans_left(lab: Lab) -> list[Path]:
    return sorted((lab.root / "deploy" / "terraform").glob("*/tfdestroy"))


def test_destroy_all_plans_every_layer_asks_once_then_applies_last_first(stage: Lab, capsys):
    stage.answers = ["yes"]
    assert destroy_all(stage) == 0
    assert tf_steps(stage) == [
        *(f"07-{layer} {PLAN}" for layer in ORDER),
        *(f"07-{layer} {APPLY}" for layer in ORDER),
    ]
    assert stage.prompts == ["Type yes to destroy these layers: "]
    out = capsys.readouterr().out
    assert (
        "1. deploy/terraform/07-app\n  2. deploy/terraform/07-data\n  3. deploy/terraform/07-net"
        in out
    )
    assert "base is kept" in out
    assert not any("base" in call.split()[0] for call in stage.calls())
    assert plans_left(stage) == []


def test_destroy_all_never_auto_approves_and_never_runs_terraform_destroy(stage: Lab):
    stage.answers = ["yes"]
    assert destroy_all(stage, "--include-base") == 0
    assert not any("approve" in call for call in stage.calls())
    assert not any(call.split()[1] == "destroy" for call in stage.calls())
    assert "auto-approve" not in SCRIPT.read_text()


def test_destroy_all_guards_each_apply_like_check_destroy(stage: Lab):
    stage.answers = ["yes"]
    assert destroy_all(stage) == 0
    calls = stage.calls()
    applies = [i for i, call in enumerate(calls) if " apply " in call]
    # Before data's apply the guard reads app's state, before net's both app's and data's.
    between = calls[applies[0] + 1 : applies[1]]
    assert between == init_and("show", "app")
    between = calls[applies[1] + 1 : applies[2]]
    assert between == init_and("show", "app", "data")


def test_destroy_all_hands_off_before_each_plan(stage: Lab):
    stage.answers = ["yes"]
    assert destroy_all(stage) == 0
    calls = stage.calls()
    plan_app = calls.index(f"-chdir=deploy/terraform/07-app {PLAN}")
    assert calls[plan_app - 4 : plan_app] == init_and("output", "net", "data")
    assert (stage.dir("app") / "upstream.auto.tfvars.json").exists()


@pytest.mark.parametrize("answers", [[], ["no"], ["y"], ["YES"], [""]])
def test_destroy_all_without_yes_destroys_nothing(stage: Lab, capsys, answers: list[str]):
    stage.answers = list(answers)
    assert destroy_all(stage) == 1
    assert not any(" apply " in call for call in stage.calls())
    assert "nothing was destroyed" in capsys.readouterr().err
    assert len(stage.prompts) == 1
    assert plans_left(stage) == []


def test_destroy_all_stops_at_the_first_failed_apply_and_names_the_layer(stage: Lab, capsys):
    stage.answers = ["yes"]
    stage.canned("data", "apply", code=1)
    assert destroy_all(stage) == 1
    assert tf_steps(stage)[-2:] == [f"07-app {APPLY}", f"07-data {APPLY}"]
    err = capsys.readouterr().err
    assert "Stopped at deploy/terraform/07-data" in err
    assert "make tf-destroy-all WS=07 again" in err
    assert "make tf-destroy WS=07 LAYER=data" in err
    assert plans_left(stage) == []


def test_destroy_all_stops_when_the_guard_refuses(stage: Lab, capsys):
    stage.answers = ["yes"]
    (stage.bin_dir / "07-app.apply.keep").write_text("")  # app's apply leaves resources behind
    assert destroy_all(stage) == 1
    assert tf_steps(stage)[-1] == f"07-app {APPLY}"
    err = capsys.readouterr().err
    assert "07-app still has 2 resource(s)" in err
    assert "Stopped at deploy/terraform/07-data" in err


def test_destroy_all_skips_empty_layers_so_a_rerun_goes_on(stage: Lab, capsys):
    stage.answers = ["yes"]
    (stage.bin_dir / "07-app.show.out").write_text(json.dumps(EMPTY_STATE))
    assert destroy_all(stage) == 0
    assert tf_steps(stage) == [
        f"07-data {PLAN}",
        f"07-net {PLAN}",
        f"07-data {APPLY}",
        f"07-net {APPLY}",
    ]
    assert "deploy/terraform/07-app holds nothing: skipped" in capsys.readouterr().out


def test_destroy_all_with_nothing_left_asks_nothing(stage: Lab, capsys):
    for layer in ORDER:
        (stage.bin_dir / f"07-{layer}.show.out").write_text(json.dumps(EMPTY_STATE))
    assert destroy_all(stage) == 0
    assert stage.prompts == []
    assert tf_steps(stage) == []
    assert "nothing to destroy in workstream 07" in capsys.readouterr().out


def test_destroy_all_with_base_puts_it_last_and_says_it_is_shared(stage: Lab, capsys):
    stage.answers = ["yes"]
    assert destroy_all(stage, "--include-base") == 0
    assert tf_steps(stage) == [
        *(f"07-{layer} {PLAN}" for layer in ORDER),
        f"base {PLAN}",
        *(f"07-{layer} {APPLY}" for layer in ORDER),
        f"base {APPLY}",
    ]
    assert stage.prompts == [
        "Type yes to destroy these layers and base, which every stage shares: "
    ]
    out = capsys.readouterr().out
    assert "4. deploy/terraform/base  <- base: SHARED by every stage" in out
    assert "base is kept" not in out


def test_destroy_all_failing_on_base_names_its_own_command(stage: Lab, capsys):
    stage.answers = ["yes"]
    (stage.bin_dir / "base.apply.exit").write_text("1")
    assert destroy_all(stage, "--include-base") == 1
    assert "make tf-destroy WS=base" in capsys.readouterr().err


def test_destroy_all_a_failed_plan_asks_nothing_and_destroys_nothing(stage: Lab, capsys):
    stage.answers = ["yes"]
    stage.canned("data", "plan", code=1)
    assert destroy_all(stage) == 1
    assert stage.prompts == []
    assert tf_steps(stage) == [f"07-app {PLAN}", f"07-data {PLAN}"]
    assert "nothing was destroyed" in capsys.readouterr().err
    assert plans_left(stage) == []


@pytest.mark.parametrize("missing", ["backend.hcl", "terraform.tfvars"])
def test_destroy_all_checks_every_input_before_any_terraform(stage: Lab, capsys, missing: str):
    (stage.dir("net") / missing).unlink()
    assert destroy_all(stage) == 1
    assert f"missing deploy/terraform/07-net/{missing}" in capsys.readouterr().err
    assert stage.calls() == []


@pytest.mark.parametrize(
    "argv",
    [["destroy-all"], ["destroy-all", "07", "--include"], ["destroy-all", "07", "base", "x"]],
)
def test_destroy_all_bad_arguments(stage: Lab, capsys, argv: list[str]):
    assert tfl.main(argv, stage.root) == 1
    assert capsys.readouterr().err.startswith("error: usage: tf_layers.py")
    assert stage.calls() == []
