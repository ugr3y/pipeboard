"""Unit tests for the GitHub Actions workflow YAML parser."""

from app.workflow_parser import parse_github_workflow_yaml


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

    # Unrecognized GitHub input types safely fall back to string
    retries = by_name["retries"]
    assert retries.input_type == "string"
    assert retries.default == "3"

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
