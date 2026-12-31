"""Versioned persistence / CLI representation of Preset, shared by all clients."""

from __future__ import annotations

from cdw.i18n import tr

from dataclasses import asdict
from typing import Any
from cdw.domain.parameters import ArgumentToken, Parameter

from cdw.domain.contracts import (
    CdwError, ErrorCode, OutputFormat, Preset, QueryResult,
    StorageMode, StorageTarget,
)
from cdw.domain.parsing import ParseSpec

PRESET_FORMAT_VERSION = 3
UNSUPPORTED_VERSION_MESSAGE = tr('domain.serialization.unsupported_version_message')
INVALID_ARGUMENTS_MESSAGE = tr('domain.serialization.invalid_arguments_message')


def query_to_dict(result: QueryResult) -> dict[str, Any]:
    """CLI wire representation; presentation classification is internal metadata."""
    return {
        "columns": result.columns, "types": result.types, "rows": result.rows,
        "truncated": result.truncated, "elapsed_seconds": result.elapsed_seconds,
    }


def preset_to_dict(preset: Preset, *, include_environment: bool = True) -> dict[str, Any]:
    parsing = preset.parsing.to_dict()
    if not include_environment:
        for spec in parsing["calculations"]:
            if spec["mode"] == "command":
                spec["expression"].pop("changes", None)
                spec["expression"].pop("environment_id", None)
    return {
        "version": PRESET_FORMAT_VERSION,
        "id": preset.id, "name": preset.name, "executable": preset.executable,
        "arguments": list(preset.arguments),
        **({"parameters": [asdict(p) for p in preset.parameters]} if preset.parameters else {}),
        **({"tokens": [asdict(t) for t in preset.tokens]} if preset.tokens else {}),
        **({"environment_id": preset.environment_id, "removed_variables": list(preset.removed_variables)}
           if preset.environment_id and include_environment else {}),
        "working_directory": preset.working_directory,
        "environment": dict(preset.environment) if include_environment else {},
        "output_format": preset.output_format.value, "encoding": preset.encoding,
        "csv_delimiter": preset.csv_delimiter,
        "table_name": preset.table_name,
        "parsing": parsing,
    }


def preset_from_dict(data: dict[str, Any]) -> Preset:
    try:
        if type(data["version"]) is not int or data["version"] != PRESET_FORMAT_VERSION:
            raise CdwError(ErrorCode.INVALID_PRESET, UNSUPPORTED_VERSION_MESSAGE)
        if not isinstance(data["arguments"], list):
            raise CdwError(ErrorCode.INVALID_PRESET, INVALID_ARGUMENTS_MESSAGE)
        if set(data) - {"parameters", "tokens", "table_name", "environment_id", "removed_variables"} != {
            "version", "id", "name", "executable", "arguments", "working_directory", "environment",
            "output_format", "encoding", "csv_delimiter", "parsing",
        } or any("id" not in item for item in data.get("parameters", ())):
            raise CdwError(ErrorCode.INVALID_PRESET, INVALID_ARGUMENTS_MESSAGE)
        return Preset(
            id=data["id"], name=data["name"], executable=data["executable"],
            arguments=tuple(data["arguments"]), working_directory=data["working_directory"],
            environment_id=data.get("environment_id", ""), removed_variables=data.get("removed_variables", ()),
            environment=data["environment"], output_format=OutputFormat(data["output_format"]),
            encoding=data["encoding"], csv_delimiter=data["csv_delimiter"],
            storage=StorageTarget(StorageMode.MEMORY, None), table_name=data.get("table_name", data["name"]),
            parsing=ParseSpec.from_dict(data["parsing"]),
            parameters=tuple(Parameter(**p) for p in data.get("parameters", ())),
            tokens=tuple(ArgumentToken(**t) for t in data.get("tokens", ())),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise CdwError(ErrorCode.INVALID_PRESET, str(exc)) from exc
