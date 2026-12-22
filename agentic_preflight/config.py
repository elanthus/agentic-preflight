"""``.agentic-preflight.toml`` loading.

Repo config (committed, at the repo root) layers over user config
(``~/.config/agentic-preflight/config.toml``). Merging is per *section*, one level
deep: a section present in the repo file replaces the user's section wholesale
rather than merging key-by-key, so a reader of the committed file can tell what
is in force without knowing the reader's home directory.

``[telemetry]`` is the exception. It describes the user's machine, not the
project, so a repository section can only turn telemetry off
(:func:`merge_telemetry`).

Unknown keys are errors that name the key, because a silently ignored typo in
a config that governs a safety gate would weaken the gate without any signal.
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from .digests import json_digest

REPO_CONFIG_NAME = ".agentic-preflight.toml"
USER_CONFIG_NAME = "config.toml"

from .diff import DEFAULT_EXCLUDE  # noqa: E402


class ConfigError(Exception):
    """Configuration is malformed, unknown, or invalid."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


SeverityName = Literal["critical", "high", "medium", "low"]
RiskName = Literal["low", "medium", "high"]


def _default_blocking_severities() -> list[SeverityName]:
    return ["critical", "high"]


def _repo_relative_pattern(value: str) -> str:
    normalized = value.replace("\\", "/")
    if (
        not normalized
        or normalized.startswith("/")
        or PureWindowsPath(value).drive
        or ".." in normalized.split("/")
    ):
        raise ValueError("patterns must be non-empty, repo-relative, and may not contain '..'")
    # Normalize only for validation; preserve accepted snapshot bytes and glob semantics.
    return value


RepoRelativePattern = Annotated[str, AfterValidator(_repo_relative_pattern)]


#: The default bound on a fetch, notes fetch, remote query, or push.
DEFAULT_NETWORK_TIMEOUT_SECONDS = 600


class GeneralSection(_Section):
    base_ref: str = "main"
    #: Seconds a Git command that contacts the remote may run before it is stopped.
    network_timeout_seconds: int = Field(default=DEFAULT_NETWORK_TIMEOUT_SECONDS, ge=1)

    @model_serializer(mode="wrap")
    def omit_defaults(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Omitting the default keeps snapshots, and the digests over them, identical
        # to those that releases without this key wrote.
        data = handler(self)
        if self.network_timeout_seconds == DEFAULT_NETWORK_TIMEOUT_SECONDS:
            data.pop("network_timeout_seconds", None)
        return data


class CommandsSection(_Section):
    lint: str | None = None
    test: str | None = None


class StageSection(_Section):
    timeout_seconds: int = Field(default=600, ge=1)
    max_attempts: int = Field(default=5, ge=1)
    max_restarts: int = Field(default=5, ge=1)


class ReviewContractsSection(_Section):
    enabled: bool = False
    planner_command: str | None = None
    image: str | None = None
    max_checks: int = Field(default=8, ge=1, le=32)
    timeout_seconds: int = Field(default=10, ge=1, le=60)
    total_timeout_seconds: int = Field(default=60, ge=1, le=300)
    max_output_bytes: int = Field(default=16_384, ge=256, le=65_536)

    @model_validator(mode="after")
    def pinned_image(self) -> ReviewContractsSection:
        if self.image is not None and not re.fullmatch(
            r"(?:[A-Za-z0-9][A-Za-z0-9._:/-]*@)?sha256:[0-9a-f]{64}", self.image
        ):
            raise ValueError(
                "contract image must be pinned by a sha256 image ID or repository digest"
            )
        return self


class ReviewSection(_Section):
    blocking_severities: list[SeverityName] = Field(default_factory=_default_blocking_severities)
    max_findings: int = Field(default=50, ge=1)
    executor: Literal["in_harness", "command"] = "in_harness"
    command: str | None = None
    require_command_for: list[RiskName] = Field(default_factory=list)
    trusted_paths: list[RepoRelativePattern] = Field(default_factory=list)
    """Paths the reviewer depends on. A change to one needs human review."""
    contracts: ReviewContractsSection = Field(default_factory=ReviewContractsSection)

    @model_serializer(mode="wrap")
    def omit_defaults(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Omitting default values keeps snapshots, and the digests over them, identical
        # to those that releases without these keys wrote.
        data = handler(self)
        if self.contracts == ReviewContractsSection():
            data.pop("contracts", None)
        if not self.trusted_paths:
            data.pop("trusted_paths", None)
        return data


class PolicySection(_Section):
    """Deterministic risk rules layered underneath the agent's findings."""

    human_review_paths: list[RepoRelativePattern] = Field(default_factory=list)
    high_risk_paths: list[RepoRelativePattern] = Field(default_factory=list)
    medium_risk_paths: list[RepoRelativePattern] = Field(default_factory=list)


class DocsSection(_Section):
    enabled: bool = True
    paths: list[str] = Field(default_factory=list)
    require_changelog: bool = False
    blocking_severities: list[SeverityName] = Field(default_factory=_default_blocking_severities)


class ContextSection(_Section):
    """Deterministic repository context delivered beside the review diff."""

    enabled: bool = True
    max_bytes: int = Field(default=24_000, ge=1)
    entry_max_bytes: int = Field(default=4_000, ge=1)
    extra_paths: list[RepoRelativePattern] = Field(default_factory=list)


class DiffSection(_Section):
    """The budget tripwire. Over ``max_bytes``, `context` refuses rather than
    truncating; ``exclude`` is the intended remedy and ships pre-loaded with the
    usual generated-file noise."""

    max_bytes: int = Field(default=200_000, ge=1)
    exclude: list[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDE))


class WorktreeSection(_Section):
    root: str | None = None
    mode: Literal["in_place", "reusable", "strict"] = "in_place"
    copy_files: list[str] = Field(default_factory=lambda: [".env"])
    setup_command: str | None = None


class GateSection(_Section):
    mode: Literal["token", "manual"] = "token"


class PRSection(_Section):
    mode: Literal["auto", "manual"] = "auto"
    automated_cleanup: bool = False


class ApprovalSection(_Section):
    mode: Literal["manual_merge", "environment", "peer_review", "owner_review"] = "manual_merge"
    environment: str = "high-risk-review"
    reviewer: str = ""

    @model_validator(mode="after")
    def nonempty_environment(self) -> ApprovalSection:
        if self.mode == "owner_review" and not self.reviewer.strip():
            raise ValueError("reviewer must not be empty for owner_review")
        if self.mode == "environment" and not self.environment.strip():
            raise ValueError("environment must not be empty")
        return self


class HookSection(_Section):
    allow_force_push: bool = False


class HostedTelemetrySection(_Section):
    """User-defined correspondence between GitHub checks and local stages."""

    local_equivalent_checks: dict[str, Literal["review", "docs", "lint", "test"]] | None = None


class TelemetrySection(_Section):
    """Where finished runs and hook decisions are recorded for the user, on this machine only.

    Telemetry is derived output. The section is excluded from configuration
    snapshots, so it never changes a configuration digest, never binds stage
    evidence, and never reaches a published attestation. It belongs in the
    user configuration file. A repository section can only turn ``mirror`` and
    ``hook_log`` off, and its ``path`` is ignored (:func:`merge_telemetry`).
    """

    # Strict, so a repository's ``1`` or ``"yes"`` cannot pass as something other
    # than ``true`` and turn on a file the user turned off (:func:`merge_telemetry`).
    hosted: HostedTelemetrySection = Field(default_factory=HostedTelemetrySection)
    mirror: StrictBool = True
    #: Append each pre-push hook decision to ``hook-decisions.jsonl``.
    hook_log: StrictBool = True
    path: str | None = None

    @field_validator("path")
    @classmethod
    def absolute_path(cls, value: str | None) -> str | None:
        if value is not None and not Path(value).expanduser().is_absolute():
            raise ValueError("path must be absolute or start with ~")
        return value


class RetentionSection(_Section):
    """How long ``gc`` keeps finished run records in the clone's run store.

    Housekeeping, like telemetry: excluded from configuration snapshots, so it
    never changes a configuration digest or binds stage evidence.
    """

    #: Days since a reclaimed run record last changed before ``gc`` deletes it. 0 keeps all.
    run_days: int = Field(default=90, ge=0)


class RecordsSection(_Section):
    """Whether ``mergeback`` publishes a records bundle that the note pins.

    Excluded from configuration snapshots, like telemetry and retention, so it
    never changes a configuration digest or binds stage evidence. A verifier
    reads it from the protected base: there, ``publish = true`` requires every
    note to name a bundle.
    """

    # Strict, so ``1`` or ``"yes"`` cannot pass for ``true`` in a policy that
    # decides what verification accepts.
    publish: StrictBool = False


class AttestationSection(_Section):
    """What ``verify SHA --signature`` accepts (ADR 0004).

    Excluded from configuration snapshots, like ``[records]``, so it never changes a
    configuration digest. A verifier reads it from the protected base, so a branch
    cannot turn it off: there, ``require_signature = true`` makes a missing signature
    fail ``verify SHA --signature``. Plain ``verify SHA`` ignores it, because the
    hosted verifier runs before the signature exists.
    """

    # Strict, like [records] publish, because it decides what verification accepts.
    require_signature: StrictBool = False


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def discard_retired_sections(cls, value: object) -> object:
        """Normalize retired sections for every config reader without changing raw snapshots."""
        if isinstance(value, dict):
            return {
                key: body for key, body in value.items() if (key, "*") not in REMOVED_CONFIG_KEYS
            }
        return value

    general: GeneralSection = Field(default_factory=GeneralSection)
    commands: CommandsSection = Field(default_factory=CommandsSection)
    stage: StageSection = Field(default_factory=StageSection)
    review: ReviewSection = Field(default_factory=ReviewSection)
    policy: PolicySection = Field(default_factory=PolicySection)
    docs: DocsSection = Field(default_factory=DocsSection)
    context: ContextSection = Field(default_factory=ContextSection)
    diff: DiffSection = Field(default_factory=DiffSection)
    worktree: WorktreeSection = Field(default_factory=WorktreeSection)
    gate: GateSection = Field(default_factory=GateSection)
    pr: PRSection = Field(default_factory=PRSection)
    approval: ApprovalSection = Field(default_factory=ApprovalSection)
    hook: HookSection = Field(default_factory=HookSection)
    # Excluded from model dumps: snapshots and their digests stay free of telemetry,
    # housekeeping, records publication, and signature policy settings.
    telemetry: TelemetrySection = Field(default_factory=TelemetrySection, exclude=True)
    retention: RetentionSection = Field(default_factory=RetentionSection, exclude=True)
    records: RecordsSection = Field(default_factory=RecordsSection, exclude=True)
    attestation: AttestationSection = Field(default_factory=AttestationSection, exclude=True)


# Keys an earlier release accepted and a later one removed, as (section, key).
# Individual keys are ignored in historical snapshots, and in configuration files only
# by the telemetry-reading commands (``load_config(tolerate_removed_keys=True)``), with
# a user warning. Every other reader rejects them as unknown keys. A wildcard retires an
# entire section, ignored everywhere with a user warning.
REMOVED_CONFIG_KEYS: frozenset[tuple[str, str]] = frozenset(
    {
        ("reuse", "*"),
        ("ci", "*"),
        ("hook", "enabled"),
    }
)


def _without_removed_keys(
    section: str, values: dict[str, Any], *, warn_source: Path | None = None
) -> dict[str, Any]:
    """Return ``values`` without the individual removed keys of ``section``.

    ``warn_source`` names the configuration file to print one stderr warning for each
    dropped key. ``None`` drops silently, for historical snapshots.
    """
    kept: dict[str, Any] = {}
    for key, value in values.items():
        if (section, key) in REMOVED_CONFIG_KEYS:
            if warn_source is not None:
                print(
                    f"agentic-preflight: ignoring removed [{section}] {key} configuration in {warn_source}; this key is no longer used",
                    file=sys.stderr,
                )
            continue
        kept[key] = value
    return kept


def snapshot_config(snapshot: dict[str, Any]) -> Config:
    """Validate an attested config snapshot, ignoring keys a later release removed."""
    cleaned: dict[str, Any] = {}
    for section, body in snapshot.items():
        if (section, "*") in REMOVED_CONFIG_KEYS:
            continue
        if isinstance(body, dict):
            body = _without_removed_keys(section, body)
        cleaned[section] = body
    return Config.model_validate(cleaned)


@lru_cache(maxsize=32)
def _snapshot_run_settings(snapshot_json: str) -> tuple[int, str]:
    snapshot = json.loads(snapshot_json)
    cfg = snapshot_config(snapshot)
    return cfg.stage.max_restarts, cfg.worktree.mode


def snapshot_run_settings(snapshot: dict[str, Any]) -> tuple[int, str]:
    """Cache validated immutable run settings by full snapshot content."""
    key = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return _snapshot_run_settings(key)


def config_digest(snapshot: dict[str, Any]) -> str:
    """Return the stable digest used to bind validation evidence to config."""
    return json_digest(snapshot)


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except (ValueError, RecursionError) as exc:
        # ``ValueError`` covers a syntax error, bytes that are not UTF-8, and a huge integer.
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc


def _describe(exc: ValidationError, sources: dict[str, Path], default_source: Path) -> str:
    by_source: dict[Path, list[str]] = {}
    for error in exc.errors():
        top = str(error["loc"][0]) if error["loc"] else ""
        key = f"{top}.{error['loc'][1]}" if len(error["loc"]) > 1 else top
        parts = by_source.setdefault(sources.get(key, sources.get(top, default_source)), [])
        location = ".".join(str(item) for item in error["loc"])
        if error["type"] == "extra_forbidden":
            parts.append(f"unknown key {location!r}")
        else:
            keys = error["loc"][1:]
            label = f"[{top}] {'.'.join(map(str, keys))}" if keys else top or "<root>"
            detail = error["msg"]
            if error["type"] == "literal_error":
                detail += f"; got {error['input']!r}"
            parts.append(f"{label}: {detail}")
    if not by_source:
        return f"invalid configuration in {default_source}: validation failed"
    return "\n".join(
        f"invalid configuration in {source}: " + "; ".join(parts)
        for source, parts in by_source.items()
    )


def _repo_telemetry_applies(key: str, value: Any) -> bool:
    """Whether a repository ``[telemetry]`` value replaces the user's (:func:`merge_telemetry`)."""
    return key not in {"path", "hosted"} and not (key in {"mirror", "hook_log"} and value is True)


def merge_telemetry(user: Any, repo: Any, *, warn_source: Path | None = None) -> Any:
    """Layer a repository ``[telemetry]`` section over the user's, before validation.

    A cloned repository must not choose where this machine writes files, or turn
    on logging the user turned off. So the repository's ``path`` is dropped whatever
    its value. The repository cannot set the hosted check mapping either. A ``mirror`` or ``hook_log`` of ``true`` keeps the user's value.
    Any other value, ``false`` or one that is invalid, applies, so validation still
    names a bad ``mirror`` or ``hook_log`` value or an unknown key. A user section
    that is not a table is returned unchanged, so validation reports it instead of
    the repository hiding it. ``warn_source`` names the repository file to print a
    stderr warning for a dropped ``path`` or ``hosted`` setting. ``None`` drops it silently.
    """
    if user is not None and not isinstance(user, dict):
        return user
    if not isinstance(repo, dict):
        return repo
    merged: dict[str, Any] = dict(user) if isinstance(user, dict) else {}
    for key, value in repo.items():
        if key in {"path", "hosted"}:
            if warn_source is not None:
                print(
                    f"agentic-preflight: ignoring [telemetry] {key} in {warn_source}; set it in your user configuration file",
                    file=sys.stderr,
                )
            continue
        if _repo_telemetry_applies(key, value):
            merged[key] = value
    return merged


def load_config(
    repo_root: Path | str,
    *,
    user_config_dir: Path | str | None = None,
    tolerate_removed_keys: bool = False,
) -> Config:
    """Load and merge the user and repository configuration.

    ``tolerate_removed_keys`` makes an individual key in :data:`REMOVED_CONFIG_KEYS`
    a warning on stderr instead of a :class:`ConfigError`. Commands that only read
    derived data, such as ``telemetry rebuild`` and ``report``, use it so that a
    stale key in a repository file does not keep the user from their own telemetry.
    Workflow commands keep the strict default: an unknown key there is an error.
    """
    return load_config_layers(
        repo_root, user_config_dir=user_config_dir, tolerate_removed_keys=tolerate_removed_keys
    )[0]


def load_config_layers(
    repo_root: Path | str,
    *,
    user_config_dir: Path | str | None = None,
    tolerate_removed_keys: bool = False,
) -> tuple[Config, list[str]]:
    """Load configuration as :func:`load_config` does, and name the user-level sections.

    The second value lists, sorted, the sections in force that came from the user
    configuration file because the repository file has no section of that name.
    A published attestation leaves them out (:mod:`agentic_preflight.public_config`).
    """
    repo_root = Path(repo_root)
    if user_config_dir is None:
        user_config_dir = Path.home() / ".config" / "agentic-preflight"
    user_config_dir = Path(user_config_dir)

    merged: dict[str, Any] = {}
    sources: dict[str, Path] = {}
    user_sections: set[str] = set()

    user_file = user_config_dir / USER_CONFIG_NAME
    repo_file = repo_root / REPO_CONFIG_NAME
    for path in (user_file, repo_file):
        if not path.exists():
            continue
        for section, values in _read_toml(path).items():
            if (section, "*") in REMOVED_CONFIG_KEYS:
                print(
                    f"agentic-preflight: ignoring removed [{section}] configuration in {path}; this section is no longer used",
                    file=sys.stderr,
                )
                continue
            if tolerate_removed_keys and isinstance(values, dict):
                values = _without_removed_keys(section, values, warn_source=path)
            if section == "telemetry" and path == repo_file:
                user_values, repo_values = merged.get(section), values
                values = merge_telemetry(user_values, repo_values, warn_source=path)
                if user_values is not None and values is user_values:
                    continue  # the user's malformed section stands, and names its file
                if isinstance(user_values, dict) and isinstance(repo_values, dict):
                    # A value the repository did not override is still the user
                    # file's, so a validation error must name that file.
                    for name in user_values:
                        if name not in repo_values or not _repo_telemetry_applies(
                            name, repo_values[name]
                        ):
                            sources[f"{section}.{name}"] = user_file
            merged[section] = values
            sources[section] = path
            if path == user_file:
                user_sections.add(section)
            else:
                user_sections.discard(section)

    try:
        cfg = Config.model_validate(merged)
    except ValidationError as exc:
        raise ConfigError(_describe(exc, sources, repo_file)) from exc

    return cfg, sorted(user_sections)


def committed_config(repo: Path | str, revision: str) -> Config:
    """Read protected configuration at a revision, defaulting when absent."""
    from . import gitx

    # Reading the file first costs one Git process when it exists, which it does in
    # every configured repository. Only a failed read asks whether the file is absent,
    # so a missing file still means the defaults and any other failure still raises.
    shown = gitx.run(repo, "show", f"{revision}:{REPO_CONFIG_NAME}", check=False)
    if shown.returncode:
        if not gitx.out(repo, "ls-tree", "--name-only", revision, "--", REPO_CONFIG_NAME):
            return Config()
        raise gitx.GitError(
            ["show", f"{revision}:{REPO_CONFIG_NAME}"], shown.returncode, shown.stderr
        )
    try:
        policy = tomllib.loads(shown.stdout.strip())
        if "telemetry" in policy:
            # The same repository rule load_config applies, so a protected base
            # that load_config accepts also verifies.
            policy["telemetry"] = merge_telemetry(None, policy["telemetry"])
        return Config.model_validate(policy)
    except ValueError as exc:
        raise ValueError(f"invalid protected policy: {exc}") from exc


def committed_context(
    repo: Path | str, revision: str, *, user_config_dir: Path | str | None = None
) -> ContextSection:
    """Return ``[context]`` as :func:`load_config` merges it, reading the repository file at ``revision``.

    Review grounding passes the run's merge base, so a branch cannot disable or shrink
    the grounding delivered for its own review. As in :func:`load_config`, a repository
    section replaces the user section, and a section only the user file sets applies.
    """
    from . import gitx

    section: Any = None
    if gitx.out(repo, "ls-tree", "--name-only", revision, "--", REPO_CONFIG_NAME):
        try:
            committed = tomllib.loads(gitx.out(repo, "show", f"{revision}:{REPO_CONFIG_NAME}"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{REPO_CONFIG_NAME} at {revision} is not valid TOML: {exc}") from exc
        section = committed.get("context")
    if section is None:
        if user_config_dir is None:
            user_config_dir = Path.home() / ".config" / "agentic-preflight"
        user_file = Path(user_config_dir) / USER_CONFIG_NAME
        if user_file.exists():
            section = _read_toml(user_file).get("context")
    try:
        return ContextSection.model_validate(section if section is not None else {})
    except ValidationError as exc:
        raise ConfigError(f"invalid [context] configuration at {revision}: {exc}") from exc
