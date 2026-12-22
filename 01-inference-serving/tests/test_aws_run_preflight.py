"""AWS-RUN.md's preflight pulls the serving image's base, so it must name the Dockerfile's."""

import re
from pathlib import Path

WORKSTREAM = Path(__file__).resolve().parents[1]
GUIDE = WORKSTREAM / "AWS-RUN.md"
DOCKERFILE = WORKSTREAM / "services" / "serving" / "Dockerfile"


def base_images() -> set[str]:
    return set(re.findall(r"^FROM (\S+)", DOCKERFILE.read_text(), re.MULTILINE))


def test_the_dockerfile_has_one_pinned_base_image():
    (image,) = base_images()
    assert re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image)


def test_the_preflight_pulls_exactly_the_dockerfiles_base_image():
    pull = r"^docker pull --platform linux/amd64 (\S+)$"
    pulls = re.findall(pull, GUIDE.read_text(), re.MULTILINE)
    assert pulls[:1] == sorted(base_images())


def test_the_pull_comes_before_the_image_is_built():
    text = GUIDE.read_text()
    pull = text.index("docker pull --platform linux/amd64 python:")
    assert pull < text.index("**1.4 Serving image.**")
