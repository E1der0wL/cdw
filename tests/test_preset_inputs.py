"""Preset normalization without a QApplication or a running server."""

from dataclasses import replace
from uuid import uuid4

import pytest

from cdw.config import DEFAULT_CSV_DELIMITER
from cdw.domain.contracts import CommandMode, OutputFormat, StorageMode, WriteMode
from cdw.domain.parsing import ColumnCountMode, DelimiterMode, ParseSpec
from cdw.ui.preset_inputs import InvalidCommandLine, ParsingInputs, PresetInputs, RuleSettings


def test_hidden_fields_and_preview_defaults():
    parsing = ParsingInputs(
        output_format=OutputFormat.CSV, has_header=True, column_mode=ColumnCountMode.DYNAMIC,
        count="unused", names="unused", delimiter_mode=DelimiterMode.WHITESPACE, delimiter="unused", rules=None,
    )
    inputs = PresetInputs(
        name=" ", command='"some executable" "two words" ""', directory=" ", environment={},
        encoding=" utf-8 ", parsing=parsing, storage_mode=StorageMode.MEMORY, path="unused",
        table=" test_table ", write_mode=WriteMode.REPLACE, timeout="5", max_bytes="4096",
    )
    preset_id = str(uuid4())
    preset = inputs.build(preset_id, preview=True)
    assert preset.name and preset.command_mode is CommandMode.DIRECT
    assert preset.command.argv == ("some executable", "two words", "")
    assert preset.working_directory is None and preset.storage.path is None
    assert preset.csv_delimiter == DEFAULT_CSV_DELIMITER and preset.parsing.column_count is None
    assert not preset.parsing.default_rules and not preset.parsing.infer_types
    with pytest.raises(InvalidCommandLine):
        replace(inputs, command='"unfinished').build(preset_id, preview=True)
    hidden = replace(parsing, output_format=OutputFormat.JSON, column_mode=ColumnCountMode.FIXED)
    assert hidden.resolve() == (ParseSpec(), DEFAULT_CSV_DELIMITER)


def test_rule_edits_preserve_valid_overrides_and_do_not_mutate_built_specs():
    rules = RuleSettings(column_types={"id": "string", "size": "unit:data", "elapsed": "unit:time"})
    rules.update(None, .75, True, {"data"})
    parsing = ParsingInputs(
        output_format=OutputFormat.CSV, has_header=False, column_mode=ColumnCountMode.FIXED,
        count="2", names="id\nsize", delimiter_mode=DelimiterMode.CHARACTER, delimiter=r"\t", rules=rules,
    )
    spec, delimiter = parsing.resolve()
    assert delimiter == "\t" and spec.column_names == ("id", "size")
    assert spec.null_on_mismatch and spec.min_match_ratio == .75
    rules.set_column_type("id", "auto")
    assert rules.column_types == {"size": "unit:data"}
    rules.set_column_type("", "reset")
    assert rules.column_types == {}
    assert spec.column_types == {"id": "string", "size": "unit:data"}
