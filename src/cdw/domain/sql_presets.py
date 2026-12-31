"""Saved workspace queries describe inputs, never copies of the data."""
from dataclasses import asdict, dataclass

from cdw.domain.contracts import (
    CdwError, EditableDefinition, ErrorCode, VALIDATION_MESSAGES, validate_definition_identity,
)
from cdw.domain.sql_names import (
    MEMORY_STORAGE_KEY, SOURCE_SCHEMA, catalog_name, display_qualified, source_table_name, valid_name,
)


def check_table(name):
    if not valid_name(name):
        raise CdwError(ErrorCode.INVALID_PRESET, VALIDATION_MESSAGES["table"])


@dataclass(frozen=True)
class SqlSource:
    table: str
    preset_id: str = ""
    path: str = ""
    schema: str = SOURCE_SCHEMA
    parameters: tuple[tuple[str, str], ...] = ()
    extra_arguments: tuple[str, ...] = ()
    table_id: str = ""
    # A collected file can have a different SQL name from its physical table.
    workspace_name: str = ""

    def __post_init__(self):
        if not self.table or not self.schema or bool(self.path) == bool(self.preset_id):
            raise CdwError(ErrorCode.INVALID_PRESET)
        if self.workspace_name:
            check_table(self.workspace_name)
            if not self.path:
                raise CdwError(ErrorCode.INVALID_PRESET)
        if self.preset_id:
            check_table(self.table)
            if self.schema != SOURCE_SCHEMA:
                raise CdwError(ErrorCode.INVALID_PRESET)

    @property
    def parts(self):
        if self.workspace_name:
            return catalog_name(MEMORY_STORAGE_KEY), SOURCE_SCHEMA, self.workspace_name
        return catalog_name(self.path or MEMORY_STORAGE_KEY), self.schema, self.table

    @property
    def qualified(self):
        return display_qualified(*self.parts)


@dataclass(frozen=True)
class SqlPreset(EditableDefinition):
    id: str
    name: str
    table_name: str
    sql: str
    sources: tuple[SqlSource, ...]

    def to_dict(self):
        return dict(id=self.id, name=self.name, table_name=self.table_name, sql=self.sql,
                    sources=[asdict(source) for source in self.sources])

    def __post_init__(self):
        object.__setattr__(self, "name", validate_definition_identity(self.id, self.name))
        check_table(self.table_name)
        if not self.sql.strip():
            raise CdwError(ErrorCode.INVALID_QUERY)

    @property
    def qualified_table(self):
        return source_table_name(self.table_name)

    @classmethod
    def read(cls, definition):
        sources = tuple(SqlSource(**{**s, "parameters": tuple(map(tuple, s["parameters"])),
                                     "extra_arguments": tuple(s["extra_arguments"])})
                        for s in definition["sources"])
        return cls(**{**definition, "sources": sources})
