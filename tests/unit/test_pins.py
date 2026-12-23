"""Every dependency is pinned: Python packages exactly (and locked with hashes), container images by digest."""

from __future__ import annotations

import re
import tomllib

from tests.support.paths import REPO_ROOT

_PIN = re.compile(r"(?P<name>[A-Za-z0-9_.\-]+)(\[[^\]]+\])?==(?P<version>[^\s;]+)")


def test_direct_python_dependencies_are_pinned_and_match_the_lock():
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked = {package["name"]: package for package in lock["package"]}
    specs = project["project"]["dependencies"] + project["dependency-groups"]["dev"]
    assert specs
    for spec in specs:
        match = _PIN.fullmatch(spec)
        assert match, f"{spec!r} is not pinned with =="
        name = match["name"].lower().replace("_", "-")
        assert locked[name]["version"] == match["version"], spec
        # uv.lock records the sha256 of every artifact it downloaded from PyPI
        assert all("hash" in wheel for wheel in locked[name].get("wheels", [])), name


def test_container_images_are_pinned_by_digest():
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    images = [i for i in re.findall(r"^\s*image:\s*(\S+)", compose, re.M) if i != "athena:local"]
    images += re.findall(r"^FROM\s+(\S+)", dockerfile, re.M)
    assert len(images) >= 6
    for image in images:
        assert re.search(r":[\w.\-]+@sha256:[0-9a-f]{64}$", image), f"{image} is not pinned to a tag and digest"
