"""Tempo stores stage 01's traces on this machine, and Grafana links them to their log lines.

The compose checks read the normalized JSON from `docker compose config`, as in
test_compose_logging.py. The Tempo and Grafana files are read as text or YAML. Nothing here
starts a container: the live check is the manual one in the pull request of #337.
"""

import json
import logging
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from labkit.log import JsonFormatter

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
TEMPO_CONFIG = COMPOSE_DIR / "tempo" / "tempo.yaml"
DATASOURCES = COMPOSE_DIR / "grafana" / "provisioning" / "datasources" / "local.yaml"
TEMPO_IMAGE = (
    "grafana/tempo:3.1.2@sha256:9864b014568ad47fb5e8aab0a7b177c93fd4c0de73d80b2d7375a17cf0b0a731"
)
# A trace id as labkit logs it: 32 lowercase hex digits, here with a leading zero, which
# Tempo's own search results leave out.
TRACE_ID = "0df37a7bb07aaf1480f7c68b965e52db"


@pytest.fixture(scope="module")
def tempo() -> dict:
    args = ["docker", "compose", "--env-file", ".env.example", "-f", "deploy/compose/obs.yaml"]
    result = subprocess.run(
        [*args, "--profile", "obs", "config", "--format", "json"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)["services"]["tempo"]


def datasources() -> dict[str, dict]:
    return {s["uid"]: s for s in yaml.safe_load(DATASOURCES.read_text())["datasources"]}


def grafana_expands(text: str) -> str:
    """What Grafana reads after it expands environment variables: `$$` stays one `$`."""
    return text.replace("$$", "$")


def test_tempo_is_in_the_obs_profile_pinned_and_unpublished(tempo):
    assert tempo["profiles"] == ["obs"]
    assert tempo["image"] == TEMPO_IMAGE
    assert tempo["command"] == ["-target=all", "-config.file=/etc/tempo/tempo.yaml"]
    assert not tempo.get("ports")
    assert "labels" not in tempo
    assert list(tempo["networks"]) == ["ai-systems-lab"]


def test_tempo_is_hardened_like_loki(tempo):
    assert tempo["user"] == "10001:10001"
    assert tempo["read_only"] is True
    assert tempo["tmpfs"] == ["/tmp:uid=10001,gid=10001,mode=0700"]
    assert tempo["cpus"] == 0.5
    assert tempo["mem_limit"] == str(512 * 1024**2)
    assert tempo["restart"] == "unless-stopped"
    assert tempo["logging"]["driver"] == "gelf"
    assert "healthcheck" not in tempo or tempo["healthcheck"].get("disable")


def test_tempo_mounts_its_config_read_only_and_keeps_traces_on_tempodata(tempo):
    mounts = {v["target"]: v for v in tempo["volumes"]}
    assert set(mounts) == {"/etc/tempo/tempo.yaml", "/var/tempo"}
    config = mounts["/etc/tempo/tempo.yaml"]
    assert (config["type"], config["source"], config["read_only"]) == (
        "bind",
        str(TEMPO_CONFIG),
        True,
    )
    assert (mounts["/var/tempo"]["type"], mounts["/var/tempo"]["source"]) == (
        "volume",
        "tempodata",
    )


def test_tempodata_is_declared_so_make_clean_removes_it():
    volumes = yaml.safe_load((COMPOSE_DIR / "obs.yaml").read_text())["volumes"]
    assert "tempodata" in volumes


def test_tempo_comment_explains_missing_healthcheck():
    text = (COMPOSE_DIR / "obs.yaml").read_text()
    before_tempo = text.split("\n  tempo:\n", 1)[0].rsplit("\n\n", 1)[-1]
    assert "distroless" in before_tempo
    assert "OTEL_EXPORTER_OTLP_ENDPOINT=http://tempo:4318" in before_tempo


def test_tempo_receives_otlp_http_only_and_keeps_traces_72_hours():
    config = yaml.safe_load(TEMPO_CONFIG.read_text())
    assert config["server"]["http_listen_port"] == 3200
    assert config["distributor"]["receivers"] == {
        "otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}
    }
    trace = config["storage"]["trace"]
    assert trace["backend"] == "local"
    assert trace["wal"]["path"].startswith("/var/tempo/")
    assert trace["local"]["path"].startswith("/var/tempo/")
    retention = config["backend_scheduler"]["provider"]["compaction"]["compaction"]
    assert retention == {"block_retention": "72h"}
    assert config["usage_report"] == {"reporting_enabled": False}


def test_grafana_reads_tempo_and_links_its_spans_to_loki():
    tempo = datasources()["tempo"]
    assert (tempo["name"], tempo["type"], tempo["url"]) == ("Tempo", "tempo", "http://tempo:3200")
    assert tempo["editable"] is False
    links = tempo["jsonData"]["tracesToLogsV2"]
    assert links["datasourceUid"] == "loki"
    assert links["customQuery"] is True
    assert grafana_expands(links["query"]).endswith('|= "${__trace.traceId}"')


@pytest.mark.parametrize(
    ("container", "selected"),
    [
        ("ai-systems-lab-admission-1", True),
        ("ai-systems-lab-worker-1", True),
        ("ai-systems-lab-worker-2", True),
        ("ai-systems-lab-tempo-1", False),
        ("ai-systems-lab-grafana-1", False),
        ("ai-systems-lab-autoscaler-1", False),
    ],
)
def test_trace_to_logs_selects_the_services_that_trace(container, selected):
    query = datasources()["tempo"]["jsonData"]["tracesToLogsV2"]["query"]
    pattern = re.fullmatch(r'\{service=~"(.+)"\} \|= .*', query)
    assert pattern
    assert bool(re.fullmatch(pattern[1], container)) is selected


def test_a_labkit_log_line_links_to_its_trace_in_tempo():
    field = {f["name"]: f for f in datasources()["loki"]["jsonData"]["derivedFields"]}["trace_id"]
    assert field["datasourceUid"] == "tempo"
    assert grafana_expands(field["url"]) == "${__value.raw}"
    record = logging.LogRecord(
        "lab_serving.admission", logging.INFO, "", 0, "request finished", (), None
    )
    record.request_id = "9202a3b65abc4dbd9d65af152e167686"
    record.trace_id = TRACE_ID
    line = JsonFormatter("admission").format(record)
    match = re.search(field["matcherRegex"], line)
    assert match and match[1] == TRACE_ID


def test_a_log_line_without_a_trace_links_nowhere():
    field = datasources()["loki"]["jsonData"]["derivedFields"][0]
    record = logging.LogRecord(
        "lab_serving.admission", logging.INFO, "", 0, "request finished", (), None
    )
    record.request_id = "9202a3b65abc4dbd9d65af152e167686"
    assert not re.search(field["matcherRegex"], JsonFormatter("admission").format(record))


def test_grafana_variables_are_escaped_from_environment_expansion():
    # Grafana expands $name and ${name} in provisioning files, so its own variables need $$.
    text = DATASOURCES.read_text()
    assert "$${__value.raw}" in text
    assert "$${__trace.traceId}" in text
    assert not re.search(r"(?<!\$)\$\{__", text)


def test_tracing_is_off_unless_env_turns_it_on():
    example = (REPO_ROOT / ".env.example").read_text().splitlines()
    assert "# OTEL_EXPORTER_OTLP_ENDPOINT=http://tempo:4318" in example
    assert not [line for line in example if line.startswith("OTEL_")]
    for preset in sorted((REPO_ROOT / "deploy" / "env").glob("*.env")):
        assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in preset.read_text(), preset.name
