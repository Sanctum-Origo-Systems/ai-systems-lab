"""Offline guards on bootstrap-state.sh: no AWS calls, a fake `aws` on PATH stands in."""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "bootstrap-state.sh"
FLAGS = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")

FAKE_AWS = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_AWS_LOG"
case "$1 $2" in
  "sts get-caller-identity") echo 000000000000 ;;
  "s3control get-public-access-block") printf '%s\\n' "$FAKE_PAB" ;;
esac
exit 0
"""


def _code() -> str:
    return "\n".join(
        "" if line.lstrip().startswith("#") else line for line in SCRIPT.read_text().splitlines()
    )


def _account_put() -> re.Match:
    match = re.search(
        r"aws s3control put-public-access-block --account-id \"\$account_id\""
        r" --public-access-block-configuration \\\s*\n\s*(\S+)",
        _code(),
    )
    assert match, "no account-level s3control put-public-access-block call"
    return match


def test_account_put_sets_all_four_flags_true() -> None:
    settings = dict(pair.split("=", 1) for pair in _account_put().group(1).split(","))
    assert settings == {flag: "true" for flag in FLAGS}


def test_account_put_runs_after_account_lookup_and_before_create_bucket() -> None:
    code = _code()
    lookup = code.find("aws sts get-caller-identity")
    create = code.find("create-bucket")
    assert lookup != -1 and create != -1
    assert lookup < _account_put().start() < create


def test_account_settings_read_back_before_create_bucket() -> None:
    code = _code()
    get = code.find("aws s3control get-public-access-block")
    assert get != -1
    assert _account_put().start() < get < code.find("create-bucket")


def _run(tmp_path: Path, pab: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    fake = tmp_path / "bin" / "aws"
    fake.parent.mkdir()
    fake.write_text(FAKE_AWS)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "aws.log"
    env = {
        **os.environ,
        "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}",
        "FAKE_AWS_LOG": str(log),
        "FAKE_PAB": pab,
    }
    result = subprocess.run(
        ["bash", str(SCRIPT), "lab-state-example"], env=env, capture_output=True, text=True
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return result, calls


def test_all_settings_true_runs_through(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "True\tTrue\tTrue\tTrue")
    assert result.returncode == 0, result.stderr
    assert calls[0].startswith("sts get-caller-identity")
    assert calls[1].startswith("s3control put-public-access-block --account-id 000000000000")
    assert calls[2].startswith("s3control get-public-access-block --account-id 000000000000")
    assert any(c.startswith("s3api put-bucket-policy") for c in calls)


@pytest.mark.parametrize(
    ("pab", "named"),
    [
        ("True\tTrue\tFalse\tTrue", "BlockPublicPolicy"),
        ("True\tTrue\tTrue\tNone", "RestrictPublicBuckets"),
        ("True\tTrue", "BlockPublicPolicy"),
    ],
)
def test_setting_not_true_exits_before_bucket_work(tmp_path: Path, pab: str, named: str) -> None:
    result, calls = _run(tmp_path, pab)
    assert result.returncode != 0
    assert named in result.stderr
    assert not any(c.startswith("s3api") for c in calls)
