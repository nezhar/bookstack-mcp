"""What CI builds from is pinned, and CI checks it: the supply-chain controls of
docs/security.md.

The workflows, compose files and Dockerfiles are parsed, not searched as text, so a comment
or a renamed key cannot stand in for a control."""

import os
import re
import shlex
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"

# The BookStack fixture runs every tested BookStack version by tag (the matrix sets it) next to
# MariaDB by tag: test data only, named in docs/security.md under "Residual risks".
FIXTURE_COMPOSE = {"tests/integration/compose.yml"}
# The one write scope a workflow holds: the nightly job that opens an issue for a new release.
WRITE_SCOPES = {("nightly.yml", "release-issue"): {"issues": "write"}}

_DIGEST = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_ASSIGNMENT = re.compile(r"\w+=.*", re.DOTALL)
_PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")
_UV_VERSION = re.compile(r"\d+\.\d+\.\d+")
# The release in the comment Dependabot keeps after an action's commit: `@<sha> # v3.99.7`.
_TRUFFLEHOG_RELEASE = re.compile(
    r"uses:\s*trufflesecurity/trufflehog@[0-9a-f]{40}\s+#\s*v(\d+\.\d+\.\d+)\s*$", re.MULTILINE
)
# `|| true`, `|| :`, `set +e` and the like let a failing command pass.
_IGNORES_FAILURE = re.compile(
    r"\|\|\s*(?:true|:)(?![\w-])|\bset\s+\+e\b|\bset\s+\+o\s+errexit\b|--no-fail\b"
)
# Installs that bypass uv.lock.
_UNLOCKED_INSTALL = re.compile(
    r"\bpip3?\s+install\b|-m\s+pip\b|\buv\s+(?:pip|add|tool)\b|\buvx\b|\bpipx\b"
    r"|\buv\b[^\n;&|]*\s--with\b"
)
_PUNCTUATION = ";&|()\n"
# Flags of `docker run`, `create` and `pull` that take no value; every other flag does.
_BOOL_FLAGS = {
    "--rm",
    "--detach",
    "--interactive",
    "--tty",
    "--init",
    "--privileged",
    "--read-only",
    "--publish-all",
    "--all-tags",
    "--quiet",
    "--disable-content-trust",
    "--no-healthcheck",
}
_BOOL_SHORT = set("ditPqa")


class _ComposeLoader(yaml.SafeLoader):
    """The safe loader, that also reads compose's `!override` before a list."""


_ComposeLoader.add_constructor(
    "!override", lambda loader, node: loader.construct_sequence(node, deep=True)
)


def _load(path: Path) -> Any:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)  # noqa: S506


def _workflow_paths() -> list[Path]:
    return sorted([*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")])


def _workflows() -> list[tuple[str, dict[str, Any]]]:
    return [(path.name, _load(path)) for path in _workflow_paths()]


def _jobs() -> Iterator[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """(workflow, job id, job, workflow) for every job."""
    for name, workflow in _workflows():
        for job_id, job in workflow["jobs"].items():
            yield name, job_id, job, workflow


def _steps() -> Iterator[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """(workflow, job id, step, job, workflow) for every step."""
    for name, job_id, job, workflow in _jobs():
        for step in job.get("steps", []):
            yield name, job_id, step, job, workflow


def _repo_files(*patterns: str) -> list[Path]:
    """Files in the repository matching a pattern, outside hidden directories and virtualenvs."""
    found = []
    for directory, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".")
            and d not in {"__pycache__", "node_modules"}
            and not (Path(directory, d) / "pyvenv.cfg").exists()
        ]
        found += [Path(directory, f) for f in filenames if any(Path(f).match(p) for p in patterns)]
    return sorted(found)


def _commands(script: str) -> list[list[str]]:
    """The simple commands of a shell script, as words."""
    text = "\n".join(
        line
        for line in script.replace("\\\n", " ").splitlines()
        if not line.lstrip().startswith("#")
    )
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token and not token.strip(_PUNCTUATION):
            commands.append([])
        else:
            commands[-1].append(token)
    return [command for command in commands if command]


def _program(command: list[str], name: str) -> tuple[str, list[str]] | None:
    """(subcommand, arguments) when the command runs `name`, after any variable assignments."""
    words = list(command)
    while words and _ASSIGNMENT.fullmatch(words[0]):
        words.pop(0)
    if len(words) < 2 or Path(words[0]).name != name:
        return None
    return words[1], words[2:]


def _docker(command: list[str]) -> tuple[str, list[str]] | None:
    """(subcommand, arguments) when the command runs docker."""
    docker = _program(command, "docker")
    if docker is None:
        return None
    sub, rest = docker
    if sub in {"container", "image", "buildx"} and rest:
        sub, rest = rest[0], rest[1:]
    return sub, rest


def _image_argument(arguments: list[str]) -> str:
    """The image of `docker run`, `create` or `pull`: the first word that is no flag or value."""
    words = iter(arguments)
    for word in words:
        if not word.startswith("-") or word == "-":
            return word
        if "=" in word or word in _BOOL_FLAGS:
            continue
        if word.startswith("--"):
            next(words, None)
            continue
        for i, letter in enumerate(word[1:], start=1):
            if letter not in _BOOL_SHORT:
                if i == len(word) - 1:
                    next(words, None)
                break
    return ""


def _flag_values(arguments: list[str], *flags: str) -> list[str]:
    values = []
    for i, word in enumerate(arguments):
        for flag in flags:
            if word == flag and i + 1 < len(arguments):
                values.append(arguments[i + 1])
            elif flag.startswith("--") and word.startswith(flag + "="):
                values.append(word.split("=", 1)[1])
    return values


def _run_images() -> Iterator[tuple[str, str]]:
    """(where, image) for every image a workflow runs, except those it builds itself."""
    for name, workflow in _workflows():
        built: set[str] = set()
        runs: list[tuple[str, str]] = []
        for job_id, job in workflow["jobs"].items():
            container = job.get("container")
            if container is not None:
                image = container if isinstance(container, str) else container.get("image", "")
                runs.append((f"{name} {job_id} container", image))
            for service_id, service in (job.get("services") or {}).items():
                runs.append((f"{name} {job_id} service {service_id}", service.get("image", "")))
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                if uses.startswith("docker://"):
                    runs.append((f"{name} {job_id} uses", uses.removeprefix("docker://")))
                for command in _commands(step.get("run", "")):
                    docker = _docker(command)
                    if docker is None:
                        continue
                    sub, arguments = docker
                    if sub in {"run", "create", "pull"}:
                        runs.append((f"{name} {job_id} docker {sub}", _image_argument(arguments)))
                    elif sub == "build":
                        built.update(_flag_values(arguments, "-t", "--tag"))
        yield from ((where, image) for where, image in runs if image not in built)


def _compose_paths() -> list[Path]:
    """Every compose file: those in the repository and those a workflow starts."""
    paths = set(_repo_files("compose*.yml", "compose*.yaml", "docker-compose*.y*ml"))
    for _, _, step, _, _ in _steps():
        for command in _commands(step.get("run", "")):
            docker = _docker(command)
            if docker is not None and docker[0] == "compose":
                paths.update(ROOT / f for f in _flag_values(docker[1], "-f", "--file"))
    return sorted(paths)


def _dockerfiles() -> list[Path]:
    return _repo_files("Dockerfile", "Dockerfile.*", "*.Dockerfile")


def _instructions(path: Path) -> Iterator[tuple[str, list[str]]]:
    """(instruction, words) for every instruction of a Dockerfile."""
    text = re.sub(r"\\\n", " ", path.read_text(encoding="utf-8"))
    for line in text.splitlines():
        words = line.split()
        if words and not words[0].startswith("#"):
            yield words[0].upper(), words[1:]


def _dockerfile_images(path: Path) -> Iterator[str]:
    """Every image a Dockerfile builds from or copies out of, except its own stages."""
    stages: set[str] = set()
    count = 0
    for instruction, words in _instructions(path):
        options = [w for w in words if w.startswith("--")]
        if instruction == "FROM":
            image = [w for w in words if not w.startswith("--")][:1]
            if image and image[0].lower() not in stages | {"scratch"}:
                yield image[0]
            if len(words) >= 3 and words[-2].upper() == "AS":
                stages.add(words[-1].lower())
            stages.add(str(count))
            count += 1
        sources = [o.split("=", 1)[1] for o in options if o.startswith("--from=")]
        sources += [
            part.split("=", 1)[1]
            for o in options
            if o.startswith("--mount=")
            for part in o.removeprefix("--mount=").split(",")
            if part.startswith("from=")
        ]
        yield from (s for s in sources if s.lower() not in stages)


def _locked(arguments: list[str]) -> bool:
    """Whether uv's own options, before the command `uv run` runs, include --locked or --frozen."""
    options = []
    for word in arguments:
        if not word.startswith("-"):
            break
        options.append(word)
    return bool({"--locked", "--frozen"} & set(options))


def _env(*scopes: dict[str, Any]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for scope in scopes:
        merged.update({k: str(v) for k, v in (scope.get("env") or {}).items()})
    return merged


def test_the_workflows_are_found() -> None:
    assert {path.name for path in _workflow_paths()} >= {"ci.yml", "integration.yml", "nightly.yml"}
    assert all(workflow.get("jobs") for _, workflow in _workflows())


def test_every_action_is_pinned_to_a_commit() -> None:
    uses = [(name, job_id, job["uses"]) for name, job_id, job, _ in _jobs() if "uses" in job]
    uses += [
        (name, job_id, step["uses"]) for name, job_id, step, _, _ in _steps() if "uses" in step
    ]
    assert uses
    unpinned = [
        use
        for use in uses
        if not use[2].startswith(("./", "docker://")) and not _PINNED_ACTION.fullmatch(use[2])
    ]
    assert unpinned == []


def test_every_image_a_workflow_runs_is_pinned_by_digest() -> None:
    images = list(_run_images())
    assert any("/keycloak/" in image for _, image in images)
    assert [(where, image) for where, image in images if not _DIGEST.search(image)] == []


def test_base_images_and_compose_images_are_pinned_by_digest() -> None:
    images = [(path.name, image) for path in _dockerfiles() for image in _dockerfile_images(path)]
    for path in _compose_paths():
        if path.relative_to(ROOT).as_posix() in FIXTURE_COMPOSE:
            continue
        for service_id, service in (_load(path).get("services") or {}).items():
            # A service with `build` runs the image built here from the Dockerfiles above.
            if "image" in service and "build" not in service:
                images.append((f"{path.name} {service_id}", service["image"]))
    assert [(where, image) for where, image in images if not _DIGEST.search(image)] == []


def test_tokens_may_only_read_except_where_named() -> None:
    blocks = [(name, "", workflow.get("permissions")) for name, workflow in _workflows()]
    blocks += [
        (name, job_id, job["permissions"])
        for name, job_id, job, _ in _jobs()
        if "permissions" in job
    ]
    wider = []
    for name, job_id, block in blocks:
        allowed = WRITE_SCOPES.get((name, job_id), {})
        # Every workflow names its scopes; `write-all` or a missing block grants more.
        if not isinstance(block, dict):
            wider.append((name, job_id, block))
            continue
        wider += [
            (name, job_id, f"{scope}: {level}")
            for scope, level in block.items()
            if level not in {"read", "none"} and allowed.get(scope) != level
        ]
    assert wider == []


def test_checkouts_keep_no_credentials() -> None:
    checkouts = [
        (name, job_id, (step.get("with") or {}).get("persist-credentials"))
        for name, job_id, step, _, _ in _steps()
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert checkouts
    assert [checkout for checkout in checkouts if checkout[2] is not False] == []


def test_the_workflows_and_the_image_use_one_pinned_uv() -> None:
    setups = [
        (name, job_id, str((step.get("with") or {}).get("version", "")))
        for name, job_id, step, _, _ in _steps()
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert setups
    unpinned = [
        f"{name} {job_id}" for name, job_id, version in setups if not _UV_VERSION.fullmatch(version)
    ]
    assert unpinned == [], f"Give every astral-sh/setup-uv step `version: X.Y.Z`: {unpinned}"
    docker = sorted(
        {
            match.group(1)
            for path in _dockerfiles()
            for image in _dockerfile_images(path)
            if (match := re.fullmatch(r"ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@\S+", image))
        }
    )
    assert len(docker) == 1, (
        "The Dockerfile copies uv from one ghcr.io/astral-sh/uv:X.Y.Z@sha256:… image, with its "
        f"version as the tag; found the versions {docker}."
    )
    workflows = sorted({version for _, _, version in setups})
    # Dependabot updates the Dockerfile's uv image but not the workflows' version.
    assert workflows == docker, (
        f"Dockerfile copies uv {docker[0]}; setup-uv pins {workflows}. Set version: of every "
        f"astral-sh/setup-uv step to {docker[0]} (Dependabot bumps only the Dockerfile)."
    )


def test_dependencies_install_from_the_lockfile_only() -> None:
    uv_commands, unlocked = 0, []
    for name, job_id, step, job, workflow in _steps():
        script = step.get("run", "")
        if _UNLOCKED_INSTALL.search(script) or re.search(r"\bUV_(?:LOCKED|FROZEN)\b", script):
            unlocked.append((name, job_id, script))
        env = _env(workflow, job, step)
        locked_env = any(
            env.get(k, "").lower() in {"1", "true"} for k in ("UV_LOCKED", "UV_FROZEN")
        )
        for command in _commands(script):
            uv = _program(command, "uv")
            if uv is None or uv[0] not in {"sync", "run", "export"}:
                continue
            uv_commands += 1
            if not locked_env and not _locked(uv[1]):
                unlocked.append((name, job_id, " ".join(command)))
    for path in _dockerfiles():
        for instruction, words in _instructions(path):
            if instruction != "RUN":
                continue
            script = " ".join(w for w in words if not w.startswith("--mount="))
            if _UNLOCKED_INSTALL.search(script):
                unlocked.append((path.name, "", script))
            for command in _commands(script):
                uv = _program(command, "uv")
                if uv is not None and uv[0] in {"sync", "run", "export"} and not _locked(uv[1]):
                    unlocked.append((path.name, "", " ".join(command)))
    assert uv_commands
    assert unlocked == []


def _guarded(workflow: str, matches: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(step, job) for the steps of `workflow` that `matches`."""
    return [(step, job) for name, _, step, job, _ in _steps() if name == workflow and matches(step)]


def test_the_lock_check_audits_and_secret_scan_always_run() -> None:
    def lock_check(step: dict[str, Any]) -> bool:
        return any(c[:3] == ["uv", "lock", "--check"] for c in _commands(step.get("run", "")))

    def audit(step: dict[str, Any]) -> bool:
        commands = _commands(step.get("run", ""))
        return any(c[:2] == ["uv", "export"] for c in commands) and any(
            c[:3] == ["uv", "run", "pip-audit"] and "-r" in c for c in commands
        )

    def secret_scan(step: dict[str, Any]) -> bool:
        return step.get("uses", "").startswith("trufflesecurity/trufflehog@")

    guarded = {
        "lock check (ci.yml)": _guarded("ci.yml", lock_check),
        "audit (ci.yml)": _guarded("ci.yml", audit),
        "audit (nightly.yml)": _guarded("nightly.yml", audit),
        "secret scan (ci.yml)": _guarded("ci.yml", secret_scan),
    }
    assert {what: len(found) for what, found in guarded.items()} == dict.fromkeys(guarded, 1)
    skippable = [
        (what, key)
        for what, found in guarded.items()
        for step, job in found
        for key in ("if", "continue-on-error")
        if key in step or key in job
    ]
    skippable += [
        (what, match.group(0))
        for what, found in guarded.items()
        for step, _ in found
        for text in [step.get("run", ""), *map(str, (step.get("with") or {}).values())]
        if (match := _IGNORES_FAILURE.search(text))
    ]
    assert skippable == []
    nightly = dict(_workflows())["nightly.yml"]
    # PyYAML reads the key `on` as true.
    assert "schedule" in nightly.get("on", nightly.get(True))


def test_the_secret_scan_has_the_commits_it_scans() -> None:
    scans = [
        job
        for name, _, step, job, _ in _steps()
        if step.get("uses", "").startswith("trufflesecurity/trufflehog@")
    ]
    assert scans
    for job in scans:
        checkout = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
        assert [(s.get("with") or {}).get("fetch-depth") for s in checkout] == [0]


def test_the_secret_scan_runs_its_image_by_digest_at_the_action_release() -> None:
    # The action runs `docker run ghcr.io/trufflesecurity/trufflehog:<version>`, so `version:`
    # names the image: the action's release as the tag, with the digest of its index.
    scans = [
        (name, step)
        for name, _, step, _, _ in _steps()
        if step.get("uses", "").startswith("trufflesecurity/trufflehog@")
    ]
    assert scans
    for name, step in scans:
        releases = set(
            _TRUFFLEHOG_RELEASE.findall((WORKFLOW_DIR / name).read_text(encoding="utf-8"))
        )
        assert len(releases) == 1, (
            f"{name}: end the trufflesecurity/trufflehog@<commit> line with its release, "
            "`# vX.Y.Z`."
        )
        [release] = releases
        version = str((step.get("with") or {}).get("version", ""))
        match = re.fullmatch(r"(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}", version)
        assert match is not None and match.group(1) == release, (
            f"{name}: the TruffleHog action is v{release}, and its image is version: {version!r}. "
            f"Set version: to {release}@sha256:<digest of the multi-arch index of "
            f"ghcr.io/trufflesecurity/trufflehog:{release}> (Dependabot bumps only the action's "
            "commit)."
        )


def test_dependabot_updates_the_actions_the_dockerfile_and_the_compose_example() -> None:
    config = _load(ROOT / ".github" / "dependabot.yml")
    updates = {(u["package-ecosystem"], u["directory"]): u for u in config["updates"]}
    assert set(updates) >= {("docker", "/"), ("docker-compose", "/deploy"), ("github-actions", "/")}
    # New python:3.12-slim digests only; another Python version is a change of its own.
    ignored = {
        rule["dependency-name"]: set(rule.get("update-types", []))
        for rule in updates[("docker", "/")].get("ignore", [])
    }
    assert ignored.get("python") == {
        "version-update:semver-major",
        "version-update:semver-minor",
    }
