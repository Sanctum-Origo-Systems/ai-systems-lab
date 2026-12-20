"""stream_model_to_s3.sh under the real bash, against a fake curl and a fake aws.

PATH holds only the fakes and the few real tools the script may use, so a test also proves
which tools it needs. The fake aws keeps the bucket in a folder. Nothing reaches a network.
"""

import hashlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
SCRIPT = SCRIPTS / "stream_model_to_s3.sh"
BASH = shutil.which("bash")

REVISION = "0123abcd" * 5
SOURCE = f"https://models.example.com/fictional/resolve/{REVISION}"
BUCKET = "lab-weights-example"
PREFIX = f"models/lab-fictional-chat-7b/{REVISION}"
DEST = f"s3://{BUCKET}/{PREFIX}"
STAGING = f"{PREFIX}.incoming"
FILES = {
    "config.json": b'{"model_type": "fictional"}\n',
    "model-00001-of-00002.safetensors": b"The quick brown fox" * 1000,
    "model-00002-of-00002.safetensors": b"jumps over the lazy dog" * 1000,
}
# The real tools the script may run, besides curl, aws and the hasher.
TOOLS = ("mktemp", "mkfifo", "tee", "rm", "rmdir")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_text(*extra: str, source: str = f"# source: {SOURCE}") -> str:
    lines = ["# A fictitious model.", source]
    lines += [f"{sha(data)}  {name}" for name, data in FILES.items()]
    return "\n".join([*lines, *extra]) + "\n"


FAKE_CURL = """#!{python}
import os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("curl " + " ".join(sys.argv[1:]) + "\\n")
url = sys.argv[-1]
assert "-f" in sys.argv[1] and "--proto" in sys.argv, sys.argv
source, _, name = url.rpartition("/")
path = os.path.join(os.environ["FAKE_SERVED"], name)
if source != os.environ["FAKE_SOURCE"] or not os.path.isfile(path):
    sys.exit(22)
data = open(path, "rb").read()
if name == os.environ.get("FAKE_CURL_CUT", ""):
    sys.stdout.buffer.write(data[: len(data) // 2])
    sys.exit(18)
sys.stdout.buffer.write(data)
"""

FAKE_AWS = """#!{python}
import os, shutil, sys
args = sys.argv[1:]
call = " ".join(args)
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("aws " + call + "\\n")
root = os.environ["FAKE_S3"]

def local(uri):
    assert uri.startswith("s3://"), uri
    return os.path.join(root, uri[len("s3://"):])

assert args[0] == "s3" and args[-1] == "--only-show-errors", args
command, src, *rest = args[1:-1]
data = sys.stdin.buffer.read() if src == "-" else None
if os.environ.get("FAKE_AWS_FAIL") and call.startswith(os.environ["FAKE_AWS_FAIL"]):
    if data:  # a broken upload can leave part of an object behind
        os.makedirs(os.path.dirname(local(rest[0])), exist_ok=True)
        open(local(rest[0]), "wb").write(data[:3])
    sys.exit(1)
if command == "cp":
    target = local(rest[0])
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if data is None:
        shutil.copyfile(src, target)
    else:
        open(target, "wb").write(data)
elif command == "mv":
    target = local(rest[0])
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.replace(local(src), target)
elif command == "rm":
    if os.path.exists(local(src)):
        os.remove(local(src))
else:
    sys.exit(f"fake aws: unknown command {{call}}")
"""


@dataclass
class Run:
    status: int
    stdout: str
    stderr: str
    calls: list[str]
    objects: dict[str, bytes]


@pytest.fixture
def env(tmp_path):
    """A fake world: what the source serves, the bucket, and a PATH of fakes."""
    served = tmp_path / "served"
    served.mkdir()
    for name, data in FILES.items():
        (served / name).write_bytes(data)
    bucket = tmp_path / "s3"
    bucket.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("curl", FAKE_CURL), ("aws", FAKE_AWS)):
        (bin_dir / name).write_text(text.format(python=sys.executable))
        (bin_dir / name).chmod(0o755)
    for tool in TOOLS:
        (bin_dir / tool).symlink_to(shutil.which(tool))
    (tmp_path / "tmp").mkdir()
    (tmp_path / "model.sha256").write_text(manifest_text())
    return {
        "tmp_path": tmp_path,
        "served": served,
        "bucket": bucket,
        "bin": bin_dir,
        "vars": {
            "PATH": str(bin_dir),
            "TMPDIR": str(tmp_path / "tmp"),
            "FAKE_LOG": str(tmp_path / "calls.log"),
            "FAKE_SERVED": str(served),
            "FAKE_SOURCE": SOURCE,
            "FAKE_S3": str(bucket),
        },
    }


def add_hasher(env, name="sha256sum"):
    (env["bin"] / name).symlink_to(shutil.which(name))


def run(env, *args, **extra) -> Run:
    if not args:
        args = (str(env["tmp_path"] / "model.sha256"), DEST)
    result = subprocess.run(
        [BASH, str(SCRIPT), *args],
        env={**env["vars"], **extra},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    log = env["tmp_path"] / "calls.log"
    calls = log.read_text().splitlines() if log.exists() else []
    bucket = env["bucket"]
    objects = {str(p.relative_to(bucket)): p.read_bytes() for p in bucket.rglob("*") if p.is_file()}
    # Nothing is left in the temporary folder, pass or fail.
    assert list((env["tmp_path"] / "tmp").iterdir()) == []
    return Run(result.returncode, result.stdout, result.stderr, calls, objects)


def fetch_model_sums(tmp_path, monkeypatch) -> bytes:
    """The SHA256SUMS that fetch_model.py writes for the same manifest."""
    spec = importlib.util.spec_from_file_location("fetch_model", SCRIPTS / "fetch_model.py")
    fm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fm)
    answers = {f"{SOURCE}/{name}": data for name, data in FILES.items()}
    monkeypatch.setattr(fm.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(answers[url]))
    out = tmp_path / "fetched"
    fm.fetch(tmp_path / "model.sha256", out)
    return (out / "SHA256SUMS").read_bytes()


def final(name: str) -> str:
    return f"{BUCKET}/{PREFIX}/{name}"


@pytest.mark.parametrize("hasher", ["sha256sum", "shasum"])
def test_it_streams_checks_and_lists_every_file(env, monkeypatch, hasher):
    add_hasher(env, hasher)
    result = run(env, str(env["tmp_path"] / "model.sha256"), DEST + "/")
    assert result.status == 0, result.stderr
    sums = fetch_model_sums(env["tmp_path"], monkeypatch)
    # The files and SHA256SUMS, nothing else: no staging key is left.
    assert result.objects == {
        **{final(name): data for name, data in FILES.items()},
        final("SHA256SUMS"): sums,
    }
    assert result.stdout.splitlines()[-1] == f"3 files in {DEST} match model.sha256"
    # SHA256SUMS goes up last, after every file has reached its final key.
    assert result.calls[-1].startswith("aws s3 cp /")
    assert result.calls[-1].endswith(f" {DEST}/SHA256SUMS --only-show-errors")
    moves = [c for c in result.calls if c.startswith("aws s3 mv ")]
    assert moves == [
        f"aws s3 mv s3://{BUCKET}/{STAGING}/{name} {DEST}/{name} --only-show-errors"
        for name in FILES
    ]


def test_uploads_go_to_staging_keys_only(env):
    add_hasher(env)
    result = run(env)
    assert result.status == 0, result.stderr
    uploads = [c for c in result.calls if c.startswith("aws s3 cp - ")]
    assert uploads == [
        f"aws s3 cp - s3://{BUCKET}/{STAGING}/{name} --only-show-errors" for name in FILES
    ]
    assert [c.split()[-1] for c in result.calls if c.startswith("curl ")] == [
        f"{SOURCE}/{name}" for name in FILES
    ]


def test_a_wrong_download_never_gets_its_name(env):
    add_hasher(env)
    (env["served"] / "model-00001-of-00002.safetensors").write_bytes(b"something else")
    result = run(env)
    assert result.status == 1
    assert "model-00001-of-00002.safetensors: the download doesn't match" in result.stderr
    # The file before it stays, the bad one and everything after it never arrive.
    assert result.objects == {final("config.json"): FILES["config.json"]}
    assert f"aws s3 rm s3://{BUCKET}/{STAGING}/model-00001-of-00002.safetensors" in "\n".join(
        result.calls
    )
    assert not any(c.endswith("model-00002-of-00002.safetensors") for c in result.calls)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"FAKE_CURL_CUT": "config.json"}, "config.json: the copy to"),
        ({"FAKE_AWS_FAIL": "s3 cp - "}, "config.json: the copy to"),
        ({"FAKE_AWS_FAIL": "s3 mv "}, "config.json: could not move"),
    ],
)
def test_a_failed_copy_leaves_nothing_behind(env, extra, message):
    add_hasher(env)
    result = run(env, **extra)
    assert result.status == 1
    assert message in result.stderr
    assert result.objects == {}
    assert result.calls[-1] == (f"aws s3 rm s3://{BUCKET}/{STAGING}/config.json --only-show-errors")


def test_a_missing_file_at_the_source_stops_it(env):
    add_hasher(env)
    (env["served"] / "config.json").unlink()
    result = run(env)
    assert result.status == 1
    assert result.objects == {}
    assert not any(c.startswith("aws s3 cp /") or " mv " in c for c in result.calls)


def test_a_failed_sha256sums_upload_fails_the_run(env):
    add_hasher(env)
    result = run(env, FAKE_AWS_FAIL="s3 cp /")
    assert result.status == 1
    assert "could not upload" in result.stderr
    assert final("SHA256SUMS") not in result.objects


@pytest.mark.parametrize(
    ("dest", "message"),
    [
        (f"s3://{BUCKET}/models/lab-fictional-chat-7b/{'f' * 40}", "but"),
        (f"s3://{BUCKET}/models/lab-fictional-chat-7b", "must be s3://"),
        (f"s3://{BUCKET}/{REVISION}", "must be s3://"),
        (f"/tmp/{PREFIX}", "must be s3://"),
        (f"file:///s3://{BUCKET}/{PREFIX}", "must be s3://"),
    ],
)
def test_a_destination_off_the_pinned_revision_is_refused(env, dest, message):
    add_hasher(env)
    result = run(env, str(env["tmp_path"] / "model.sha256"), dest)
    assert result.status == 1
    assert message in result.stderr
    assert result.calls == []


@pytest.mark.parametrize(
    "manifest",
    [
        manifest_text("not a manifest line"),
        manifest_text(f"{'0' * 64}  config.json"),
        manifest_text(f"{'0' * 64}  SHA256SUMS"),
        manifest_text(f"{'0' * 64}  ../outside"),
        manifest_text(f"{'0' * 64}  sub/dir.json"),
        manifest_text(f"{'0' * 64} *config2.json"),
        manifest_text(f"# source: {SOURCE}"),
        manifest_text(source="# source: http://models.example.com/" + REVISION),
        manifest_text(source="# A fictitious model with no source."),
        f"# source: {SOURCE}\n",
    ],
)
def test_a_bad_manifest_stops_it_before_any_call(env, manifest):
    add_hasher(env)
    (env["tmp_path"] / "model.sha256").write_text(manifest)
    result = run(env)
    assert result.status == 1
    assert "error: " in result.stderr
    assert result.calls == []


def test_comments_and_blank_lines_are_allowed(env):
    add_hasher(env)
    (env["tmp_path"] / "model.sha256").write_text(manifest_text("", "# a note", "#"))
    assert run(env).status == 0


def test_it_needs_a_hasher(env):
    result = run(env)
    assert result.status == 1
    assert "neither sha256sum nor shasum" in result.stderr
    assert result.calls == []


@pytest.mark.parametrize("args", [(), ("only-one",), ("a", "b", "c")])
def test_usage(env, args):
    result = subprocess.run(
        [BASH, str(SCRIPT), *args],
        env=env["vars"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert result.stderr.startswith("usage: ")


def test_it_is_executable():
    assert os.access(SCRIPT, os.X_OK)
