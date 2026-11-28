"""Unit tests for the GitHub Actions workflow YAML parser."""

from app.workflow_parser import MAX_YAML_ALIAS_EXPANSIONS, parse_github_workflow_yaml


def test_parse_on_string_workflow_dispatch_yaml11_boolean_key():
    raw = """
name: Manual Deploy
on: workflow_dispatch
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: echo deploy
"""
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/deploy.yml")
    assert parsed.parse_error is None
    assert parsed.name == "Manual Deploy"
    assert parsed.has_workflow_dispatch is True
    assert parsed.inputs == []


def test_parse_on_list_with_workflow_dispatch_and_filename_fallback():
    raw = """
on: [push, pull_request, workflow_dispatch]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/ci-checks.yaml")
    assert parsed.parse_error is None
    assert parsed.name == "ci-checks"
    assert parsed.has_workflow_dispatch is True
    assert parsed.inputs == []


def test_parse_on_mapping_with_null_workflow_dispatch():
    raw = """
name: Release
"on":
  push:
    tags: ["v*"]
  workflow_dispatch:
"""
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/release.yml")
    assert parsed.parse_error is None
    assert parsed.name == "Release"
    assert parsed.has_workflow_dispatch is True
    assert parsed.inputs == []


def test_parse_typed_workflow_dispatch_inputs():
    raw = """
name: Deploy Service
on:
  workflow_dispatch:
    inputs:
      environment:
        description: Target deployment environment
        type: choice
        required: true
        default: staging
        options:
          - staging
          - production
      dry_run:
        description: Skip mutating actions
        type: boolean
        default: true
      target_env:
        description: GitHub Environment name
        type: environment
        required: false
      release_tag:
        description: Optional tag override
        default: v1.0.0
      retries:
        type: number
        default: 3
      custom_unknown:
        type: unsupported_widget
        default: fallback
      bare_input:
"""
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/deploy.yml")
    assert parsed.parse_error is None
    assert parsed.name == "Deploy Service"
    assert parsed.has_workflow_dispatch is True

    by_name = {v.name: v for v in parsed.inputs}
    assert list(by_name.keys()) == [
        "environment",
        "dry_run",
        "target_env",
        "release_tag",
        "retries",
        "custom_unknown",
        "bare_input",
    ]

    env_input = by_name["environment"]
    assert env_input.input_type == "choice"
    assert env_input.required is True
    assert env_input.default == "staging"
    assert env_input.allowed_values == ["staging", "production"]
    assert env_input.description == "Target deployment environment"

    dry_run = by_name["dry_run"]
    assert dry_run.input_type == "boolean"
    assert dry_run.default == "true"
    assert dry_run.allowed_values == ["false", "true"]
    assert dry_run.required is False

    target_env = by_name["target_env"]
    assert target_env.input_type == "environment"
    assert target_env.required is False

    release_tag = by_name["release_tag"]
    assert release_tag.input_type == "string"
    assert release_tag.default == "v1.0.0"

    retries = by_name["retries"]
    assert retries.input_type == "number"
    assert retries.default == "3"

    # Unrecognized GitHub input types safely fall back to string
    custom_unknown = by_name["custom_unknown"]
    assert custom_unknown.input_type == "string"
    assert custom_unknown.default == "fallback"

    bare = by_name["bare_input"]
    assert bare.input_type == "string"
    assert bare.default is None
    assert bare.required is False


def test_parse_workflow_without_dispatch():
    raw = """
name: CI
on:
  push:
    branches: [main]
  pull_request:
"""
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/ci.yml")
    assert parsed.parse_error is None
    assert parsed.name == "CI"
    assert parsed.has_workflow_dispatch is False
    assert parsed.inputs == []


def test_parse_malformed_and_empty_yaml():
    empty = parse_github_workflow_yaml("   \n", workflow_path=".github/workflows/empty.yml")
    assert empty.parse_error is None
    assert empty.name == "empty"
    assert empty.has_workflow_dispatch is False

    bad_syntax = parse_github_workflow_yaml(
        "on: [unterminated",
        workflow_path=".github/workflows/broken.yml",
    )
    assert bad_syntax.parse_error is not None
    assert "Invalid YAML" in bad_syntax.parse_error
    assert bad_syntax.has_workflow_dispatch is False

    non_mapping = parse_github_workflow_yaml(
        "- item1\n- item2\n",
        workflow_path=".github/workflows/list.yml",
    )
    assert non_mapping.parse_error is not None
    assert non_mapping.has_workflow_dispatch is False


def test_parse_rejects_yaml_alias_bomb_and_oversized_file():
    # Exponential alias bomb inside description and type must not expand into huge strings
    bomb = """
a0: &a0 ["x", "x", "x", "x", "x", "x", "x", "x", "x", "x"]
a1: &a1 [*a0, *a0, *a0, *a0, *a0, *a0, *a0, *a0, *a0, *a0]
a2: &a2 [*a1, *a1, *a1, *a1, *a1, *a1, *a1, *a1, *a1, *a1]
a3: &a3 [*a2, *a2, *a2, *a2, *a2, *a2, *a2, *a2, *a2, *a2]
a4: &a4 [*a3, *a3, *a3, *a3, *a3, *a3, *a3, *a3, *a3, *a3]
a5: &a5 [*a4, *a4, *a4, *a4, *a4, *a4, *a4, *a4, *a4, *a4]
on:
  workflow_dispatch:
    inputs:
      boom:
        type: *a5
        description: *a5
"""
    parsed = parse_github_workflow_yaml(bomb, workflow_path=".github/workflows/bomb.yml")
    assert parsed.has_workflow_dispatch is True
    assert len(parsed.inputs) == 1
    assert parsed.inputs[0].input_type == "string"
    assert parsed.inputs[0].description is None

    # Excessive alias count fails cleanly during YAML loading
    many_aliases = "anchor: &a x\n" + "\n".join(
        f"k{i}: *a" for i in range(MAX_YAML_ALIAS_EXPANSIONS + 1)
    )
    too_many = parse_github_workflow_yaml(many_aliases, workflow_path=".github/workflows/many.yml")
    assert too_many.parse_error is not None
    assert "alias" in too_many.parse_error.lower()

    # Oversized workflow YAML rejected before parsing
    oversized = "name: Big\non: workflow_dispatch\n# " + ("A" * (600 * 1024))
    big = parse_github_workflow_yaml(oversized, workflow_path=".github/workflows/big.yml")
    assert big.parse_error is not None
    assert "maximum allowed size" in big.parse_error


def test_parse_preserves_yaml12_scalars_and_strict_required():
    raw = """
name: Scalar Safety
on:
  workflow_dispatch:
    inputs:
      confirm:
        type: choice
        options:
          - yes
          - no
        default: yes
        required: "false"
      version:
        type: string
        default: 1.10
        required: "true"
      octal_code:
        type: string
        default: 010
      retries:
        type: number
        default: 5
"""
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/scalars.yml")
    assert parsed.parse_error is None
    by_name = {v.name: v for v in parsed.inputs}

    assert by_name["confirm"].allowed_values == ["yes", "no"]
    assert by_name["confirm"].default == "yes"
    assert by_name["confirm"].required is False

    assert by_name["version"].default == "1.10"
    assert by_name["version"].required is True

    assert by_name["octal_code"].default == "010"

    assert by_name["retries"].input_type == "number"
    assert by_name["retries"].default == "5"


def test_parse_boolean_defaults_accept_yaml12_core_forms():
    # `default: True` must not become "True", or the UI select (options false/true)
    # silently falls back to "false" and flips e.g. a dry-run flag.
    raw = """
on:
  workflow_dispatch:
    inputs:
      dry_run:
        type: boolean
        default: True
        required: true
      verbose:
        type: boolean
        default: FALSE
      quoted:
        type: boolean
        default: "True"
      plain_yes:
        type: string
        default: yes
        required: True
"""
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/bools.yml")
    assert parsed.parse_error is None
    by_name = {v.name: v for v in parsed.inputs}

    assert by_name["dry_run"].default == "true"
    assert by_name["dry_run"].required is True
    assert by_name["verbose"].default == "false"
    assert by_name["quoted"].default == "true"
    for name in ("dry_run", "verbose", "quoted"):
        assert by_name[name].default in by_name[name].allowed_values

    # YAML 1.1-only boolean words stay as written
    assert by_name["plain_yes"].default == "yes"
    assert by_name["plain_yes"].required is True


def test_parse_accepts_realistic_anchor_reuse():
    steps = "\n".join(
        f"  job{i}:\n    runs-on: ubuntu-latest\n    steps: *common_steps" for i in range(150)
    )
    raw = (
        "on:\n  workflow_dispatch:\n"
        "x-common: &common_steps\n  - uses: actions/checkout@v4\n"
        f"jobs:\n{steps}\n"
    )
    parsed = parse_github_workflow_yaml(raw, workflow_path=".github/workflows/anchors.yml")
    assert parsed.parse_error is None
    assert parsed.has_workflow_dispatch is True

