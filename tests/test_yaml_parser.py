"""Unit tests for bitbucket-pipelines.yml parsing."""

from __future__ import annotations

from app.yaml_parser import MAX_YAML_ALIAS_EXPANSIONS, parse_bitbucket_pipelines_yaml

SAMPLE_PIPELINES_YAML = """
image: python:3.12

definitions:
  steps:
    - step: &run-tests
        name: Run tests
        script:
          - pytest

pipelines:
  default:
    - step: *run-tests
  branches:
    main:
      - step: *run-tests
    "release/*":
      - step: *run-tests
  custom:
    deploy-staging:
      - variables:
          - name: DEPLOY_ENV
            default: staging
            allowed-values:
              - staging
              - qa
          - name: DRY_RUN
            default: false
          - name: TAG_VERSION
      - step:
          name: Deploy
          script:
            - echo "Deploying $DEPLOY_ENV"
    nightly-cleanup:
      - step:
          name: Cleanup
          script:
            - echo "Cleaning up"
"""


def test_parse_full_bitbucket_pipelines_yaml():
    parsed = parse_bitbucket_pipelines_yaml(SAMPLE_PIPELINES_YAML)

    assert parsed.parse_error is None
    assert parsed.has_default is True
    assert parsed.branches == ["main", "release/*"]
    assert [c.name for c in parsed.custom] == ["deploy-staging", "nightly-cleanup"]

    deploy = parsed.custom[0]
    assert len(deploy.variables) == 3

    assert deploy.variables[0].name == "DEPLOY_ENV"
    assert deploy.variables[0].default == "staging"
    assert deploy.variables[0].allowed_values == ["staging", "qa"]

    assert deploy.variables[1].name == "DRY_RUN"
    assert deploy.variables[1].default == "false"
    assert deploy.variables[1].allowed_values == []

    assert deploy.variables[2].name == "TAG_VERSION"
    assert deploy.variables[2].default is None

    assert parsed.custom[1].variables == []


def test_parse_yaml_without_default_or_custom():
    raw = """
pipelines:
  branches:
    develop:
      - step:
          script:
            - echo ok
"""
    parsed = parse_bitbucket_pipelines_yaml(raw)
    assert parsed.parse_error is None
    assert parsed.has_default is False
    assert parsed.branches == ["develop"]
    assert parsed.custom == []


def test_parse_empty_and_invalid_yaml():
    empty = parse_bitbucket_pipelines_yaml("   ")
    assert empty.parse_error is None
    assert empty.has_default is False
    assert empty.custom == []

    invalid = parse_bitbucket_pipelines_yaml("pipelines:\n  custom: [unclosed")
    assert invalid.parse_error is not None
    assert "Invalid YAML" in invalid.parse_error


def test_parse_bitbucket_yaml_rejects_oversized_and_non_scalar_alias_bomb():
    bomb = """
a0: &a0 ["x", "x", "x", "x", "x"]
a1: &a1 [*a0, *a0, *a0, *a0, *a0]
a2: &a2 [*a1, *a1, *a1, *a1, *a1]
pipelines:
  custom:
    deploy:
      - variables:
          - name: ENV
            default: *a2
"""
    parsed = parse_bitbucket_pipelines_yaml(bomb)
    assert parsed.parse_error is None
    assert parsed.custom[0].variables[0].default is None

    oversized = "pipelines:\n  default: []\n# " + ("A" * (600 * 1024))
    big = parse_bitbucket_pipelines_yaml(oversized)
    assert big.parse_error is not None
    assert "maximum allowed size" in big.parse_error

    many_aliases = "anchor: &a x\n" + "\n".join(
        f"k{i}: *a" for i in range(MAX_YAML_ALIAS_EXPANSIONS + 1)
    )
    too_many = parse_bitbucket_pipelines_yaml(many_aliases)
    assert too_many.parse_error is not None
    assert "alias" in too_many.parse_error.lower()


def test_parse_bitbucket_yaml_accepts_realistic_step_anchor_reuse():
    # 40 branches x 3 reused steps = 120+ aliases; idiomatic Bitbucket config must parse.
    definitions = (
        "definitions:\n  steps:\n"
        "    - step: &build {name: build, script: [make]}\n"
        "    - step: &test {name: test, script: [make test]}\n"
        "    - step: &deploy {name: deploy, script: [make deploy]}\n"
    )
    branches = "".join(
        f"    release/{i}:\n      - step: *build\n      - step: *test\n      - step: *deploy\n"
        for i in range(40)
    )
    raw = (
        definitions
        + "pipelines:\n  default:\n    - step: *build\n  branches:\n"
        + branches
        + "  custom:\n    deploy-prod:\n      - variables:\n          - name: ENV\n"
        + "      - step: *deploy\n"
    )
    parsed = parse_bitbucket_pipelines_yaml(raw)
    assert parsed.parse_error is None
    assert len(parsed.branches) == 40
    assert [c.name for c in parsed.custom] == ["deploy-prod"]


def test_parse_bitbucket_yaml_keeps_date_like_defaults():
    raw = """
pipelines:
  custom:
    backfill:
      - variables:
          - name: SINCE
            default: 2024-01-01
"""
    parsed = parse_bitbucket_pipelines_yaml(raw)
    assert parsed.parse_error is None
    assert parsed.custom[0].variables[0].default == "2024-01-01"



def test_parse_bitbucket_yaml_matches_bitbucket_yaml11_scalars():
    # PB-043 (Won't fix): Bitbucket parses bitbucket-pipelines.yml as YAML 1.1. Verified
    # live 2026-11-29: its Run pipeline dialog and the step environment show
    # `true`, `1.1`, `8` for the YAML below. PipeBoard must offer and send the same values.
    raw = """
pipelines:
  custom:
    pb043-probe:
      - variables:
          - name: CONFIRM
            default: yes
            allowed-values: [yes, no]
          - name: VERSION
            default: 1.10
          - name: CODE
            default: 010
"""
    parsed = parse_bitbucket_pipelines_yaml(raw)
    assert parsed.parse_error is None
    by_name = {v.name: v for v in parsed.custom[0].variables}

    assert by_name["CONFIRM"].default == "true"
    assert by_name["CONFIRM"].allowed_values == ["true", "false"]
    assert by_name["VERSION"].default == "1.1"
    assert by_name["CODE"].default == "8"
