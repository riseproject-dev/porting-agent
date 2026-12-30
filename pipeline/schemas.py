# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""JSON Schema validation of state records, proposals and policy."""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

import jsonschema
import referencing

from pipeline.common import SCHEMA_DIR

KNOWN = ("contribution", "command", "event",
         "evidence", "proposal", "policy", "plan", "submission_rewrite", "worker_report",
         "task", "work_history", "conversation_item", "github_status")


class SchemaError(ValueError):
    pass


def load(kind: str) -> dict:
    """The schema of ``kind``, as stored."""
    if kind not in KNOWN:
        raise SchemaError(f"unknown schema kind {kind!r}")
    with open(SCHEMA_DIR / f"{kind}.schema.json", encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=None)
def _registry() -> referencing.Registry:
    """Every schema by its file name, so that one schema refers to another
    (``"$ref": "conversation_item.schema.json"``)."""
    return referencing.Registry().with_resources(
        (f"{kind}.schema.json", referencing.Resource.from_contents(load(kind)))
        for kind in KNOWN)


@lru_cache(maxsize=None)
def _validator(kind: str) -> jsonschema.protocols.Validator:
    schema = load(kind)
    cls = jsonschema.validators.validator_for(schema)
    cls.check_schema(schema)
    return cls(schema, format_checker=cls.FORMAT_CHECKER, registry=_registry())


def errors(kind: str, record: Any) -> list[str]:
    return sorted(
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in _validator(kind).iter_errors(record)
    )


def validate(kind: str, record: Any) -> None:
    """Raise SchemaError unless ``record`` is valid. Unknown schema versions
    are rejected (the schemas pin ``schema_version``), so a mutation never
    proceeds on a record this code does not understand."""
    errs = errors(kind, record)
    if errs:
        raise SchemaError(f"invalid {kind} record: " + "; ".join(errs[:10]))
