"""Parser for Bitbucket Cloud bitbucket-pipelines.yml configuration files."""

from __future__ import annotations

from typing import Any

import yaml

from app.models import CustomPipelineDef, ParsedPipelinesYaml, PipelineVariableDef


def _stringify_scalar(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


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

            raw_name = var_item.get("name")
            if not raw_name:
                continue
            name = str(raw_name).strip()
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

    try:
        data = yaml.safe_load(raw_yaml)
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
        branches = [str(pattern) for pattern in raw_branches]

    custom_defs: list[CustomPipelineDef] = []
    raw_custom = pipelines.get("custom")
    if isinstance(raw_custom, dict):
        for custom_name, custom_block in raw_custom.items():
            custom_defs.append(
                CustomPipelineDef(
                    name=str(custom_name),
                    variables=_extract_variables(custom_block),
                )
            )

    return ParsedPipelinesYaml(
        has_default=has_default,
        branches=branches,
        custom=custom_defs,
    )
