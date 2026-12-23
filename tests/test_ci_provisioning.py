"""The public distribution shares the fork's version, not its capabilities."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from packaging.requirements import Requirement
from packaging.utils import parse_wheel_filename


ROOT = Path(__file__).resolve().parents[1]
APPROVED_SHA256 = "a53edd7e9ebf602b66c71295c884b9a8b53aa005ab0267ca59c3a6bfb2c27e0a"


@pytest.mark.parametrize("filename", ["requirements-ci.txt", "requirements-ci.lock"])
def test_only_approved_local_wheel_can_satisfy_mempalace(filename):
    requirements = (ROOT / filename).read_text().replace("\\\n", " ")
    candidates = []
    for line in requirements.splitlines():
        if not line.strip() or line.lstrip().startswith(("#", "-")):
            continue
        spec, *hashes = line.split("--hash=")
        spec = spec.strip().replace("${MEMPALACE_WHEEL_DIR}", "/opt/wheels")
        if spec.startswith("/"):
            # uv serializes a local direct reference as a bare wheel path.
            name, *_ = parse_wheel_filename(Path(spec).name)
            spec = f"{name} @ file://{spec}"
        requirement = Requirement(spec)
        if requirement.name.lower() == "mempalace":
            candidates.append((requirement, hashes))

    assert len(candidates) == 1
    requirement, hashes = candidates[0]
    assert requirement.url, "a version pin permits the official distribution"
    url = urlsplit(requirement.url)
    assert url.scheme == "file" and not url.netloc
    assert url.path == "/opt/wheels/mempalace-3.12.0-py3-none-any.whl"
    assert not url.fragment
    assert {value.strip() for value in hashes} == {"sha256:" + APPROVED_SHA256}


def test_installed_build_has_dreaming_capabilities():
    from mempalace.dynamics import drawer_salience
    from mempalace.mcp_server import tool_find_duplicates

    assert {"strength", "stability", "access_count"} <= drawer_salience({}).keys()
    # Validate arguments without opening a palace.
    assert "error" in tool_find_duplicates(threshold=-1)
