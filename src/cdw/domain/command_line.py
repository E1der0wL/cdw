"""Argument parsing shared by command fields and named option mappings."""

import os
import shlex

from cdw.i18n import tr


class InvalidCommandLine(ValueError):
    """The command field needs correction."""


def split_arguments(text: str) -> tuple[str, ...]:
    """Tokenize arguments only. Never expand variables, globs or shell operators."""
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        # Paths such as C:\tools\app.exe must keep their backslashes.
        lexer.escape = ""
    try:
        return tuple(lexer)
    except ValueError as error:
        raise InvalidCommandLine(tr("collection.preset.invalid_quotes")) from error
