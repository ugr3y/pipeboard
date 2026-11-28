"""Parser for Bitbucket Cloud bitbucket-pipelines.yml configuration files."""

from __future__ import annotations

import datetime
from typing import Any

import yaml

from app.models import CustomPipelineDef, ParsedPipelinesYaml, PipelineVariableDef

MAX_PIPELINES_YAML_BYTES = 512 * 1024  # 512 KB
# Defense in depth only: aliases compose as shared references, so the alias-bomb fix is
# `_stringify_scalar` refusing non-scalars. Bitbucket files reuse steps via anchors
# heavily (`- step: *build` per branch), so this cap must stay well above real usage.
MAX_YAML_ALIAS_EXPANSIONS = 10_000


class _BoundedSafeLoader(yaml.SafeLoader):
    """SafeLoader capping alias dereferences as defense in depth against alias bombs.

    Deliberately keeps PyYAML's YAML 1.1 resolvers, unlike `workflow_parser`: Bitbucket
    itself parses bitbucket-pipelines.yml as YAML 1.1 (verified 2026-11-29: `yes` ->
    `true`, `1.10` -> `1.1`, `010` -> `8` in its Run pipeline dialog and in the step's
    environment). PipeBoard must show and send the same values Bitbucket validates
    against, so do not switch this to YAML 1.2 resolution (see PB-043).
    """

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._alias_count = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            self._alias_count += 1
            if self._alias_count > MAX_YAML_ALIAS_EXPANSIONS:
                raise yaml.YAMLError("YAML document exceeds maximum allowed alias references.")
        return super().compose_node(parent, index)


def _stringify_scalar(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list, set, tuple)):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    # `datetime.date` covers unquoted `2024-01-01`, which YAML 1.1 resolves to a date.
    if isinstance(value, (str, int, float, datetime.date)):
        return str(value)
    return None


def _extract_variables(pipeline_items: Any) -> list[PipelineVariableDef]:
    """Extract custom pipeline variable definitions from a custom pipeline block."""
    if not isinstance(pipeline_items, list):
        return []

    variables: list[PipelineVariableDef] = []
    seen: set[str] = set()

    for entry in pipeline_items:
        if not isinstance(entry, dict) or "variables" not in entry:
            continue
        raw_vars = entry.get("variables")
        if not isinstance(raw_vars, list):
            continue

        for var_item in raw_vars:
            if isinstance(var_item, str):
                name = var_item.strip()
                if name and name not in seen:
                    seen.add(name)
                    variables.append(PipelineVariableDef(name=name))
                continue

            if not isinstance(var_item, dict):
                continue

            raw_name = _stringify_scalar(var_item.get("name"))
            if not raw_name:
                continue
            name = raw_name.strip()
            if not name or name in seen:
                continue
            seen.add(name)

            default_val = _stringify_scalar(var_item.get("default"))
            raw_allowed = var_item.get("allowed-values") or var_item.get("allowed_values")
            allowed_values: list[str] = []
            if isinstance(raw_allowed, list):
                for allowed in raw_allowed:
                    str_val = _stringify_scalar(allowed)
                    if str_val is not None:
                        allowed_values.append(str_val)

            variables.append(
                PipelineVariableDef(
                    name=name,
                    default=default_val,
                    allowed_values=allowed_values,
                )
            )

    return variables


def parse_bitbucket_pipelines_yaml(raw_yaml: str) -> ParsedPipelinesYaml:
    """Parse raw bitbucket-pipelines.yml text into structured trigger metadata."""
    if not raw_yaml or not raw_yaml.strip():
        return ParsedPipelinesYaml()

    if len(raw_yaml.encode("utf-8")) > MAX_PIPELINES_YAML_BYTES:
        return ParsedPipelinesYaml(
            parse_error=(
                "bitbucket-pipelines.yml exceeds maximum allowed size "
                f"({MAX_PIPELINES_YAML_BYTES // 1024} KB)."
            )
        )

    try:
        data = yaml.load(raw_yaml, Loader=_BoundedSafeLoader)
    except yaml.YAMLError as exc:
        return ParsedPipelinesYaml(parse_error=f"Invalid YAML: {exc}")

    if not isinstance(data, dict):
        return ParsedPipelinesYaml(parse_error="bitbucket-pipelines.yml root must be a mapping.")

    pipelines = data.get("pipelines")
    if not isinstance(pipelines, dict):
        return ParsedPipelinesYaml()

    has_default = pipelines.get("default") is not None

    branches: list[str] = []
    raw_branches = pipelines.get("branches")
    if isinstance(raw_branches, dict):
        for pattern in raw_branches:
            scalar = _stringify_scalar(pattern)
            if scalar is not None:
                branches.append(scalar)

    custom_defs: list[CustomPipelineDef] = []
    raw_custom = pipelines.get("custom")
    if isinstance(raw_custom, dict):
        for custom_name, custom_block in raw_custom.items():
            scalar_name = _stringify_scalar(custom_name)
            if not scalar_name:
                continue
            custom_defs.append(
                CustomPipelineDef(
                    name=scalar_name,
                    variables=_extract_variables(custom_block),
                )
            )

    return ParsedPipelinesYaml(
        has_default=has_default,
        branches=branches,
        custom=custom_defs,
    )
