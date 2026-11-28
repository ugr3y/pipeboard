"""Parser for GitHub Actions .github/workflows/*.yml configuration files."""

from __future__ import annotations

import datetime
import re
from pathlib import PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from app.models import PipelineVariableDef

InputType = Literal["string", "choice", "boolean", "environment", "number"]
_VALID_INPUT_TYPES: frozenset[str] = frozenset(
    {"string", "choice", "boolean", "environment", "number"}
)

MAX_WORKFLOW_YAML_BYTES = 512 * 1024  # 512 KB
# Defense in depth only: PyYAML composes aliases as shared node references, so an alias
# bomb stays small in memory as long as nothing stringifies non-scalars (see
# `_stringify_scalar`). The cap just bounds composition work; it must stay well above
# what real files use, since anchors are the idiomatic way to reuse steps.
MAX_YAML_ALIAS_EXPANSIONS = 10_000


class _WorkflowSafeLoader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2-style scalar resolution and bounded alias expansion.

    Avoids PyYAML's YAML 1.1 implicit coercions (`yes`/`no`/`on`/`off` -> bool, `1.10` ->
    float, `010` -> octal int) so workflow options and defaults stay exact strings. Only
    null and the YAML 1.2 core booleans (`true`/`True`/`TRUE`, `false`/`False`/`FALSE`)
    are resolved implicitly. Alias dereferences are capped as defense in depth.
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


# Keep only null resolution from PyYAML's YAML 1.1 resolvers, then add back the YAML 1.2
# core booleans. Everything else (ints, floats, `yes`/`no`, timestamps) stays a string.
_WorkflowSafeLoader.yaml_implicit_resolvers = {
    first_char: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag == "tag:yaml.org,2002:null"
    ]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_WorkflowSafeLoader.yaml_implicit_resolvers = {
    k: v for k, v in _WorkflowSafeLoader.yaml_implicit_resolvers.items() if v
}
_WorkflowSafeLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)


class ParsedWorkflowFile(BaseModel):
    """Structured trigger metadata extracted from a single GitHub Actions workflow YAML."""

    name: str = ""
    has_workflow_dispatch: bool = False
    inputs: list[PipelineVariableDef] = Field(default_factory=list)
    parse_error: str | None = None


def _stringify_scalar(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list, set, tuple)):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float, datetime.date)):
        return str(value)
    return None


def _parse_required(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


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
        name_scalar = _stringify_scalar(raw_name)
        name = name_scalar.strip() if name_scalar else ""
        if not name or name in seen:
            continue
        seen.add(name)

        spec = raw_spec if isinstance(raw_spec, dict) else {}

        raw_type_scalar = _stringify_scalar(spec.get("type"))
        raw_type = (raw_type_scalar or "string").strip().lower()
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
            # Normalise e.g. a quoted "True" so it matches an option instead of the UI
            # silently falling back to the first option ("false").
            if default_val is not None and default_val.strip().lower() in allowed_values:
                default_val = default_val.strip().lower()

        required = _parse_required(spec.get("required", False))

        raw_desc_scalar = _stringify_scalar(spec.get("description"))
        description: str | None = None
        if raw_desc_scalar is not None:
            cleaned_desc = raw_desc_scalar.strip()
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

    if len(raw_yaml.encode("utf-8")) > MAX_WORKFLOW_YAML_BYTES:
        return ParsedWorkflowFile(
            name=default_name,
            parse_error=(
                "Workflow YAML exceeds maximum allowed size "
                f"({MAX_WORKFLOW_YAML_BYTES // 1024} KB)."
            ),
        )

    try:
        data = yaml.load(raw_yaml, Loader=_WorkflowSafeLoader)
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
