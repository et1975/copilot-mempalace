"""The public distribution shares the fork's version, not its capabilities."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from urllib.parse import urlsplit

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import parse_wheel_filename


ROOT = Path(__file__).resolve().parents[1]
PIN = ROOT / ".github/mempalace-wheel.json"


@pytest.mark.parametrize("filename", ["requirements-ci.txt", "requirements-ci.lock"])
def test_only_approved_local_wheel_can_satisfy_mempalace(filename):
    release = json.loads(PIN.read_text())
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
    assert url.path == "/opt/wheels/" + release["filename"]
    assert not url.fragment
    assert {value.strip() for value in hashes} == {"sha256:" + release["sha256"]}


@pytest.mark.skipif(not all(shutil.which(tool) for tool in ("bash", "jq", "sha256sum")),
                    reason="requires the Ubuntu workflow's bash, jq and sha256sum")
@pytest.mark.parametrize("valid", [True, False])
def test_ci_stages_only_verified_fork_bytes(tmp_path, valid):
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["test"]["steps"]
    fetch, = (step["run"] for step in steps if step.get("name") == "Fetch verified PR-inclusive MemPalace wheel")
    release = json.loads(PIN.read_text())
    release["sha256"] = hashlib.sha256(b"reviewed wheel").hexdigest()
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / PIN.name).write_text(json.dumps(release))
    env_file = tmp_path / "github_env"
    env_file.touch()
    # Replace the network boundary, not the workflow's path or checksum handling.
    offline = """
    curl() {
      [[ "${@: -3:1}" == "$EXPECTED_URL" && "${@: -2:1}" == --output ]] || return 42
      printf '%s' "$RESPONSE" > "${@: -1}"
    }
    """
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail"], input=offline + fetch,
        cwd=tmp_path, text=True, capture_output=True,
        env={**os.environ, "CI_ROOT": str(tmp_path), "GITHUB_ENV": str(env_file),
             "EXPECTED_URL": f"https://raw.githubusercontent.com/et1975/mempalace/{release['artifact']}/{release['filename']}",
             "RESPONSE": "reviewed wheel" if valid else "substituted bytes"},
    )
    if valid:
        assert result.returncode == 0, result.stderr
        key, directory = env_file.read_text().strip().split("=", 1)
        assert key == "MEMPALACE_WHEEL_DIR"
        assert (Path(directory) / release["filename"]).read_bytes() == b"reviewed wheel"
    else:
        assert result.returncode != 0 and "FAILED" in result.stdout
        assert not env_file.read_text()
        assert not list(tmp_path.rglob("*.whl"))


def test_installed_build_has_dreaming_capabilities():
    from mempalace.dynamics import drawer_salience
    from mempalace.mcp_server import tool_find_duplicates

    assert {"strength", "stability", "access_count"} <= drawer_salience({}).keys()
    # Validate arguments without opening a palace.
    assert "error" in tool_find_duplicates(threshold=-1)
