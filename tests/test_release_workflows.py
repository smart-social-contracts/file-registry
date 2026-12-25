"""The release is built with a read-only token, from pinned inputs only, on the template pinned by sha256.

The job that may write builds nothing and publishes the files the build job made; every action is named by its
commit, every tool by its version, Casals by a tag whose commit the build checks, and the backend is built on the
CPython template scripts/basilisk_template.py pins. As Casals' tests/unit/test_release_assets.py holds Casals to it.
"""

import hashlib
import importlib.util
import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def steps_by_name(name: str) -> dict:
    return {s["name"]: s for job in workflow(name)["jobs"].values() for s in job.get("steps", []) if "name" in s}


def test_the_job_that_may_write_builds_nothing_and_publishes_what_the_build_made():
    """The build runs with a read-only token; the job that drafts the release only takes its files."""
    for path in sorted(WORKFLOWS.glob("*.yml")):
        doc = yaml.safe_load(path.read_text())
        assert doc.get("permissions") == {"contents": "read"}, f"{path.name}: the default token is not read-only"
        for job_name, job in doc["jobs"].items():
            if "write" in (job.get("permissions") or {}).get("contents", "") and "steps" in job:
                assert not any("run" in s for s in job["steps"]), f"{path.name} {job_name} runs commands with a write token"
                assert all(re.search(r"@[0-9a-f]{40}$", s["uses"]) for s in job["steps"]), job_name
    jobs = workflow("release.yml")["jobs"]
    assert jobs["build"]["permissions"] == {"contents": "read"} and jobs["release"]["needs"] == "build"
    made = jobs["build"]["steps"][-1]["with"]["path"].split()
    assert sorted(made) == sorted(steps_by_name("release.yml")["Create GitHub Release"]["with"]["files"].split())


def test_every_action_and_tool_in_the_workflows_names_its_version():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text()
        for uses in re.findall(r"uses:\s*(\S+)", text):
            assert uses.startswith("./") or re.search(r"@[0-9a-f]{40}$", uses), f"{path.name}: {uses}"
        commands = [line.split("#")[0] for line in text.splitlines()
                    if not line.strip().startswith(("#", "name:", "- name:"))]
        for line in commands:
            for tool, rest in re.findall(r"(pip install|npm (?:i|install) -g) ([^&;|]+)", line):
                for arg in rest.replace("\\", " ").split():
                    if tool.startswith("npm"):
                        assert "@" in arg.lstrip("@"), f"{path.name}: npm {arg} names no version"
                    elif arg[0] not in "-$\"'/" and not arg.endswith((".txt", ".whl")):
                        assert "==" in arg, f"{path.name}: pip install {arg} names no version"
    for req in ("requirements.txt", "requirements-dev.txt"):
        for line in (ROOT / req).read_text().split("\n"):
            assert not line or line.startswith("-r ") or "==" in line, f"{req}: {line}"


def test_the_build_installs_basilisk_and_what_its_toolkit_pulls_in_each_at_one_version():
    pins = dict(line.split("==") for line in (ROOT / "requirements.txt").read_text().split())
    assert set(pins) == {"ic-basilisk", "ic-basilisk-toolkit", "ic-python-db", "ic-python-logging"}


def test_the_same_wasm_gives_the_same_wasm_gz():
    """A gzip header records a file name and a time unless told not to (gzip -n)."""
    gzips = [line.split("#")[0].split() for path in sorted(WORKFLOWS.glob("*.yml"))
             for line in path.read_text().splitlines() if line.strip().startswith("gzip ")]
    assert gzips and all(cmd[1].startswith("-") and "n" in cmd[1] for cmd in gzips), gzips


def test_casals_is_cloned_at_a_tag_whose_commit_the_build_checks():
    step = steps_by_name("release.yml")["Pack release assets"]
    assert re.fullmatch(r"v\d+\.\d+\.\d+", step["env"]["CASALS_TAG"])
    assert re.fullmatch(r"[0-9a-f]{40}", step["env"]["CASALS_COMMIT"])
    assert '--branch "$CASALS_TAG"' in step["run"]
    assert '[ "$(git -C /tmp/casals rev-parse HEAD)" = "$CASALS_COMMIT" ]' in step["run"]


# -- the pinned CPython template ----------------------------------------------------------------------------------------

spec = importlib.util.spec_from_file_location("basilisk_template", ROOT / "scripts" / "basilisk_template.py")
template = importlib.util.module_from_spec(spec)
spec.loader.exec_module(template)


def test_the_backend_is_built_on_the_pinned_template_of_the_basilisk_it_installs():
    steps = workflow("release.yml")["jobs"]["build"]["steps"]
    runs = [s.get("run") or "" for s in steps]
    pinned = next(i for i, r in enumerate(runs) if "scripts/basilisk_template.py" in r)
    built = next(i for i, r in enumerate(runs) if "make build" in r)
    assert pinned < built and '[ -f "$BASILISK_TEMPLATE_WASM" ] ||' in runs[built]
    assert re.findall(r"ic-basilisk==([\d.]+)", (ROOT / "requirements.txt").read_text()) == [
        template.BASILISK_VERSION]
    assert template.TEMPLATE_SHA256 == "97f085cc38dc1ba2d848b65663929802f589ed50ee1e18bc476b7523e7a71e9b"


def test_every_backend_build_takes_the_pinned_template_and_one_hash_seed():
    """The release builds with `make build`, as a developer does. basilisk orders the method metadata it embeds by
    Python's hash seed: one seed, one wasm per commit."""
    recipe = (ROOT / "Makefile").read_text().split("build-backend:\n", 1)[1].split("\n\n", 1)[0]
    pinned, built = recipe.index("python3 scripts/basilisk_template.py"), recipe.index("python3 -m basilisk")
    assert pinned < built and 'BASILISK_TEMPLATE_WASM="$$template"' in recipe and '[ -f "$$template" ] ||' in recipe
    assert "PYTHONHASHSEED=0" in recipe[:built]
    builds = [line for path in WORKFLOWS.glob("*.yml") for line in path.read_text().splitlines()
              if "-m basilisk" in line or "make build" in line]
    assert builds == ["          make build"]
    conftest = (ROOT / "tests" / "conftest.py").read_text()  # the integration tests' build too
    assert '["make", "build-backend"]' in conftest and "basilisk" not in conftest


def test_the_release_checks_that_the_build_emits_the_committed_did():
    runs = [s.get("run") or "" for s in workflow("release.yml")["jobs"]["build"]["steps"]]
    built = next(i for i, r in enumerate(runs) if "make build" in r)
    assert runs[built].index("rm ic_file_registry.did") < runs[built].index("make build")
    assert runs[built + 1] == "git diff --exit-code -- ic_file_registry.did"


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(template, "TEMPLATE_SHA256", hashlib.sha256(b"the template").hexdigest())


def test_a_download_reaches_the_cache_only_when_it_matches(cache):
    def fetch(data):
        return lambda url, path: pathlib.Path(path).write_bytes(data)

    with pytest.raises(SystemExit, match="not the pinned"):
        template.ensure(fetch(b"another template"))
    assert not template.cache_path().exists()
    assert template.ensure(fetch(b"the template")).read_bytes() == b"the template"
    template.cache_path().write_bytes(b"changed in the cache")
    with pytest.raises(SystemExit, match="refusing to build on it"):
        template.ensure(fetch(b"the template"))
