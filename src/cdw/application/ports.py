"""Small structural interfaces for operations shared by collection and preview."""

from collections.abc import Sequence
from threading import Event
from typing import Protocol

from cdw.domain.contracts import CommandOutput, CommandSpec, Preset
from cdw.domain.parsing import ColumnUnit
from cdw.domain.unit_rules import UnitRules


class CommandRunner(Protocol):
    def run(self, command: CommandSpec, cancel: Event, *, allow_nonzero: bool = False) -> CommandOutput: ...


class PreviewFrame(Protocol):
    @property
    def height(self) -> int: ...
    @property
    def columns(self) -> list[str]: ...
    @property
    def dtypes(self) -> Sequence[object]:
        """One type per column. Row readers use Polars types or case-insensitive names and SQL aliases."""
        ...
    def head(self, n: int) -> "RowBatch": ...


class RowBatch(Protocol):
    def iter_rows(self): ...


class OutputFrame(PreviewFrame, RowBatch, Protocol):
    """A collection must also be able to iterate the complete set of rows."""


class PreviewReaderPort(Protocol):
    def load_rules(self, preset: Preset) -> UnitRules | None: ...
    def parse_with_units(self, raw: bytes | str, preset: Preset, rules: UnitRules | None,
                         *, run_id=None, started=None, hidden_types=None, cancel=None, command_progress=None) -> tuple[PreviewFrame, tuple[ColumnUnit, ...]]: ...


class OutputReader(PreviewReaderPort, Protocol):
    def parse_with_units(self, raw: bytes | str, preset: Preset, rules: UnitRules | None,
                         *, run_id=None, started=None, hidden_types=None, cancel=None, command_progress=None) -> tuple[OutputFrame, tuple[ColumnUnit, ...]]: ...
