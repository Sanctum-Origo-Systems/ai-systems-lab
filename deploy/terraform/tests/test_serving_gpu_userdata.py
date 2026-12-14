"""Offline guards on vllm-user-data.sh.tftpl: rendered by string substitution, then run
under the real bash with stub aws, docker, lsblk, mkfs.xfs and mount commands on PATH."""

import hashlib
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

TEMPLATE = (
    Path(__file__).resolve().parent.parent / "01-platform" / "templates" / "vllm-user-data.sh.tftpl"
)

REGISTRY = "000000000000.dkr.ecr.us-east-1.amazonaws.com"
REVISION = "0123abcd" * 5
# Exactly the names gpu.tf passes to templatefile().
VALUES = {
    "aws_region": "us-east-1",
    "vllm_ecr_repository_url": f"{REGISTRY}/lab/vllm",
    "vllm_image_digest": "sha256:" + "0a1b2c3d" * 8,
    "weights_bucket_name": "lab-weights-example",
    "weights_prefix": "models/lab-fictional-chat-7b",
    "model_revision": REVISION,
    "served_model_name": "lab-fictional-chat-7b",
    "vllm_max_model_len": "4096",
    "vllm_max_num_seqs": "12",
    "vllm_max_num_batched_tokens": "1024",
    "vllm_gpu_memory_utilization": "0.85",
    # The default list, joined as gpu.tf joins it.
    "vllm_extra_args": (
        "--language-model-only --default-chat-template-kwargs.enable_thinking=false"
    ),
}
IMAGE = f"{VALUES['vllm_ecr_repository_url']}@{VALUES['vllm_image_digest']}"
WEIGHTS_KEY = f"{VALUES['weights_bucket_name']}/{VALUES['weights_prefix']}/{REVISION}"
WEIGHTS_URI = f"s3://{WEIGHTS_KEY}"

INSTANCE_STORE = "Amazon EC2 NVMe Instance Storage"
ROOT_DISK = "nvme0n1 Amazon Elastic Block Store"
DISKS = f"{ROOT_DISK}\nnvme1n1 {INSTANCE_STORE}"
PASSWORD = "fake-ecr-password"
FILES = {
    "config.json": b'{"model_type": "fictional"}\n',
    "model 00001.safetensors": b"fictional weights, part one",
    "tokenizer/vocab.json": b"{}\n",
}

# Each stub logs its arguments as one line of \x1f-separated fields. STUB_FAIL holds a
# prefix of the space-joined call that should fail.
STUB_HEADER = r"""#!/usr/bin/env bash
call="${0##*/}"
record="$call"
for arg in "$@"; do
  call+=" $arg"
  record+=$'\x1f'"$arg"
done
printf '%s\n' "$record" >>"$STUB_LOG"
if [[ -n "$STUB_FAIL" && "$call" == "$STUB_FAIL"* ]]; then exit 1; fi
"""
STUBS = {
    "aws": r"""
case "$1 $2" in
  "ecr get-login-password") echo "$STUB_PASSWORD" ;;
  "s3 cp") cp "$STUB_S3/${3#s3://}" "$4" ;;
  *) exit 64 ;;
esac
""",
    "docker": r"""
if [[ "$1" == login ]]; then cat >"$STUB_LOGIN_STDIN"; fi
""",
    "lsblk": r"""
case "$1 $2" in
  "-dno NAME,MODEL") printf '%s\n' "$STUB_DISKS" ;;
  "-nro MOUNTPOINT") if [[ "$3" == /dev/nvme1n1 ]]; then printf '%b\n' "$STUB_MOUNTS"; fi ;;
  *) exit 64 ;;
esac
""",
    "mkfs.xfs": "",
    "mount": "",
}


def _render(**overrides: str) -> str:
    """What templatefile() does with plain ${name} variables and the $${ escape."""
    values = {**VALUES, **overrides}
    return re.sub(
        r"\$\$\{|\$\{([a-z_]+)\}",
        lambda m: values[m.group(1)] if m.group(1) else "${",
        TEMPLATE.read_text(),
    )


def _code(**overrides: str) -> str:
    """The rendered script without comment lines and with continued lines joined."""
    lines = [
        line for line in _render(**overrides).splitlines() if not line.lstrip().startswith("#")
    ]
    return re.sub(r"\\\n\s*", "", "\n".join(lines))


def _docker_run(**overrides: str) -> list[str]:
    (line,) = (line for line in _code(**overrides).splitlines() if line.startswith("docker run"))
    return shlex.split(line)


def _has(args: list[str], *wanted: str) -> bool:
    """True when the wanted arguments appear next to each other, in order."""
    return any(args[i : i + len(wanted)] == list(wanted) for i in range(len(args)))


def _manifest(files: dict[str, bytes]) -> str:
    return "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())


@dataclass
class Run:
    code: int
    stdout: str
    stderr: str
    calls: list[list[str]]
    nvme: Path
    login_stdin: str

    def named(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if call[: len(prefix)] == list(prefix)]

    @property
    def copied(self) -> list[str]:
        """Object names copied from the weights prefix, in order."""
        return [call[3].removeprefix(f"{WEIGHTS_URI}/") for call in self.named("aws", "s3", "cp")]


@pytest.fixture
def run(tmp_path):
    def _run(
        *,
        manifest: str | None = None,
        disks: str = DISKS,
        mounts: str = "",
        fail: str = "",
        files: dict[str, bytes] = FILES,
    ) -> Run:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in STUBS.items():
            (bin_dir / name).write_text(STUB_HEADER + body)
            (bin_dir / name).chmod(0o755)

        objects = tmp_path / "s3" / WEIGHTS_KEY
        for name, data in files.items():
            (objects / name).parent.mkdir(parents=True, exist_ok=True)
            (objects / name).write_bytes(data)
        (objects / "SHA256SUMS").write_text(_manifest(FILES) if manifest is None else manifest)

        script = tmp_path / "user-data.sh"
        script.write_text(_render())
        log = tmp_path / "calls.log"
        login_stdin = tmp_path / "login-stdin"
        nvme = tmp_path / "nvme"
        result = subprocess.run(
            ["bash", str(script)],
            env={
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "NVME_MOUNT": str(nvme),
                "STUB_LOG": str(log),
                "STUB_FAIL": fail,
                "STUB_PASSWORD": PASSWORD,
                "STUB_LOGIN_STDIN": str(login_stdin),
                "STUB_S3": str(tmp_path / "s3"),
                "STUB_DISKS": disks,
                "STUB_MOUNTS": mounts,
            },
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        return Run(
            code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            calls=[line.split("\x1f") for line in log.read_text().splitlines()],
            nvme=nvme,
            login_stdin=login_stdin.read_text() if login_stdin.exists() else "",
        )

    return _run


def _assert_stopped(result: Run, message: str) -> None:
    """The script failed, said why on stderr, and never started the container."""
    assert result.code != 0
    assert f"vllm-user-data: error: {message}" in result.stderr
    assert not result.named("docker", "run")


# --- Rendered text -----------------------------------------------------------------------


def test_template_uses_exactly_the_agreed_variables():
    unescaped = TEMPLATE.read_text().replace("$${", "")
    assert set(re.findall(r"\$\{([^}]*)\}", unescaped)) == set(VALUES)


def test_nothing_is_left_unrendered():
    text = TEMPLATE.read_text()
    assert "%{" not in text
    unescaped = text.replace("$${", "")
    for name in VALUES:
        unescaped = unescaped.replace(f"${{{name}}}", "")
    assert "${" not in unescaped

    rendered = _render()
    assert "$${" not in rendered
    assert "%{" not in rendered
    assert rendered.count("${") == text.count("$${")


@pytest.mark.parametrize(
    "extra_args", [VALUES["vllm_extra_args"], ""], ids=["default-extras", "no-extras"]
)
def test_rendered_script_parses(extra_args):
    script = _render(vllm_extra_args=extra_args)
    result = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_strict_mode_comes_first_and_tracing_is_never_on():
    rendered = _render()
    assert rendered.splitlines()[:2] == ["#!/bin/bash", "set -euo pipefail"]
    assert "set -x" not in rendered
    assert not re.search(r"\bset\s+-\w*x|xtrace|bash\s+-\w*x", rendered)


def test_image_is_referenced_only_by_digest():
    rendered = _render()
    references = re.findall(rf"{re.escape(VALUES['vllm_ecr_repository_url'])}[^\s'\"]*", rendered)
    with_suffix = [ref for ref in references if ref != VALUES["vllm_ecr_repository_url"]]
    assert with_suffix == [IMAGE]
    assert re.search(r"@sha256:[0-9a-f]{64}(?![0-9a-f])", IMAGE)
    assert ":latest" not in rendered


def test_docker_run_flags():
    args = _docker_run()
    assert args[:3] == ["docker", "run", "-d"]
    for wanted in (
        ("--name", "vllm"),
        ("--restart", "unless-stopped"),
        ("--gpus", "all"),
        ("--shm-size", "2g"),
        ("--cap-drop", "ALL"),
        ("--security-opt", "no-new-privileges"),
        ("--log-opt", "max-size=50m"),
        ("--log-opt", "max-file=3"),
        ("-p", "8000:8000"),
        ("-e", "HF_HUB_OFFLINE=1"),
        ("-e", "VLLM_NO_USAGE_STATS=1"),
        ("-v", "$weights_dir:/model:ro"),
    ):
        assert _has(args, *wanted), wanted
    assert args.count("-v") == 1
    assert "--mount" not in args
    assert "--privileged" not in args


def test_docker_run_takes_no_other_flags():
    """Anything extra needs a decision. Host networking, for one, would get around the
    metadata hop limit of 1 and hand the instance role's credentials to the container."""
    args = _docker_run()
    assert args[: args.index("--entrypoint")] == [
        *("docker", "run", "-d", "--name", "vllm", "--restart", "unless-stopped"),
        *("--gpus", "all", "--shm-size", "2g"),
        *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
        *("--log-opt", "max-size=50m", "--log-opt", "max-file=3"),
        *("-p", "8000:8000", "-v", "$weights_dir:/model:ro"),
        *("-e", "HF_HUB_OFFLINE=1", "-e", "VLLM_NO_USAGE_STATS=1"),
    ]


def test_checksums_are_checked_strictly():
    assert "sha256sum --check --strict SHA256SUMS" in _code()


def test_every_aws_call_uses_the_region_it_was_given(run):
    calls = run().named("aws")
    assert calls
    for call in calls:
        assert _has(call, "--region", VALUES["aws_region"]), call


def test_a_disk_used_as_swap_is_not_taken_for_a_mounted_one(run):
    result = run(mounts="[SWAP]")
    assert result.code == 0, result.stderr
    assert result.named("mount") == [["mount", "/dev/nvme1n1", str(result.nvme)]]


@pytest.mark.parametrize(
    ("joined", "extra_args"),
    [
        (
            VALUES["vllm_extra_args"],
            ["--language-model-only", "--default-chat-template-kwargs.enable_thinking=false"],
        ),
        ("", []),
    ],
    ids=["default-extras", "no-extras"],
)
def test_vllm_arguments(joined, extra_args):
    args = _docker_run(vllm_extra_args=joined)
    assert args[args.index("--entrypoint") :] == [
        *("--entrypoint", "vllm", "$image", "serve", "/model"),
        *("--revision", REVISION),
        *("--served-model-name", VALUES["served_model_name"]),
        *("--max-model-len", VALUES["vllm_max_model_len"]),
        *("--port", "8000"),
        *("--max-num-seqs", VALUES["vllm_max_num_seqs"]),
        *("--max-num-batched-tokens", VALUES["vllm_max_num_batched_tokens"]),
        *("--gpu-memory-utilization", VALUES["vllm_gpu_memory_utilization"]),
        *extra_args,
    ]


def test_weights_are_copied_one_object_at_a_time_before_docker_run():
    rendered = _render()
    code = _code()
    assert f"'{WEIGHTS_URI}'" in code
    assert "--recursive" not in rendered
    assert "s3 sync" not in rendered
    assert 0 <= code.rindex("copy_object ") < code.index("\ndocker run")


def test_registry_logout_follows_the_digest_pull():
    code = _code()
    pull = code.index('docker pull "$image"')
    assert pull < code.rindex("\ndocker logout ") < code.index("\ndocker run")


def test_no_credentials_accounts_or_endpoints():
    rendered = _render()
    for value in sorted(VALUES.values(), key=len, reverse=True):
        rendered = rendered.replace(value, "")
    for text in (rendered, TEMPLATE.read_text()):
        assert not re.search(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", text)
        assert not re.search(r"aws_(?:secret_)?access_key|aws_session_token", text, re.IGNORECASE)
        assert not re.search(r"(?<!\d)\d{12}(?!\d)", text)
        assert not re.search(r"https?://|amazonaws\.com|--endpoint-url", text)


@pytest.mark.parametrize(
    ("env", "expected"), [({}, "/mnt/nvme"), ({"NVME_MOUNT": "/example"}, "/example")]
)
def test_mount_point_defaults_to_mnt_nvme(env, expected):
    (assignment,) = re.findall(r"^nvme_mount=.*$", _render(), re.MULTILINE)
    result = subprocess.run(
        ["bash", "-c", f'{assignment}\nprintf %s "$nvme_mount"'],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
    )
    assert result.stdout == expected


# --- Running the script ------------------------------------------------------------------


def test_happy_path(run):
    result = run()
    weights = result.nvme / "weights" / REVISION

    assert result.code == 0, result.stderr
    assert result.named("mkfs.xfs") == [["mkfs.xfs", "/dev/nvme1n1"]]
    # NVME_MOUNT stands in for /mnt/nvme; test_mount_point_defaults_to_mnt_nvme covers the default.
    assert result.named("mount") == [["mount", "/dev/nvme1n1", str(result.nvme)]]
    assert result.copied == ["SHA256SUMS", *FILES]
    assert {name: (weights / name).read_bytes() for name in FILES} == FILES
    for call in result.named("aws", "s3", "cp"):
        assert call[3].startswith(f"{WEIGHTS_URI}/")
        assert call[4].startswith(f"{weights}/")

    commands = [call[0] for call in result.calls]
    assert commands.index("mkfs.xfs") < commands.index("mount") < commands.index("aws")
    assert [call[1] for call in result.named("docker")] == ["login", "pull", "logout", "run"]
    assert result.named("docker", "pull") == [["docker", "pull", IMAGE]]
    assert result.named("docker", "logout") == [["docker", "logout", REGISTRY]]
    last = result.calls[-1]
    assert last[:2] == ["docker", "run"]
    assert _has(last, "-v", f"{weights}:/model:ro")
    assert _has(last, "--entrypoint", "vllm", IMAGE, "serve", "/model")


def test_ecr_password_reaches_docker_only_through_stdin(run):
    result = run()
    assert result.login_stdin.strip() == PASSWORD
    assert result.named("docker", "login") == [
        ["docker", "login", "--username", "AWS", "--password-stdin", REGISTRY]
    ]
    assert PASSWORD not in result.stdout + result.stderr
    assert not any(PASSWORD in arg for call in result.calls for arg in call)


@pytest.mark.parametrize("blank_lines_first", [False, True], ids=["disk", "child"])
def test_mounted_disk_is_used_where_it_is(run, tmp_path, blank_lines_first):
    existing = tmp_path / "already-mounted"
    # lsblk prints an empty line for the disk itself when only a child is mounted.
    result = run(mounts=f"\\n{existing}" if blank_lines_first else str(existing))
    weights = existing / "weights" / REVISION

    assert result.code == 0, result.stderr
    assert not result.named("mkfs.xfs")
    assert not result.named("mount")
    assert not result.nvme.exists()
    assert all(call[4].startswith(f"{weights}/") for call in result.named("aws", "s3", "cp"))
    assert (weights / "config.json").read_bytes() == FILES["config.json"]
    assert _has(result.calls[-1], "-v", f"{weights}:/model:ro")


def test_first_of_several_instance_store_disks_is_used(run):
    result = run(disks=f"{DISKS}\nnvme2n1 {INSTANCE_STORE}")
    assert result.code == 0, result.stderr
    assert result.named("mkfs.xfs") == [["mkfs.xfs", "/dev/nvme1n1"]]
    assert result.named("mount") == [["mount", "/dev/nvme1n1", str(result.nvme)]]


def test_no_instance_store_disk_never_touches_the_root_volume(run):
    result = run(disks=ROOT_DISK)
    _assert_stopped(result, "no instance-store NVMe disk found")
    assert result.calls == [["lsblk", "-dno", "NAME,MODEL"]]
    assert not result.nvme.exists()


def test_checksum_mismatch_stops_before_docker(run):
    result = run(files={**FILES, "config.json": b"tampered"})
    _assert_stopped(result, "the weights in")
    assert result.copied == ["SHA256SUMS", *FILES]
    assert not result.named("docker")


@pytest.mark.parametrize("name", ["SHA256SUMS", *FILES])
def test_failed_copy_stops_before_docker(run, name):
    result = run(fail=f"aws s3 cp {WEIGHTS_URI}/{name}")
    _assert_stopped(result, f"could not copy {WEIGHTS_URI}/{name}")
    assert result.copied[-1] == name
    assert not result.named("docker")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("../escape.bin", "name containing '..'"),
        ("tokenizer/../../escape.bin", "name containing '..'"),
        ("/tmp/lab-absolute.bin", "absolute name"),
    ],
)
def test_unsafe_name_stops_before_any_listed_file_is_copied(run, name, message):
    # The unsafe name is last, so this also shows every name is checked before the first copy.
    result = run(manifest=_manifest({**FILES, name: b""}))
    _assert_stopped(result, f"{message} in SHA256SUMS: {name}")
    assert result.copied == ["SHA256SUMS"]


@pytest.mark.parametrize(
    "line",
    [
        "",
        "# a comment",
        f"{'a' * 63}  short.bin",
        f"{'g' * 64}  not-hex.bin",
        f"{'a' * 64} one-space.bin",
        f"{'a' * 64}  ",
        f"\\{'a' * 64}  escaped\\nname.bin",
        f"SHA256 (bsd.bin) = {'a' * 64}",
    ],
)
def test_malformed_manifest_line_stops_before_any_listed_file_is_copied(run, line):
    result = run(manifest=f"{_manifest(FILES)}{line}\n")
    _assert_stopped(result, "malformed line in SHA256SUMS")
    assert result.copied == ["SHA256SUMS"]


def test_empty_manifest_stops_the_script(run):
    result = run(manifest="")
    _assert_stopped(result, "SHA256SUMS lists no files")
    assert result.copied == ["SHA256SUMS"]


def test_binary_marker_and_missing_final_newline_are_accepted(run):
    result = run(manifest=_manifest(FILES).replace("  ", " *").rstrip("\n"))
    assert result.code == 0, result.stderr
    assert result.copied == ["SHA256SUMS", *FILES]


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("lsblk -dno", "lsblk could not list the disks"),
        ("lsblk -nro", "lsblk could not read the mounts of /dev/nvme1n1"),
        ("mkfs.xfs", "mkfs.xfs failed on /dev/nvme1n1"),
        ("mount", "could not mount /dev/nvme1n1"),
    ],
)
def test_disk_failure_stops_before_the_copy(run, command, message):
    result = run(fail=command)
    _assert_stopped(result, message)
    assert not result.named("aws")


@pytest.mark.parametrize("command", ["aws ecr get-login-password", "docker login"])
def test_failed_login_stops_before_the_pull(run, command):
    result = run(fail=command)
    _assert_stopped(result, f"could not log in to {REGISTRY}")
    assert not result.named("docker", "pull")


def test_failed_pull_still_logs_out(run):
    result = run(fail="docker pull")
    _assert_stopped(result, f"could not pull {IMAGE}")
    assert [call[1] for call in result.named("docker")] == ["login", "pull", "logout"]


def test_failed_logout_stops_before_docker_run(run):
    _assert_stopped(run(fail="docker logout"), f"docker logout from {REGISTRY} failed")


def test_failed_docker_run_fails_the_script(run):
    assert run(fail="docker run").code != 0
