"""Argument validation — the gate between a model's JSON and a server's side effects.

The brief's rule is absolute: *"Do not silently treat malformed tool calls as valid
operations."* Two layers already exist upstream of this one — ``llm/strata.py`` refuses a
tool call whose argument text is not a JSON object, and ``mcp/registry.py`` refuses a tool
name that was never advertised. This module is the third: the arguments must fit the schema
the server itself published.

Why bother, when the server would reject bad arguments anyway? Because the server's
rejection arrives *after* the subprocess has been told to act, and for a browser that means
the click already happened. Validating first also gives a better error: a list of what is
wrong, in the schema's own terms, which is what the model needs to correct itself.

A schema that cannot be compiled is the server's fault and is reported as such — it never
turns into "the arguments are invalid", and it never becomes a reason to skip checking.
"""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

MAX_REPORTED_ERRORS = 6


class InvalidSchema(ValueError):
    """The advertised schema is not a schema. Nothing may run until it is fixed."""


def compile_schema(schema: Any) -> Draft202012Validator:
    """Return a validator for an advertised ``inputSchema``.

    An absent or empty schema is allowed — MCP servers may omit it — and becomes a validator
    that accepts any object. A *present but malformed* schema is an error, because silently
    accepting everything is exactly the "treat it as valid" failure this module exists to
    prevent.
    """
    if schema is None:
        schema = {"type": "object"}
    if not isinstance(schema, dict):
        msg = f"inputSchema must be an object, got {type(schema).__name__}"
        raise InvalidSchema(msg)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        msg = f"inputSchema is not a valid JSON Schema: {exc.message}"
        raise InvalidSchema(msg) from exc
    return Draft202012Validator(schema)


def argument_errors(arguments: dict[str, Any], validator: Draft202012Validator) -> list[str]:
    """Every way these arguments fail the schema, as short sentences.

    Empty means the call may proceed. The list is capped so a call that is wrong in forty
    places does not spend the model's context on all forty; the first few are the ones that
    explain the rest.
    """
    errors = sorted(validator.iter_errors(arguments), key=lambda e: list(e.absolute_path))
    reported: list[str] = []
    for error in errors[:MAX_REPORTED_ERRORS]:
        where = ".".join(str(part) for part in error.absolute_path) or "arguments"
        reported.append(f"{where}: {error.message}")
    if len(errors) > MAX_REPORTED_ERRORS:
        reported.append(f"… and {len(errors) - MAX_REPORTED_ERRORS} more")
    return reported


def unknown_arguments(arguments: dict[str, Any], schema: Any) -> list[str]:
    """Argument names the schema never mentions, when the schema forbids extras.

    Only a schema that says ``additionalProperties: false`` gets to refuse an unknown name.
    Most published schemas say nothing about extras, and inventing a refusal the server
    would not have made is its own kind of wrong answer.
    """
    if not isinstance(schema, dict) or schema.get("additionalProperties") is not False:
        return []
    declared = set((schema.get("properties") or {}).keys())
    return sorted(name for name in arguments if name not in declared)
