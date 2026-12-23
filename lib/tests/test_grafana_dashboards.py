"""Grafana starts with its data sources and dashboards, and the GPU exporter is locked down.

A panel that names a data source or a metric that doesn't exist shows "No data" instead of
failing, so the names are checked here against what the stack really has.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GRAFANA = REPO_ROOT / "deploy" / "compose" / "grafana"
DASHBOARDS = sorted((GRAFANA / "dashboards").glob("*.json"))
# Every metric a panel may use, and the scrape job that has it. vLLM's and DCGM's were read
# from the running, pinned versions. The lab_* ones are from admission/app_metrics.py.
METRICS = {
    "lab_ttft_seconds_bucket",
    "lab_requests_total",
    "vllm:time_to_first_token_seconds_bucket",
    "vllm:inter_token_latency_seconds_bucket",
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "vllm:kv_cache_usage_perc",
    "vllm:num_preemptions_total",
    "vllm:generation_tokens_total",
    "DCGM_FI_DEV_BOARD_POWER_WATTS",
    "DCGM_FI_DEV_GPU_TEMP_CELSIUS",
    "DCGM_FI_DEV_GPU_UTIL_RATIO",
}


def compose_config(name: str, *profiles: str) -> dict:
    files = ["--env-file", ".env.example", "-f", f"deploy/compose/{name}"]
    flags = [flag for profile in profiles for flag in ("--profile", profile)]
    command = ["docker", "compose", *files, *flags, "config", "--format", "json"]
    result = subprocess.run(command, cwd=REPO_ROOT, check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def obs() -> dict:
    return compose_config("obs.yaml", "obs", "obs-gpu")["services"]


def datasources() -> dict[str, dict]:
    text = (GRAFANA / "provisioning" / "datasources" / "local.yaml").read_text()
    return {source["uid"]: source for source in yaml.safe_load(text)["datasources"]}


def panels(path: Path) -> list[dict]:
    return json.loads(path.read_text())["panels"]


def test_the_data_sources_are_the_stack_s_own_stores():
    assert {uid: (s["type"], s["url"]) for uid, s in datasources().items()} == {
        "prometheus": ("prometheus", "http://prometheus:9090"),
        "loki": ("loki", "http://loki:3100"),
        "tempo": ("tempo", "http://tempo:3200"),
    }
    assert not any(s["editable"] for s in datasources().values())


def test_grafana_mounts_the_files_read_only_where_it_looks_for_them(obs):
    mounts = {v["target"]: v for v in obs["grafana"]["volumes"] if v["type"] == "bind"}
    assert {t: (v["source"], v["read_only"]) for t, v in mounts.items()} == {
        "/etc/grafana/provisioning": (str(GRAFANA / "provisioning"), True),
        "/etc/grafana/dashboards": (str(GRAFANA / "dashboards"), True),
    }
    text = (GRAFANA / "provisioning" / "dashboards" / "local.yaml").read_text()
    [provider] = yaml.safe_load(text)["providers"]
    assert provider["options"]["path"] == "/etc/grafana/dashboards"
    assert provider["allowUiUpdates"] is False


def test_there_is_a_dashboard():
    assert [path.name for path in DASHBOARDS] == ["01-serving.json"]


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda path: path.name)
def test_every_query_names_a_known_data_source_and_metric(path):
    used = set()
    for panel in panels(path):
        assert panel["targets"], panel["title"]
        assert panel["datasource"] == {"type": "prometheus", "uid": "prometheus"}
        for target in panel["targets"]:
            source = datasources()[target["datasource"]["uid"]]
            assert source["type"] == target["datasource"]["type"] == "prometheus"
            found = set(re.findall(r"\b(?:lab_|vllm:|DCGM_)\w+", target["expr"]))
            assert found, target["expr"]
            used |= found
    assert used == METRICS


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda path: path.name)
def test_panels_have_unique_ids_and_do_not_overlap(path):
    ids = [panel["id"] for panel in panels(path)]
    assert len(set(ids)) == len(ids)
    cells = [
        (x, y)
        for p in (panel["gridPos"] for panel in panels(path))
        for x in range(p["x"], p["x"] + p["w"])
        for y in range(p["y"], p["y"] + p["h"])
    ]
    assert len(set(cells)) == len(cells)
    assert max(x for x, _ in cells) < 24


def test_every_cause_the_query_can_return_has_a_name():
    [stat, timeline] = [p for p in panels(DASHBOARDS[0]) if p["title"].startswith("Likely cause")]
    assert stat["targets"] == timeline["targets"]
    [target] = stat["targets"]
    codes = set(re.findall(r"\* 0 \+ (\d)", target["expr"])) | {"0"}
    for panel in (stat, timeline):
        [mapping] = panel["fieldConfig"]["defaults"]["mappings"]
        assert set(mapping["options"]) == codes == {"0", "1", "2", "3"}


def test_the_gpu_exporter_has_its_own_profile_and_few_rights(obs):
    exporter = obs["dcgm-exporter"]
    assert exporter["profiles"] == ["obs-gpu"]
    assert "dcgm-exporter" not in compose_config("obs.yaml", "obs")["services"]
    assert not exporter.get("ports")
    assert exporter["user"] == "10001:10001"
    assert exporter["read_only"] is True
    assert exporter["cap_drop"] == ["ALL"]
    assert not exporter.get("privileged")
    # With the image's own value the container doesn't start without privileges.
    assert exporter["environment"]["NVIDIA_MIG_MONITOR_DEVICES"] == ""
    assert exporter["security_opt"] == ["no-new-privileges:true"]
    assert exporter.get("cpus") and exporter.get("mem_limit")
    [device] = exporter["deploy"]["resources"]["reservations"]["devices"]
    assert device["driver"] == "nvidia"
    assert device["capabilities"] == ["gpu"]
