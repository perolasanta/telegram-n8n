"""Static check of Supabase column names against the live PostgREST schema.

Run on the VPS before deploying:

    set -a; . ./.env; set +a
    python scripts/check_schema_contract.py

The service-role key is used only in request headers; it is never printed.
This script is not imported by the application.
"""
from __future__ import annotations

import ast
import json
import os
import pathlib
import re
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCAN_FILES = (
    "bot.py",
    "main.py",
    "whatsapp.py",
    "whatsapp_state.py",
    "paystack_transfer.py",
    "reports.py",
)
FILTER_METHODS = {"eq", "neq", "in_", "gt", "gte", "lt", "lte", "is_", "like"}
WRITE_METHODS = {"insert", "update", "upsert"}
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def schema_from_openapi(document: dict) -> dict[str, set[str]]:
    """Build {table: columns} from PostgREST's OpenAPI ``definitions``."""
    schema: dict[str, set[str]] = {}
    definitions = document.get("definitions") or {}
    if not isinstance(definitions, dict):
        return schema
    for table, spec in definitions.items():
        properties = (spec or {}).get("properties") if isinstance(spec, dict) else None
        if isinstance(properties, dict):
            schema[str(table)] = {str(name) for name in properties}
    return schema


def fetch_schema(base_url: str | None = None, service_key: str | None = None) -> dict[str, set[str]]:
    """GET SUPABASE_URL/rest/v1/ and return the live table/column map."""
    base = (base_url if base_url is not None else os.getenv("SUPABASE_URL", "")).rstrip("/")
    key = service_key if service_key is not None else os.getenv("SUPABASE_SERVICE_KEY", "")
    if not base or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set")
    request = urllib.request.Request(
        base + "/rest/v1/",
        headers={
            "apikey": key,
            "Authorization": "Bearer " + key,
            "Accept": "application/openapi+json, application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        document = json.loads(response.read().decode("utf-8"))
    return schema_from_openapi(document)


def _split_columns(text: str) -> list[str]:
    """Split a select list on top-level commas only."""
    parts, current, depth = [], [], 0
    for character in text:
        if character == "(":
            depth += 1
        elif character == ")":
            depth = max(0, depth - 1)
        if character == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(character)
    parts.append("".join(current).strip())
    return [part for part in parts if part]


def parse_select(text: str, main_table: str, schema: dict[str, set[str]]) -> list[tuple[str, str]]:
    """Return (table, column) pairs referenced by a select string.

    Top-level columns belong to ``main_table``; columns inside a nested embed
    belong to that table when it is known in the schema. Unresolvable syntax
    (aliases, stars, computed columns) is skipped rather than guessed.
    """
    result: list[tuple[str, str]] = []
    for item in _split_columns(text):
        if item == "*" or ":" in item:
            continue
        if "(" not in item:
            if IDENTIFIER.match(item):
                result.append((main_table, item))
            continue
        head, _, rest = item.partition("(")
        head = head.strip()
        if head.endswith("!inner"):
            head = head[: -len("!inner")]
        if not IDENTIFIER.match(head):
            continue
        # The embed name is a relationship, not a column of the main table.
        if head in schema:
            inner = rest.rsplit(")", 1)[0]
            result.extend(parse_select(inner, head, schema))
    return result


class _ColumnCollector(ast.NodeVisitor):
    """Walk one module, resolving tables through chained Supabase calls."""

    def __init__(self, filename: str, schema: dict[str, set[str]]):
        self.filename = filename
        self.schema = schema
        self.tables: dict[str, str] = {}
        self.columns: list[tuple[int, str, str]] = []
        self._seen: set[tuple[int, str, str]] = set()

    def visit_Assign(self, node: ast.Assign) -> None:
        self._scan(node.value)
        table = self._resolve_table(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                if table:
                    self.tables[target.id] = table
                else:
                    self.tables.pop(target.id, None)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        self._scan(node)
        self.generic_visit(node)

    def _resolve_table(self, node: ast.AST) -> str | None:
        current = node
        while isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
            if current.func.attr == "table" and current.args:
                first = current.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    return first.value
            current = current.func.value
        if isinstance(current, ast.Name):
            return self.tables.get(current.id)
        return None

    def _add(self, node: ast.AST, table: str, column: str) -> None:
        entry = (getattr(node, "lineno", 0), table, column)
        if entry not in self._seen:
            self._seen.add(entry)
            self.columns.append(entry)

    def _scan(self, node: ast.AST) -> None:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return
        method = node.func.attr
        if method not in FILTER_METHODS | WRITE_METHODS | {"select"}:
            return
        table = self._resolve_table(node)
        if not table or table not in self.schema:
            return
        if method == "select":
            for argument in node.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    for embed_table, column in parse_select(argument.value, table, self.schema):
                        self._add(node, embed_table, column)
            return
        if method in FILTER_METHODS:
            # Only the first argument names a column; later ones are values.
            if not node.args:
                return
            argument = node.args[0]
            if not (isinstance(argument, ast.Constant) and isinstance(argument.value, str)):
                return
            value = argument.value.strip()
            if method == "order":
                value = value.split()[0] if value else ""
            # Dotted names address embedded tables: not statically resolvable.
            if "." in value:
                return
            if IDENTIFIER.match(value):
                self._add(node, table, value)
            return
        for argument in node.args:
            if isinstance(argument, ast.Dict):
                for key in argument.keys:
                    if isinstance(key, ast.Constant) and isinstance(key.value, str) and IDENTIFIER.match(key.value):
                        self._add(node, table, key.value)


def find_mismatches(sources: dict[str, str], schema: dict[str, set[str]]) -> list[str]:
    """Return printable ``file:line table=.. column=..`` mismatch lines."""
    mismatches: list[str] = []
    for filename, source in sources.items():
        collector = _ColumnCollector(filename, schema)
        collector.visit(ast.parse(source))
        for line, table, column in collector.columns:
            if column not in schema.get(table, set()):
                mismatches.append(f"{filename}:{line} table={table} column={column}")
    return mismatches


def main() -> int:
    schema = fetch_schema()
    sources = {name: (ROOT / name).read_text(encoding="utf-8") for name in SCAN_FILES}
    mismatches = find_mismatches(sources, schema)
    if mismatches:
        for mismatch in mismatches:
            print(mismatch)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
