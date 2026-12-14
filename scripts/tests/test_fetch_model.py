"""fetch_model.py against a fake download. Nothing here reaches the network."""

import hashlib
import importlib.util
import io
import urllib.error
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "fetch_model.py"
_spec = importlib.util.spec_from_file_location("fetch_model", SCRIPT)
fm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fm)

SOURCE = "https://models.example.com/resolve/" + "a" * 40
FILES = {"config.json": b"{}", "weights.bin": b"\x00\x01" * 50}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_manifest(tmp_path: Path, *extra: str, source: str = f"# source: {SOURCE}") -> Path:
    lines = ["# A fictitious model.", source]
    lines += [f"{sha(data)}  {name}" for name, data in FILES.items()]
    path = tmp_path / "model.sha256"
    path.write_text("\n".join([*lines, *extra]) + "\n")
    return path


@pytest.fixture
def served(monkeypatch):
    """What the fake server answers, by URL, and the URLs that were asked for."""
    answers = {f"{SOURCE}/{name}": data for name, data in FILES.items()}
    asked = []

    def urlopen(url, timeout):
        assert timeout > 0
        asked.append(url)
        answer = answers[url]
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setattr(fm.urllib.request, "urlopen", urlopen)
    return answers, asked


def test_it_downloads_checks_and_lists_every_file(tmp_path, served):
    out = tmp_path / "new" / "model"
    assert fm.main([str(write_manifest(tmp_path)), str(out)]) == 0
    assert {p.name: p.read_bytes() for p in out.iterdir() if p.name != "SHA256SUMS"} == FILES
    assert (out / "SHA256SUMS").read_text() == "".join(
        f"{sha(data)}  {name}\n" for name, data in FILES.items()
    )


def test_a_second_run_checks_without_downloading(tmp_path, served):
    manifest = write_manifest(tmp_path)
    fm.main([str(manifest), str(tmp_path / "m")])
    served[1].clear()
    assert fm.main([str(manifest), str(tmp_path / "m")]) == 0
    assert served[1] == []


def test_it_downloads_only_what_is_missing(tmp_path, served):
    out = tmp_path / "m"
    out.mkdir()
    (out / "config.json").write_bytes(FILES["config.json"])
    assert fm.main([str(write_manifest(tmp_path)), str(out)]) == 0
    assert served[1] == [f"{SOURCE}/weights.bin"]


def test_a_wrong_download_never_gets_its_real_name(tmp_path, served, capsys):
    served[0][f"{SOURCE}/weights.bin"] = b"something else"
    out = tmp_path / "m"
    assert fm.main([str(write_manifest(tmp_path)), str(out)]) == 1
    assert not (out / "weights.bin").exists()
    assert not (out / "SHA256SUMS").exists()
    assert "weights.bin" in capsys.readouterr().err


def test_a_changed_file_is_reported_and_kept(tmp_path, served, capsys):
    out = tmp_path / "m"
    out.mkdir()
    (out / "config.json").write_bytes(b"edited")
    assert fm.main([str(write_manifest(tmp_path)), str(out)]) == 1
    assert (out / "config.json").read_bytes() == b"edited"
    assert served[1] == []
    assert "config.json" in capsys.readouterr().err


def test_a_failed_download_is_one_line_and_not_a_traceback(tmp_path, served, capsys):
    served[0][f"{SOURCE}/config.json"] = urllib.error.URLError("no route")
    assert fm.main([str(write_manifest(tmp_path)), str(tmp_path / "m")]) == 1
    assert (
        capsys.readouterr().err == "error: config.json: download failed: <urlopen error no route>\n"
    )


@pytest.mark.parametrize(
    "line",
    [
        f"{'0' * 64}  ../outside",
        f"{'0' * 64}  /etc/outside",
        f"{'0' * 64}  sub/file",
        f"{'0' * 64}  .hidden",
        f"{'0' * 63}  short",
        f"{'0' * 64}  config.json",
        f"{'0' * 64}  SHA256SUMS",
        "not a line",
        f"# source: {SOURCE}",
        "# source: https://models.example.com/resolve/main",
    ],
)
def test_a_bad_line_stops_everything_before_any_download(tmp_path, served, line):
    assert fm.main([str(write_manifest(tmp_path, line)), str(tmp_path / "m")]) == 1
    assert served[1] == []
    assert not (tmp_path / "m").exists()


@pytest.mark.parametrize(
    "source",
    [
        "# no source",
        "# source: http://plain.example.com/" + "a" * 40,
        "# source: https://models.example.com/resolve/main",
    ],
)
def test_the_source_must_be_https_at_a_full_commit(tmp_path, served, source):
    assert fm.main([str(write_manifest(tmp_path, source=source)), str(tmp_path / "m")]) == 1
    assert served[1] == []


def test_wrong_arguments_print_the_usage(capsys):
    assert fm.main([]) == 2
    assert capsys.readouterr().err.strip() == fm.USAGE
