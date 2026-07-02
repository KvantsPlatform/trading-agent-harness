# backend/app/pine_parser/lexer.py
from .tokens import Token, TokenType


HEX_DIGITS = set("0123456789abcdefABCDEF")
TWO_CHAR_OPS = {
    "==": TokenType.EQ, "!=": TokenType.NEQ,
    "<=": TokenType.LE, ">=": TokenType.GE,
    ":=": TokenType.WALRUS, "=>": TokenType.ARROW,
}
ONE_CHAR_OPS = {
    "+": TokenType.PLUS, "-": TokenType.MINUS,
    "*": TokenType.STAR, "/": TokenType.SLASH, "%": TokenType.PERCENT,
    "<": TokenType.LT, ">": TokenType.GT, "=": TokenType.ASSIGN,
    "(": TokenType.LPAREN, ")": TokenType.RPAREN,
    "[": TokenType.LBRACKET, "]": TokenType.RBRACKET,
    ",": TokenType.COMMA, ":": TokenType.COLON,
    ".": TokenType.DOT, "?": TokenType.QUESTION,
}
KEYWORDS = {
    "if":     TokenType.IF,     "else":  TokenType.ELSE,
    "for":    TokenType.FOR,    "while": TokenType.WHILE,
    "to":     TokenType.TO,     "switch":TokenType.SWITCH,
    "var":    TokenType.VAR,    "varip": TokenType.VARIP,
    "true":   TokenType.BOOL,   "false": TokenType.BOOL,
    "and":    TokenType.AND,    "or":    TokenType.OR,
    "not":    TokenType.NOT,    "na":    TokenType.NA,
}


def _lex_line(content: str, line_no: int, start_col: int, tokens: list[Token], paren_depth: int) -> int:
    """Tokenize a single line's content (no leading indent, no newline)."""
    i = 0
    col = start_col
    while i < len(content):
        ch = content[i]
        if ch in " \t":
            col += 1
            i += 1
            continue
        if ch.isdigit():
            start = i
            while i < len(content) and content[i].isdigit():
                i += 1
            is_float = False
            if i < len(content) and content[i] == ".":
                is_float = True
                i += 1
                while i < len(content) and content[i].isdigit():
                    i += 1
            value = content[start:i]
            ttype = TokenType.FLOAT if is_float else TokenType.INT
            tokens.append(Token(ttype, value, line_no, col))
            col += len(value)
            continue
        if ch.isalpha() or ch == "_":
            start = i
            while i < len(content) and (content[i].isalnum() or content[i] == "_"):
                i += 1
            value = content[start:i]
            ttype = KEYWORDS.get(value, TokenType.IDENT)
            tokens.append(Token(ttype, value, line_no, col))
            col += len(value)
            continue
        if ch in ('"', "'"):
            quote = ch
            start_col_str = col
            i += 1  # consume opening quote
            col += 1
            buf = []
            while i < len(content) and content[i] != quote:
                if content[i] == "\\" and i + 1 < len(content):
                    nxt = content[i + 1]
                    buf.append({"n": "\n", "t": "\t", "\\": "\\",
                                '"': '"', "'": "'"}.get(nxt, nxt))
                    i += 2
                    col += 2
                    continue
                buf.append(content[i])
                i += 1
                col += 1
            if i >= len(content):
                raise ValueError(f"unterminated string at {line_no}:{start_col_str}")
            i += 1  # consume closing quote
            col += 1
            tokens.append(Token(TokenType.STRING, "".join(buf), line_no, start_col_str))
            continue
        if ch == "#":
            start = i
            start_col_hash = col
            i += 1
            col += 1
            while i < len(content) and content[i] in HEX_DIGITS:
                i += 1
                col += 1
            value = content[start:i]
            n_digits = len(value) - 1
            if n_digits in (6, 8):
                tokens.append(Token(TokenType.COLOR, value, line_no, start_col_hash))
                continue
            raise ValueError(f"invalid color literal {value!r} at {line_no}:{start_col_hash}")
        # Line comments — stop lexing this line
        if content[i:i+2] == "//":
            return paren_depth
        two = content[i:i+2]
        if two in TWO_CHAR_OPS:
            tokens.append(Token(TWO_CHAR_OPS[two], two, line_no, col))
            i += 2
            col += 2
            continue
        if ch in ONE_CHAR_OPS:
            tokens.append(Token(ONE_CHAR_OPS[ch], ch, line_no, col))
            if ch in "([":
                paren_depth += 1
            elif ch in ")]":
                paren_depth = max(0, paren_depth - 1)
            i += 1
            col += 1
            continue
        raise ValueError(f"unexpected char {ch!r} at {line_no}:{col}")
    return paren_depth


def tokenize(source: str) -> list[Token]:
    """Tokenize Pine source. Tracks indent stack and emits INDENT/DEDENT/NEWLINE."""
    tokens: list[Token] = []
    if not source:
        tokens.append(Token(TokenType.EOF, "", 1, 1))
        return tokens
    indent_stack = [0]
    # splitlines(keepends=True) preserves trailing-newline info per line
    raw_lines = source.splitlines(keepends=True)
    last_line = 1
    paren_depth = 0
    for line_no, raw_with_end in enumerate(raw_lines, 1):
        last_line = line_no
        # Strip trailing newline (we re-emit NEWLINE tokens explicitly)
        if raw_with_end.endswith("\r\n"):
            raw = raw_with_end[:-2]
            had_newline = True
        elif raw_with_end.endswith("\n") or raw_with_end.endswith("\r"):
            raw = raw_with_end[:-1]
            had_newline = True
        else:
            raw = raw_with_end
            had_newline = False
        # Compute leading whitespace (tabs count as 4 spaces, per Pine convention)
        indent = 0
        idx = 0
        while idx < len(raw) and raw[idx] in " \t":
            indent += 4 if raw[idx] == "\t" else 1
            idx += 1
        stripped = raw[idx:]
        if not stripped or stripped.startswith("//"):
            # Blank or comment-only line: emit NEWLINE if line was terminated
            if had_newline:
                tokens.append(Token(TokenType.NEWLINE, "\\n", line_no, len(raw) + 1))
            continue
        in_continuation = paren_depth > 0
        # Adjust indent stack unless the previous line left an open grouping;
        # Pine treats that indentation as line continuation, not a block.
        if not in_continuation:
            while indent < indent_stack[-1]:
                indent_stack.pop()
                tokens.append(Token(TokenType.DEDENT, "", line_no, 1))
            if indent > indent_stack[-1]:
                indent_stack.append(indent)
                tokens.append(Token(TokenType.INDENT, "", line_no, 1))
        # Lex the content of this line
        paren_depth = _lex_line(stripped, line_no, indent + 1, tokens, paren_depth)
        # Emit NEWLINE only if the source actually had a newline after this line
        if had_newline:
            tokens.append(Token(TokenType.NEWLINE, "\\n", line_no, len(raw) + 1))
    # Drain remaining indent levels
    while len(indent_stack) > 1:
        indent_stack.pop()
        tokens.append(Token(TokenType.DEDENT, "", last_line, 1))
    tokens.append(Token(TokenType.EOF, "", last_line, 1))
    return tokens
