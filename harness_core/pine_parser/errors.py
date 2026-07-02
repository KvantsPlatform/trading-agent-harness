# backend/app/pine_parser/errors.py
class ParseError(Exception):
    def __init__(self, message: str, line: int, col: int, snippet: str = ""):
        super().__init__(f"{message} at {line}:{col}")
        self.line = line
        self.col = col
        self.snippet = snippet
