"""Prometheus scrapes itself, the four 01-inference-serving targets and the GPU exporter."""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMETHEUS_CONFIG = REPO_ROOT / "deploy" / "compose" / "prometheus" / "prometheus.yml"

# Each whole job is compared, so any extra option (relabeling, its own interval) fails too.
EXPECTED_JOBS = {
    "prometheus": {
        "job_name": "prometheus",
        "static_configs": [{"targets": ["localhost:9090"]}],
    },
    "admission": {
        "job_name": "admission",
        "metrics_path": "/metrics",
        "static_configs": [{"targets": ["admission:8080"]}],
    },
    "worker": {
        "job_name": "worker",
        "static_configs": [{"targets": ["worker:9100"]}],
    },
    "autoscaler": {
        "job_name": "autoscaler",
        "static_configs": [{"targets": ["autoscaler:9100"]}],
    },
    "vllm": {
        "job_name": "vllm",
        "static_configs": [{"targets": ["vllm:8000"]}],
    },
    "gpu": {
        "job_name": "gpu",
        "static_configs": [{"targets": ["dcgm-exporter:9400"]}],
    },
}
NEW_JOBS = sorted(EXPECTED_JOBS.keys() - {"prometheus"})


@pytest.fixture(scope="module")
def config() -> dict:
    return yaml.safe_load(PROMETHEUS_CONFIG.read_text())


@pytest.fixture(scope="module")
def jobs(config) -> dict[str, dict]:
    return {job["job_name"]: job for job in config["scrape_configs"]}


def test_global_scrape_interval_is_15s(config):
    assert config["global"]["scrape_interval"] == "15s"


def test_scrape_jobs_are_exactly_the_expected_ones(config):
    names = [job["job_name"] for job in config["scrape_configs"]]
    assert sorted(names) == sorted(EXPECTED_JOBS)


@pytest.mark.parametrize("name", EXPECTED_JOBS)
def test_job_definition(jobs, name):
    assert jobs.get(name) == EXPECTED_JOBS[name]


@pytest.mark.parametrize("name", NEW_JOBS)
def test_new_jobs_do_no_relabeling(jobs, name):
    assert name in jobs
    assert not {"relabel_configs", "metric_relabel_configs"} & jobs[name].keys()
