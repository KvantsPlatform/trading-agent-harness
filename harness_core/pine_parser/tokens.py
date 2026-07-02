# backend/app/pine_parser/tokens.py
from dataclasses import dataclass
from enum import Enum, auto


class TokenType(Enum):
    # Literals
    INT = auto(); FLOAT = auto(); STRING = auto(); COLOR = auto()
    BOOL = auto(); NA = auto()
    # Identifiers
    IDENT = auto()
    # Arithmetic
    PLUS = auto(); MINUS = auto(); STAR = auto()
    SLASH = auto(); PERCENT = auto()
    # Comparison
    EQ = auto(); NEQ = auto()
    LT = auto(); LE = auto(); GT = auto(); GE = auto()
    # Boolean
    AND = auto(); OR = auto(); NOT = auto()
    # Assignment
    ASSIGN = auto(); WALRUS = auto(); ARROW = auto()
    # Delimiters
    LPAREN = auto(); RPAREN = auto()
    LBRACKET = auto(); RBRACKET = auto()
    COMMA = auto(); COLON = auto(); DOT = auto(); QUESTION = auto()
    # Keywords
    IF = auto(); ELSE = auto(); FOR = auto(); WHILE = auto()
    TO = auto(); SWITCH = auto()
    VAR = auto(); VARIP = auto(); TRUE = auto(); FALSE = auto()
    # Whitespace-sensitive
    NEWLINE = auto(); INDENT = auto(); DEDENT = auto(); EOF = auto()


@dataclass(frozen=True)
class Token:
    type: TokenType
    value: str
    line: int
    col: int
