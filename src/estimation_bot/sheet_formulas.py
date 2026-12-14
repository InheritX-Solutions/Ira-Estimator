"""Small, safe evaluator for the arithmetic formulas used in estimate templates.

Supports numbers, same-sheet cell references and ranges, + - * / ^, unary
minus, parentheses, and SUM / ROUND / ROUNDDOWN / ROUNDUP / MIN / MAX / ABS /
INT. Anything else raises ``UnsupportedFormula`` so callers can report the total
as unverified instead of guessing. Nothing is executed; the formula text is
parsed into numbers only.
"""

from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal

from openpyxl.utils import column_index_from_string

_TOKEN = re.compile(
    r"\s*(?:"
    r"(?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"|(?P<range>\$?[A-Za-z]{1,3}\$?\d+:\$?[A-Za-z]{1,3}\$?\d+)"
    r"|(?P<ref>\$?[A-Za-z]{1,3}\$?\d+)(?![A-Za-z0-9_(])"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_.]*)"
    r"|(?P<op>[-+*/^(),;%])"
    r")"
)
_CELL = re.compile(r"\$?([A-Za-z]{1,3})\$?(\d+)")
MAX_RANGE_CELLS = 50_000


class UnsupportedFormula(ValueError):
    """The formula uses syntax or functions this evaluator does not support."""


def _tokenize(formula: str) -> list[tuple[str, str]]:
    body = formula.removeprefix("=")
    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(body):
        if body[position:].strip() == "":
            break
        match = _TOKEN.match(body, position)
        if not match or match.end() == position:
            raise UnsupportedFormula(f"Unsupported formula syntax: {formula[:60]}")
        kind = match.lastgroup
        tokens.append((kind, match.group(kind)))
        position = match.end()
    return tokens


def _cell_position(reference: str) -> tuple[int, int]:
    match = _CELL.fullmatch(reference)
    if not match:
        raise UnsupportedFormula(f"Unsupported cell reference: {reference}")
    return int(match.group(2)), column_index_from_string(match.group(1).upper())


def _round(value: float, digits: float, mode: str) -> float:
    digits = int(digits)
    factor = 10**digits
    if mode == "down":
        return math.trunc(value * factor) / factor
    if mode == "up":
        scaled = value * factor
        return (math.ceil(scaled) if scaled >= 0 else math.floor(scaled)) / factor
    quantum = Decimal(1).scaleb(-digits)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def _flatten(values) -> list[float]:
    flat: list[float] = []
    for value in values:
        if isinstance(value, list):
            flat.extend(value)
        else:
            flat.append(value)
    return flat


class SheetEvaluator:
    """Evaluate formulas of one worksheet, following references to other formula cells."""

    def __init__(self, ws):
        self.ws = ws
        self._cache: dict[tuple[int, int], float] = {}
        self._active: set[tuple[int, int]] = set()

    def cell_value(self, row: int, col: int) -> float:
        key = (row, col)
        if key in self._cache:
            return self._cache[key]
        if key in self._active:
            raise UnsupportedFormula("Circular formula reference")
        value = self.ws.cell(row, col).value
        if isinstance(value, str) and value.startswith("="):
            self._active.add(key)
            try:
                result = self.evaluate(value)
            finally:
                self._active.discard(key)
        elif isinstance(value, bool):
            result = 0.0
        elif isinstance(value, (int, float)):
            result = float(value)
        else:
            result = 0.0  # blank and text cells count as zero, as in SUM
        self._cache[key] = result
        return result

    def evaluate(self, formula: str) -> float:
        tokens = _tokenize(formula)
        parser = _Parser(tokens, self)
        result = parser.expression()
        if parser.position != len(tokens):
            raise UnsupportedFormula(f"Unsupported formula syntax: {formula[:60]}")
        if isinstance(result, list):
            raise UnsupportedFormula("A range cannot be used as a single value")
        return float(result)

    def range_values(self, reference: str) -> list[float]:
        start, end = reference.split(":")
        row1, col1 = _cell_position(start)
        row2, col2 = _cell_position(end)
        rows = range(min(row1, row2), max(row1, row2) + 1)
        cols = range(min(col1, col2), max(col1, col2) + 1)
        if len(rows) * len(cols) > MAX_RANGE_CELLS:
            raise UnsupportedFormula("Formula range is too large")
        return [self.cell_value(row, col) for row in rows for col in cols]


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]], evaluator: SheetEvaluator):
        self.tokens = tokens
        self.position = 0
        self.evaluator = evaluator

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def _take(self) -> tuple[str, str]:
        token = self._peek()
        if token is None:
            raise UnsupportedFormula("Unexpected end of formula")
        self.position += 1
        return token

    def _expect(self, value: str) -> None:
        kind, text = self._take()
        if kind != "op" or text != value:
            raise UnsupportedFormula(f"Expected '{value}' in formula")

    def expression(self):
        value = self.term()
        while (token := self._peek()) and token[0] == "op" and token[1] in "+-":
            self._take()
            right = self.term()
            value = self._number(value) + (
                self._number(right) if token[1] == "+" else -self._number(right)
            )
        return value

    def term(self):
        value = self.unary()
        while (token := self._peek()) and token[0] == "op" and token[1] in "*/":
            self._take()
            right = self._number(self.unary())
            if token[1] == "*":
                value = self._number(value) * right
            else:
                if right == 0:
                    raise UnsupportedFormula("Division by zero in formula")
                value = self._number(value) / right
        return value

    def unary(self):
        token = self._peek()
        if token and token[0] == "op" and token[1] in "+-":
            self._take()
            value = self._number(self.unary())
            return -value if token[1] == "-" else value
        return self.power()

    def power(self):
        value = self.atom()
        token = self._peek()
        if token and token[0] == "op" and token[1] == "%":
            self._take()
            value = self._number(value) / 100
            token = self._peek()
        if token and token[0] == "op" and token[1] == "^":
            self._take()
            return self._number(value) ** self._number(self.unary())
        return value

    def atom(self):
        kind, text = self._take()
        if kind == "number":
            return float(text)
        if kind == "ref":
            row, col = _cell_position(text)
            return self.evaluator.cell_value(row, col)
        if kind == "range":
            return self.evaluator.range_values(text)
        if kind == "op" and text == "(":
            value = self.expression()
            self._expect(")")
            return value
        if kind == "name":
            return self._function(text.upper())
        raise UnsupportedFormula(f"Unsupported token '{text}' in formula")

    def _arguments(self) -> list:
        self._expect("(")
        arguments = []
        token = self._peek()
        if token and token == ("op", ")"):
            self._take()
            return arguments
        while True:
            arguments.append(self.expression())
            kind, text = self._take()
            if kind == "op" and text in ",;":
                continue
            if kind == "op" and text == ")":
                return arguments
            raise UnsupportedFormula("Malformed function arguments")

    def _function(self, name: str):
        arguments = self._arguments()
        if name == "SUM":
            return sum(_flatten(arguments))
        if name in {"MIN", "MAX"}:
            values = _flatten(arguments)
            if not values:
                return 0.0
            return min(values) if name == "MIN" else max(values)
        if name in {"ROUND", "ROUNDDOWN", "ROUNDUP"}:
            if len(arguments) not in (1, 2):
                raise UnsupportedFormula(f"{name} expects one or two arguments")
            digits = self._number(arguments[1]) if len(arguments) == 2 else 0
            mode = {"ROUND": "half", "ROUNDDOWN": "down", "ROUNDUP": "up"}[name]
            return _round(self._number(arguments[0]), digits, mode)
        if name == "ABS" and len(arguments) == 1:
            return abs(self._number(arguments[0]))
        if name == "INT" and len(arguments) == 1:
            return float(math.floor(self._number(arguments[0])))
        raise UnsupportedFormula(f"Unsupported formula function: {name}")

    @staticmethod
    def _number(value) -> float:
        if isinstance(value, list):
            raise UnsupportedFormula("A range cannot be used as a single value")
        return float(value)
