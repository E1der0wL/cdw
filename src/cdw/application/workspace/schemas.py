"""Coordinate schema changes and references in saved definitions."""
from dataclasses import replace


class SchemaService:
    def __init__(self, store, metadata, protected_path):
        self._store = store
        self.metadata = metadata
        self.protected_path = protected_path

    def table_references(self, path, table):
        return self.metadata.table_references(path, table)

    def schema_destination(self, path):
        return self._store.schema_destination(path)

    def schema_tables(self, path):
        return self._store.schema_tables(path)

    def table_schema(self, path, name, *, allow_unmanaged=False):
        return self._store.table_schema(path, name, allow_unmanaged=allow_unmanaged)

    def save_schema(self, path, schema, previous=None):
        protected = (self.protected_path,)
        if previous and previous.name != schema.name:
            with self.metadata.renames.stage(path, previous, schema.name, self._store.table_identity) as token:
                return self._store.save_schema(path, replace(schema, table_id=token), previous, protected)
        return self._store.save_schema(path, schema, previous, protected)

    def table_count(self, path, name):
        return self._store.table_count(path, name)

    def table_stamp(self, path, name):
        return self._store.table_stamp(path, name)
