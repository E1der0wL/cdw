"""Validate and execute preset definitions against the workspace catalog."""
import threading
import time
from typing import Callable

from cdw.application.ports import CommandRunner, OutputReader
from cdw.application.preview import PreviewReader
from cdw.application.collection import CollectionService
from cdw.domain.contracts import (
    CdwError, CollectionPreview, CollectionResult, ErrorCode, Preset, Progress, StorageMode, preset_for_registration,
)
from cdw.i18n import tr


class PresetService:
    def __init__(self, metadata, catalog, runner: CommandRunner, parser: OutputReader,
                 collection: CollectionService, preview_rows: int):
        self.metadata = metadata
        self.catalog = catalog
        self._runner = runner
        self._parser = parser
        self._collection = collection
        self._preview = PreviewReader(parser, preview_rows)

    def preview(self, preset: Preset, cancel: threading.Event | None = None) -> CollectionPreview:
        """Execute the supplied definition and parse it without changing storage."""
        cancellation = cancel if cancel is not None else threading.Event()
        started = time.monotonic()
        preset = self.metadata.environments.bind(preset.bind())
        rules = self._parser.load_rules(preset)
        output = self._runner.run(preset.command, cancellation, allow_nonzero=True)
        stdout = output.stdout.decode(preset.encoding, errors="replace")
        stderr = output.stderr.decode(preset.encoding, errors="replace")
        if output.return_code:
            return CollectionPreview(stdout, stderr, (), (), (), 0, time.monotonic() - started,
                                     tr("collection.preview_exit").format(code=output.return_code),
                                     return_code=output.return_code)
        return self._preview.render(preset, output.stdout, stdout, stderr, rules, started, cancellation)

    def reinterpret(self, preset: Preset, previous: CollectionPreview, cancel=None) -> CollectionPreview:
        return self._preview.reinterpret(self.metadata.environments.bind(preset), previous, cancel)

    def save_preset(self, preset: Preset, *, reserve_table=True) -> Preset:
        preset = preset_for_registration(preset)
        if preset.storage.mode != StorageMode.MEMORY:
            raise CdwError(ErrorCode.INVALID_PRESET)
        self._parser.load_rules(preset)
        if reserve_table:
            self.catalog.ensure_owner(preset.table_name, preset.id)
        return self.metadata.save_preset(preset)

    def preset_references(self, identifier):
        return self.metadata.preset_references(identifier)

    def default_tables(self):
        return {s.id: s.table_name for s in self.metadata.workspace_sources()}

    def list_presets(self) -> list[Preset]:
        return self.metadata.list_presets()

    def preset_choices(self):
        return self.metadata.preset_choices()

    def get_preset(self, preset_id: str) -> Preset:
        return self.metadata.get_preset(preset_id)

    def collect(self, preset_id: str, cancel: threading.Event | None = None,
                on_progress: Callable[[Progress], None] | None = None, *, parameters=None,
                table_name=None, extra_arguments=()) -> CollectionResult:
        preset = self.get_preset(preset_id).bind(parameters, table_name, extra_arguments=extra_arguments)
        return self.collect_definition(preset, cancel, on_progress)

    def collect_definition(self, preset: Preset, cancel: threading.Event | None = None,
                           on_progress: Callable[[Progress], None] | None = None) -> CollectionResult:
        """Run one captured definition even if the saved preset is edited later."""
        preset = preset.bind()
        if preset.storage.mode != StorageMode.MEMORY:
            raise CdwError(ErrorCode.INVALID_PRESET)
        self.catalog.ensure_owner(preset.table_name, preset.id)
        name = preset.table_name.casefold()
        if any(s.id != preset.id and s.storage.mode == StorageMode.MEMORY and s.table_name.casefold() == name
               for s in self.metadata.workspace_sources()):
            raise CdwError(ErrorCode.PRESET_CONFLICT, tr("args.conflict"))
        result = self._collection.collect(preset, cancel, on_progress)
        self.catalog.register(name, preset.id)
        return result
