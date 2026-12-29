"""Versioned JSON framing for local IPC; never deserialize executable objects."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
import importlib
import json
import math
from pathlib import Path
import socket
import struct
from uuid import UUID

from cdw.infrastructure.result_pages import PagedRows
from cdw.domain.contracts import Preset, WriteMode
from cdw.domain.parsing import ParseSpec
from cdw.i18n import tr


class WireCodec:
    VERSION = 2
    LEGACY_PRESET_FIELDS = frozenset(("write_mode", "unique_columns", "key_match", "duplicate_policy"))
    MAX_MESSAGE_BYTES = 128 * 1024 * 1024
    HEADER = struct.Struct("!I")
    ENCODING = "utf-8"
    UNSUPPORTED_VALUE = tr("server.wire.unsupported_value")
    RESULT_LIMIT = tr("server.wire.result_limit")
    INVALID_LENGTH = tr("server.wire.invalid_length")
    CONNECTION_CLOSED = tr("server.wire.connection_closed")
    CONTRACT_MODULES = (
        "cdw.domain.contracts", "cdw.domain.appearance", "cdw.domain.workspace",
        "cdw.domain.filtering", "cdw.domain.tasks", "cdw.domain.execution",
        "cdw.domain.schedules", "cdw.domain.parsing", "cdw.domain.plans", "cdw.domain.parameters", "cdw.domain.value_mappings",
    )

    def __init__(self):
        self._types = {}
        for name in self.CONTRACT_MODULES:
            try:
                module = importlib.import_module(name)
            except ModuleNotFoundError as error:
                if error.name == name:
                    continue
                raise
            for value in vars(module).values():
                if isinstance(value, type) and value.__module__ == name and (is_dataclass(value) or issubclass(value, Enum)):
                    self._types[f"{name}.{value.__name__}"] = value

    def encode(self, value):
        # Exact scalar checks keep str/int enums and non-finite numbers tagged.
        if value is None or type(value) in (str, int, bool) or (type(value) is float and math.isfinite(value)):
            return value
        if type(value) is tuple:
            return {"$tuple": [self.encode(item) for item in value]}
        if isinstance(value, Enum):
            return {"$enum": f"{type(value).__module__}.{type(value).__name__}", "value": value.value}
        if is_dataclass(value) and not isinstance(value, type):
            data = {}
            for field in fields(value):
                item = getattr(value, field.name)
                if type(value) is ParseSpec and field.name == "value_mappings":
                    # The receiving ParseSpec validates plain rule records. Avoid
                    # requiring a separate Python class registration on both ends.
                    if not item:
                        continue
                    item = [rule.to_dict() for rule in item]
                data[field.name] = self.encode(item)
            if type(value) is Preset:
                # Older v2 peers require this argument. Keep it out of persisted presets.
                data["write_mode"] = self.encode(WriteMode.REPLACE)
            return {"$type": f"{type(value).__module__}.{type(value).__name__}", "fields": data}
        if isinstance(value, Mapping):
            return {"$map": [[self.encode(key), self.encode(item)] for key, item in value.items()]}
        if isinstance(value, (tuple, PagedRows)):
            return {"$tuple": [self.encode(item) for item in value]}
        if isinstance(value, (set, frozenset)):
            return {"$set": [self.encode(item) for item in value]}
        if isinstance(value, list):
            return [self.encode(item) for item in value]
        if isinstance(value, bytes):
            return {"$bytes": base64.b64encode(value).decode("ascii")}
        if isinstance(value, (datetime, date, time)):
            return {"$temporal": type(value).__name__, "value": value.isoformat()}
        if isinstance(value, timedelta):
            return {"$duration": [value.days, value.seconds, value.microseconds]}
        if isinstance(value, Decimal):
            return {"$decimal": str(value)}
        if isinstance(value, UUID):
            return {"$uuid": str(value)}
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, float) and not math.isfinite(value):
            return {"$float": repr(value)}
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        raise TypeError(self.UNSUPPORTED_VALUE.format(type=type(value).__name__))

    def decode(self, value):
        if isinstance(value, list):
            return [self.decode(item) for item in value]
        if not isinstance(value, dict):
            return value
        if "$map" in value:
            return {self.decode(key): self.decode(item) for key, item in value["$map"]}
        if "$type" in value:
            cls = self._types[value["$type"]]
            data = value["fields"]
            if cls is Preset:
                data = {key: item for key, item in data.items() if key not in self.LEGACY_PRESET_FIELDS}
            return cls(**{key: self.decode(item) for key, item in data.items()})
        if "$enum" in value:
            return self._types[value["$enum"]](value["value"])
        if "$tuple" in value:
            return tuple(self.decode(item) for item in value["$tuple"])
        if "$set" in value:
            return frozenset(self.decode(item) for item in value["$set"])
        if "$bytes" in value:
            return base64.b64decode(value["$bytes"], validate=True)
        if "$temporal" in value:
            return {"datetime": datetime, "date": date, "time": time}[value["$temporal"]].fromisoformat(value["value"])
        if "$duration" in value:
            return timedelta(days=value["$duration"][0], seconds=value["$duration"][1], microseconds=value["$duration"][2])
        if "$decimal" in value:
            return Decimal(value["$decimal"])
        if "$uuid" in value:
            return UUID(value["$uuid"])
        if "$float" in value:
            return float(value["$float"])
        return {key: self.decode(item) for key, item in value.items()}

    def send(self, connection: socket.socket, value, *, chunked=False):
        payload = json.dumps(self.encode(value), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(self.ENCODING)
        if len(payload) <= self.MAX_MESSAGE_BYTES:
            connection.sendall(self.HEADER.pack(len(payload)))
            connection.sendall(payload)
            return
        if not chunked:
            raise ValueError(self.RESULT_LIMIT)
        # Only clients requesting a streamed response accept the zero marker.
        # Credentials and requests retain their original frame limits.
        marker = self.HEADER.pack(0)
        connection.sendall(marker)
        view = memoryview(payload)
        for start in range(0, len(payload), self.MAX_MESSAGE_BYTES):
            chunk = view[start:start + self.MAX_MESSAGE_BYTES]
            connection.sendall(self.HEADER.pack(len(chunk)))
            connection.sendall(chunk)
        connection.sendall(marker)

    def receive(self, connection: socket.socket, *, max_bytes=None, chunked=False):
        length, = self.HEADER.unpack(self._read(connection, self.HEADER.size))
        limit = self.MAX_MESSAGE_BYTES if max_bytes is None else min(max_bytes, self.MAX_MESSAGE_BYTES)
        if chunked and length == 0 and max_bytes is None:
            data = bytearray()
            while True:
                size, = self.HEADER.unpack(self._read(connection, self.HEADER.size))
                if not size:
                    break
                if not 0 < size <= limit:
                    raise ValueError(self.INVALID_LENGTH)
                data.extend(self._read(connection, size))
        elif 0 < length <= limit:
            data = self._read(connection, length)
        else:
            raise ValueError(self.INVALID_LENGTH)
        return self.decode(json.loads(data.decode(self.ENCODING)))

    @staticmethod
    def _read(connection, length):
        chunks = bytearray()
        while len(chunks) < length:
            chunk = connection.recv(length - len(chunks))
            if not chunk:
                raise ConnectionError(WireCodec.CONNECTION_CLOSED)
            chunks.extend(chunk)
        return bytes(chunks)
