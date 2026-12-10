"""SQL tokenizer with line/column tracking."""

from __future__ import annotations

from dataclasses import dataclass

from minidb.errors import SQLSyntaxError

#: Reserved words.  Everything else that looks like a word is an identifier,
#: so common column names such as ``name``, ``key`` or ``value`` just work.
KEYWORDS = frozenset(
    """
    ALL AND AS ASC BEGIN BETWEEN BY CASE CAST COMMIT CREATE CROSS DEFAULT DELETE DESC
    DISTINCT DROP ELSE END EXISTS EXPLAIN FALSE FROM GROUP HAVING IF IN INDEX INNER INSERT
    INTO IS JOIN LEFT LIKE LIMIT NOT NULL OFFSET ON OR ORDER OUTER PRIMARY ROLLBACK SELECT
    SET TABLE THEN TRUE UNIQUE UPDATE VALUES WHEN WHERE ANALYZE
    """.split()
)

# Token kinds
KEYWORD = "KEYWORD"
IDENT = "IDENT"
INTEGER = "INTEGER"
FLOAT = "FLOAT"
STRING = "STRING"
OP = "OP"
PARAM = "PARAM"
EOF = "EOF"

_TWO_CHAR_OPS = {"<=", ">=", "<>", "!=", "==", "||"}
_ONE_CHAR_OPS = set("+-*/%=<>(),.;")


@dataclass(frozen=True)
class Token:
    """A lexical token.  ``value`` is upper-cased for keywords."""

    kind: str
    value: str
    line: int
    column: int
    pos: int = 0  # offset of the first character in the source text
    end: int = 0  # offset just past the last character

    def describe(self) -> str:
        if self.kind == EOF:
            return "end of input"
        if self.kind == STRING:
            return f"string '{self.value}'"
        return f"'{self.value}'"


def tokenize(sql: str) -> list[Token]:
    """Split ``sql`` into tokens; the list always ends with an EOF token."""
    tokens: list[Token] = []
    i = 0
    n = len(sql)
    line = 1
    line_start = 0

    def error(msg: str, at: int) -> SQLSyntaxError:
        return SQLSyntaxError(msg, line, at - line_start + 1)

    while i < n:
        ch = sql[i]
        if ch == "\n":
            i += 1
            line += 1
            line_start = i
            continue
        if ch in " \t\r\f\v":
            i += 1
            continue
        col = i - line_start + 1
        # Comments
        if ch == "-" and sql.startswith("--", i):
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if ch == "/" and sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            if end < 0:
                raise error("unterminated /* comment", i)
            for j in range(i, end + 2):
                if sql[j] == "\n":
                    line += 1
                    line_start = j + 1
            i = end + 2
            continue
        # Words
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            word = sql[i:j]
            upper = word.upper()
            if upper in KEYWORDS:
                tokens.append(Token(KEYWORD, upper, line, col, i, j))
            else:
                tokens.append(Token(IDENT, word, line, col, i, j))
            i = j
            continue
        # Quoted identifiers
        if ch == '"' or ch == "`" or ch == "[":
            close = {'"': '"', "`": "`", "[": "]"}[ch]
            j = i + 1
            buf: list[str] = []
            while True:
                if j >= n:
                    raise error("unterminated quoted identifier", i)
                if sql[j] == close:
                    if close != "]" and j + 1 < n and sql[j + 1] == close:
                        buf.append(close)
                        j += 2
                        continue
                    break
                if sql[j] == "\n":
                    raise error("newline inside quoted identifier", i)
                buf.append(sql[j])
                j += 1
            tokens.append(Token(IDENT, "".join(buf), line, col, i, j + 1))
            i = j + 1
            continue
        # Strings with '' escapes
        if ch == "'":
            j = i + 1
            buf = []
            start_line, start_col = line, col
            while True:
                if j >= n:
                    raise SQLSyntaxError("unterminated string literal", start_line, start_col)
                c = sql[j]
                if c == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        buf.append("'")
                        j += 2
                        continue
                    break
                if c == "\n":
                    line += 1
                    line_start = j + 1
                buf.append(c)
                j += 1
            tokens.append(Token(STRING, "".join(buf), start_line, start_col, i, j + 1))
            i = j + 1
            continue
        # Numbers
        if ch.isdigit() or (ch == "." and i + 1 < n and sql[i + 1].isdigit()):
            j = i
            is_float = False
            while j < n and sql[j].isdigit():
                j += 1
            if j < n and sql[j] == ".":
                is_float = True
                j += 1
                while j < n and sql[j].isdigit():
                    j += 1
            if j < n and sql[j] in "eE":
                k = j + 1
                if k < n and sql[k] in "+-":
                    k += 1
                if k < n and sql[k].isdigit():
                    is_float = True
                    j = k
                    while j < n and sql[j].isdigit():
                        j += 1
            if j < n and (sql[j].isalpha() or sql[j] == "_"):
                raise error(f"malformed number near '{sql[i:j + 1]}'", i)
            tokens.append(Token(FLOAT if is_float else INTEGER, sql[i:j], line, col, i, j))
            i = j
            continue
        if ch == "?":
            tokens.append(Token(PARAM, "?", line, col, i, i + 1))
            i += 1
            continue
        two = sql[i : i + 2]
        if two in _TWO_CHAR_OPS:
            tokens.append(Token(OP, two, line, col, i, i + 2))
            i += 2
            continue
        if ch in _ONE_CHAR_OPS:
            tokens.append(Token(OP, ch, line, col, i, i + 1))
            i += 1
            continue
        raise error(f"unexpected character {ch!r}", i)
    tokens.append(Token(EOF, "", line, n - line_start + 1, n, n))
    return tokens
