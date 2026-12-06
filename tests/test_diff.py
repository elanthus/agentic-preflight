import pytest

from agentic_preflight import diff
from tests.conftest import commit_all, git, write


def test_bundle_captures_the_changed_set_and_full_text(feature_repo):
    base = git("rev-parse", "main", cwd=feature_repo)
    bundle = diff.build_bundle(feature_repo, base, "HEAD")
    assert bundle.files == ["src/app.py"]
    assert "loud=False" in bundle.text
    assert bundle.total_bytes == len(bundle.text.encode())


def test_bundle_splits_per_file(feature_repo):
    base = git("rev-parse", "main", cwd=feature_repo)
    write(feature_repo, "README.md", "# demo\n\nNow documented.\n")
    commit_all(feature_repo, "touch readme")

    bundle = diff.build_bundle(feature_repo, base, "HEAD")
    assert sorted(bundle.files) == ["README.md", "src/app.py"]
    assert set(bundle.per_file) == {"README.md", "src/app.py"}
    assert "Now documented" in bundle.per_file["README.md"]
    assert "Now documented" not in bundle.per_file["src/app.py"]


def test_bundle_uses_a_single_batched_diff_for_an_ordinary_change(feature_repo, monkeypatch):
    base = git("rev-parse", "main", cwd=feature_repo)
    calls = 0
    real_run = diff.gitx.run

    real_run_bytes = diff.gitx._run_bytes

    def recording_run(cwd, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_run(cwd, *args, **kwargs)

    def recording_run_bytes(cwd, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_run_bytes(cwd, *args, **kwargs)

    monkeypatch.setattr(diff.gitx, "run", recording_run)
    monkeypatch.setattr(diff.gitx, "_run_bytes", recording_run_bytes)

    bundle = diff.build_bundle(feature_repo, base, "HEAD")

    assert bundle.files == ["src/app.py"]
    # The changed-file inventory, then for the patches: the Git directory, one raw
    # inventory batch, one attribute check, and one patch batch. Blobs are read
    # by a streamed process that this count does not see.
    assert calls == 5


def test_bundle_rejects_an_incomplete_per_file_mapping(feature_repo, monkeypatch):
    base = git("rev-parse", "main", cwd=feature_repo)
    monkeypatch.setattr(diff.gitx, "diff_text_by_path", lambda *_args, **_kwargs: {})

    with pytest.raises(ValueError, match=r"missing patches for changed files: src/app\.py"):
        diff.build_bundle(feature_repo, base, "HEAD")


def test_an_empty_diff_yields_an_empty_bundle(tmp_repo):
    head = git("rev-parse", "HEAD", cwd=tmp_repo)
    bundle = diff.build_bundle(tmp_repo, head, "HEAD")
    assert bundle.files == []
    assert bundle.text == ""
    assert bundle.total_bytes == 0


def test_review_manifest_assigns_one_unit_to_each_text_hunk(tmp_repo):
    write(tmp_repo, "src/long.py", "\n".join(f"line {i}" for i in range(40)) + "\n")
    commit_all(tmp_repo, "add long source")
    base = git("rev-parse", "HEAD", cwd=tmp_repo)
    git("switch", "-c", "feature/hunks", cwd=tmp_repo)
    lines = (tmp_repo / "src" / "long.py").read_text(encoding="utf-8").splitlines()
    lines[1] = "changed near start"
    lines[37] = "changed near end"
    write(tmp_repo, "src/long.py", "\n".join(lines) + "\n")
    commit_all(tmp_repo, "change distant lines")

    bundle = diff.build_bundle(tmp_repo, base)
    manifest = diff.build_review_manifest(tmp_repo, bundle)

    assert [unit.id for unit in manifest.units] == ["U0001", "U0002"]
    assert all(unit.path == "src/long.py" for unit in manifest.units)
    assert all(unit.kind == "hunk" for unit in manifest.units)
    assert manifest.head_sha == git("rev-parse", "HEAD", cwd=tmp_repo)
    assert len(manifest.manifest) == 64


def test_review_manifest_keeps_a_non_hunk_binary_change_reviewable(tmp_repo):
    (tmp_repo / "asset.bin").write_bytes(b"before\0")
    commit_all(tmp_repo, "add binary")
    base = git("rev-parse", "HEAD", cwd=tmp_repo)
    git("switch", "-c", "feature/binary", cwd=tmp_repo)
    (tmp_repo / "asset.bin").write_bytes(b"after\0")
    commit_all(tmp_repo, "change binary")

    manifest = diff.build_review_manifest(tmp_repo, diff.build_bundle(tmp_repo, base))

    assert len(manifest.units) == 1
    assert manifest.units[0].path == "asset.bin"
    assert manifest.units[0].kind == "file"


def test_total_bytes_always_equals_the_sum_of_file_bytes(feature_repo):
    """The budget check and the per-file report must never disagree."""
    base = git("rev-parse", "main", cwd=feature_repo)
    write(feature_repo, "README.md", "# demo\n\nNow documented.\n")
    commit_all(feature_repo, "touch readme")

    bundle = diff.build_bundle(feature_repo, base, "HEAD")
    assert bundle.total_bytes == sum(bundle.file_bytes(p) for p in bundle.files)


# -- exclusion matching -----------------------------------------------------


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("uv.lock", "*.lock"),
        ("nested/dir/uv.lock", "*.lock"),
        ("package-lock.json", "*-lock.json"),
        ("vendor/rack/lib.rb", "vendor/**"),
        ("static/app.min.js", "**/*.min.js"),
        ("app.min.js", "**/*.min.js"),
        ("docs/guide.md", "docs/**/guide.md"),
        ("docs/v1.md", "docs/**/*.md"),
        ("src/__snapshots__/a.snap", "**/__snapshots__/**"),
    ],
)
def test_patterns_that_should_match(path, pattern):
    assert diff.path_matches(path, pattern) is True


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        ("src/app.py", "*.lock"),
        ("src/locking.py", "*.lock"),
        ("src/vendor_notes.md", "vendor/**"),
        ("src/app.js", "**/*.min.js"),
    ],
)
def test_patterns_that_should_not_match(path, pattern):
    assert diff.path_matches(path, pattern) is False


def test_leading_slash_anchors_a_directory_pattern():
    assert diff.path_matches("src/app.py", "/src/") is True
    assert diff.path_matches("nested/src/app.py", "/src/") is False


def test_bare_directory_pattern_matches_at_any_depth():
    assert diff.path_matches("src/app.py", "src/") is True
    assert diff.path_matches("nested/src/app.py", "src/") is True


def test_many_inner_globstars_are_matched_without_trying_every_subset():
    """Each inner ``**`` may stand for no directory, but the attempts do not multiply."""
    pattern = "/".join(["a", "**"] * 40) + "/x"
    attempts = diff._fnmatch_attempts(pattern)
    assert [len(pieces) for pieces in attempts] == [41]
    assert diff.path_matches("a/" * 40 + "x", pattern) is True
    assert diff.path_matches("a/q/" * 40 + "x", pattern) is True
    assert diff.path_matches("a/" * 39 + "x", pattern) is False
    assert diff.match_scope(pattern) == "a"


@pytest.mark.parametrize(
    ("path", "pattern"),
    [("a", "/**/**"), ("a", "**/**/**"), ("dir/a", "**/**/"), ("a/b", "a/**/**/b")],
)
def test_a_run_of_globstars_means_one(path, pattern):
    """Git reads consecutive ``**`` segments as one; each of these matches in Git."""
    assert diff.path_matches(path, pattern) is True


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        # fnmatch reads [a/**/b] as one class holding a, /, * and b.
        ("src/a/x", "src/[a/**/b]/x", True),
        ("src/*/x", "src/[a/**/b]/x", True),
        ("src/a/b/x", "src/[a/**/b]/x", False),
        ("src/]/x", "src/[]/**/]/x", True),
        ("src/a/x", "src/[!/**/]/x", True),
        # An unclosed [ is a literal, so the ** after it is still a segment.
        ("[a/b", "[a/**/b", True),
        ("[a/q/b", "[a/**/b", True),
        # A class elsewhere in the pattern leaves a real inner ** alone.
        ("src/a/x", "src/**/[ab]/x", True),
        ("src/q/a/x", "src/**/[ab]/x", True),
    ],
)
def test_a_globstar_inside_a_character_class_is_not_a_segment(path, pattern, expected):
    assert diff.path_matches(path, pattern) is expected


def test_grounding_digest_is_exposed_and_changes_the_review_manifest(feature_repo):
    base = git("rev-parse", "main", cwd=feature_repo)
    bundle = diff.build_bundle(feature_repo, base)

    first = diff.build_review_manifest(feature_repo, bundle, grounding_sha256="a" * 64)
    second = diff.build_review_manifest(feature_repo, bundle, grounding_sha256="b" * 64)

    assert first.manifest != second.manifest
    assert first.as_dict()["grounding_sha256"] == "a" * 64


def test_excluded_files_are_dropped_and_recorded(feature_repo):
    base = git("rev-parse", "main", cwd=feature_repo)
    write(feature_repo, "uv.lock", "generated = true\n" * 50)
    commit_all(feature_repo, "add lockfile")

    bundle = diff.build_bundle(feature_repo, base, "HEAD", exclude=["*.lock"])
    assert bundle.files == ["src/app.py"]
    assert bundle.excluded == ["uv.lock"]
    assert "generated = true" not in bundle.text


def test_exclusion_shrinks_the_byte_count(feature_repo):
    """Excluding noise is the intended remedy for an over-budget diff."""
    base = git("rev-parse", "main", cwd=feature_repo)
    write(feature_repo, "uv.lock", "generated = true\n" * 500)
    commit_all(feature_repo, "add lockfile")

    unfiltered = diff.build_bundle(feature_repo, base, "HEAD")
    filtered = diff.build_bundle(feature_repo, base, "HEAD", exclude=["*.lock"])
    assert filtered.total_bytes < unfiltered.total_bytes


# -- the budget tripwire ----------------------------------------------------


def test_a_small_diff_is_under_budget(feature_repo):
    base = git("rev-parse", "main", cwd=feature_repo)
    bundle = diff.build_bundle(feature_repo, base, "HEAD")
    report = diff.check_budget(bundle, max_bytes=200_000)
    assert report.over_budget is False


def test_an_oversized_diff_trips_the_budget(feature_repo):
    base = git("rev-parse", "main", cwd=feature_repo)
    bundle = diff.build_bundle(feature_repo, base, "HEAD")
    report = diff.check_budget(bundle, max_bytes=10)
    assert report.over_budget is True


def test_budget_report_names_the_biggest_files_first(feature_repo):
    base = git("rev-parse", "main", cwd=feature_repo)
    write(feature_repo, "uv.lock", "generated = true\n" * 200)
    commit_all(feature_repo, "add lockfile")

    bundle = diff.build_bundle(feature_repo, base, "HEAD")
    report = diff.check_budget(bundle, max_bytes=10)
    assert report.by_file[0][0] == "uv.lock"
    assert [p for p, _ in report.by_file] == sorted(
        bundle.files, key=lambda p: -bundle.file_bytes(p)
    )


def test_bundle_text_and_size_are_computed_once():
    from agentic_preflight.diff import DiffBundle

    bundle = DiffBundle(base="a", head="b", files=["x", "y"], per_file={"x": "+é\n", "y": "-z\n"})

    assert bundle.text is bundle.text
    assert bundle.text == "+é\n-z\n"
    assert bundle.total_bytes == bundle.file_bytes("x") + bundle.file_bytes("y") == 7


def _count_patch_bytes_read(monkeypatch) -> list[int]:
    """Record the bytes each streamed ``git diff`` hands to the patch reader."""
    read: list[int] = []
    chunks = diff.gitx._diff_chunks

    def counted(stream, initial):
        for chunk in chunks(stream, initial):
            read.append(len(chunk))
            yield chunk

    monkeypatch.setattr(diff.gitx, "_diff_chunks", counted)
    return read


def test_an_oversized_diff_is_reported_without_reading_all_patch_text(feature_repo, monkeypatch):
    base = git("rev-parse", "main", cwd=feature_repo)
    write(feature_repo, "generated.txt", "generated = true\n" * 200_000)
    commit_all(feature_repo, "add a generated file")
    full = diff.build_bundle(feature_repo, base, "HEAD")
    read = _count_patch_bytes_read(monkeypatch)

    bundle, report = diff.build_bundle_within_budget(feature_repo, base, "HEAD", max_bytes=1_000)

    assert bundle is None
    assert report.over_budget is True
    assert report.complete is False
    assert sum(read) < full.total_bytes // 10
    assert report.total_bytes > 1_000
    assert report.by_file[0][0] == "generated.txt"
    measured = {path for path, _ in report.by_file}
    assert measured | set(report.unmeasured_files) == set(full.files)
    assert not measured & set(report.unmeasured_files)


SCOPE_PATTERNS = (
    "docs/**",
    "/docs/**",
    "docs/api/*.md",
    "docs/a?/x.md",
    "docs/[ab]/*.md",
    "docs/guide.md",
    "docs/**/guide.md",
    "docs/**/v1/**",
    "docs/api/**/*.md",
    "/Guide/",
    "src/",
    "**/*.md",
    "*.md",
    "README*",
    "*/README.md",
    "d*cs/**",
    "docs",
    "../outside/**",
    "./docs/**",
    "docs//x.md",
    "docs\\x/*.md",
    "",
)
SCOPE_PATHS = (
    "docs",
    "docs/guide.md",
    "docs/api/v1.md",
    "docs/api/v1/deep.md",
    "docs/ab/x.md",
    "docs/a/b.md",
    "docsx/guide.md",
    "Guide/upper.md",
    "nested/Guide/upper.md",
    "src/app.py",
    "nested/src/app.py",
    "README.md",
    "README/inner.md",
    "pkg/README.md",
    "dacs/a.md",
    "notes.md",
)


@pytest.mark.parametrize("pattern", SCOPE_PATTERNS)
def test_match_scope_contains_every_match(pattern):
    """A listing limited to the scope still holds every path the pattern matches."""
    scope = diff.match_scope(pattern)
    matched = [path for path in SCOPE_PATHS if diff.path_matches(path, pattern)]
    if scope is None:
        return
    assert all(path == scope or path.startswith(f"{scope}/") for path in matched), matched


@pytest.mark.parametrize(
    ("pattern", "scope"),
    [
        ("docs/**", "docs"),
        ("/docs/**", "docs"),
        ("docs/api/*.md", "docs/api"),
        ("docs/guide.md", "docs/guide.md"),
        ("docs/**/guide.md", "docs"),
        ("docs/api/**/*.md", "docs/api"),
        ("/Guide/", "Guide"),
        ("src/", None),
        ("**/*.md", None),
        ("*.md", None),
        ("d*cs/**", None),
        ("../outside/**", None),
        ("./docs/**", None),
        ("docs//x.md", None),
        ("docs\\x/*.md", None),
        ("docs/\u00e9t\u00e9/*.md", None),
        ("", None),
    ],
)
def test_match_scope_is_the_literal_leading_directory(pattern, scope):
    assert diff.match_scope(pattern) == scope
