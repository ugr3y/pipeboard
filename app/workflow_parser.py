"""Parser for GitHub Actions .github/workflows/*.yml configuration files."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from app.models import PipelineVariableDef

InputType = Literal["string", "choice", "boolean", "environment"]
_VALID_INPUT_TYPES: frozenset[str] = frozenset({"string", "choice", "boolean", "environment"})


class ParsedWorkflowFile(BaseModel):
    """Structured trigger metadata extracted from a single GitHub Actions workflow YAML."""

    name: str = ""
    has_workflow_dispatch: bool = False
    inputs: list[PipelineVariableDef] = Field(default_factory=list)
    parse_error: str | None = None


def _stringify_scalar(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return None
    return str(value)


def _get_on_section(root: dict[Any, Any]) -> Any:
    """Extract the `on:` trigger mapping/value, handling YAML 1.1 boolean `True` key."""
    if "on" in root:
        return root["on"]
    for key, value in root.items():
        if key is True:
            return value
    return None


def _extract_workflow_dispatch(on_section: Any) -> tuple[bool, dict[str, Any] | None]:
    """Return (has_workflow_dispatch, dispatch_config_dict_or_none)."""
    if isinstance(on_section, str):
        return on_section.strip() == "workflow_dispatch", None

    if isinstance(on_section, list):
        has_dispatch = any(
            isinstance(item, str) and item.strip() == "workflow_dispatch" for item in on_section
        )
        return has_dispatch, None

    if isinstance(on_section, dict):
        if "workflow_dispatch" not in on_section:
            return False, None
        dispatch_cfg = on_section.get("workflow_dispatch")
        return True, dispatch_cfg if isinstance(dispatch_cfg, dict) else None

    return False, None


def _extract_dispatch_inputs(dispatch_cfg: dict[str, Any] | None) -> list[PipelineVariableDef]:
    """Parse typed `workflow_dispatch.inputs` into PipelineVariableDef items."""
    if not dispatch_cfg:
        return []

    raw_inputs = dispatch_cfg.get("inputs")
    if not isinstance(raw_inputs, dict):
        return []

    variables: list[PipelineVariableDef] = []
    seen: set[str] = set()

    for raw_name, raw_spec in raw_inputs.items():
        name = str(raw_name).strip() if raw_name is not None else ""
        if not name or name in seen:
            continue
        seen.add(name)

        spec = raw_spec if isinstance(raw_spec, dict) else {}

        raw_type = str(spec.get("type") or "string").strip().lower()
        input_type: InputType = raw_type if raw_type in _VALID_INPUT_TYPES else "string"  # type: ignore[assignment]

        default_val = _stringify_scalar(spec.get("default"))

        allowed_values: list[str] = []
        if input_type == "choice":
            raw_options = spec.get("options")
            if isinstance(raw_options, list):
                for option in raw_options:
                    str_opt = _stringify_scalar(option)
                    if str_opt is not None:
                        allowed_values.append(str_opt)
        elif input_type == "boolean":
            allowed_values = ["false", "true"]

        required = bool(spec.get("required", False))

        raw_desc = spec.get("description")
        description: str | None = None
        if raw_desc is not None:
            cleaned_desc = str(raw_desc).strip()
            if cleaned_desc:
                description = cleaned_desc

        variables.append(
            PipelineVariableDef(
                name=name,
                default=default_val,
                allowed_values=allowed_values,
                input_type=input_type,
                required=required,
                description=description,
            )
        )

    return variables


def parse_github_workflow_yaml(
    raw_yaml: str,
    *,
    workflow_path: str = "",
    fallback_name: str = "",
) -> ParsedWorkflowFile:
    """Parse a GitHub Actions workflow YAML file into trigger metadata."""
    default_name = fallback_name.strip()
    if not default_name and workflow_path:
        default_name = PurePosixPath(workflow_path).stem

    if not raw_yaml or not raw_yaml.strip():
        return ParsedWorkflowFile(name=default_name)

    try:
        data = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        return ParsedWorkflowFile(
            name=default_name,
            parse_error=f"Invalid YAML: {exc}",
        )

    if not isinstance(data, dict):
        return ParsedWorkflowFile(
            name=default_name,
            parse_error="GitHub workflow YAML root must be a mapping.",
        )

    raw_workflow_name = _stringify_scalar(data.get("name"))
    workflow_name = (raw_workflow_name or "").strip() or default_name

    on_section = _get_on_section(data)
    has_dispatch, dispatch_cfg = _extract_workflow_dispatch(on_section)
    inputs = _extract_dispatch_inputs(dispatch_cfg) if has_dispatch else []

    return ParsedWorkflowFile(
        name=workflow_name,
        has_workflow_dispatch=has_dispatch,
        inputs=inputs,
    )
