# backend/app/pine_parser/parser.py
from .tokens import Token, TokenType
from .errors import ParseError
from .ast_nodes import Literal, Ident, MemberAccess, Index, Call, BinaryOp, UnaryOp, Assign, VarDecl, IfExpr, ForLoop, FuncDef, WhileLoop, Switch, SwitchCase, Program


# Precedence table: higher number binds tighter
PRECEDENCE = {
    "or":  1,
    "and": 2,
    "==": 3, "!=": 3,
    "<":  4, "<=": 4, ">":  4, ">=": 4,
    "+":  5, "-":  5,
    "*":  6, "/":  6, "%":  6,
}

OP_NAMES = {
    TokenType.OR: "or",   TokenType.AND: "and",
    TokenType.EQ: "==",   TokenType.NEQ: "!=",
    TokenType.LT: "<",    TokenType.LE:  "<=",
    TokenType.GT: ">",    TokenType.GE:  ">=",
    TokenType.PLUS: "+",  TokenType.MINUS: "-",
    TokenType.STAR: "*",  TokenType.SLASH: "/", TokenType.PERCENT: "%",
}

COMPOUND_ASSIGN_OPS = {
    TokenType.PLUS: "+",
    TokenType.MINUS: "-",
    TokenType.STAR: "*",
    TokenType.SLASH: "/",
    TokenType.PERCENT: "%",
}


class Parser:
    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0

    def peek(self, offset: int = 0) -> Token:
        return self.tokens[min(self.pos + offset, len(self.tokens) - 1)]

    def advance(self) -> Token:
        tok = self.tokens[self.pos]
        if tok.type != TokenType.EOF:
            self.pos += 1
        return tok

    def check(self, ttype: TokenType) -> bool:
        return self.peek().type == ttype

    def match(self, *ttypes: TokenType) -> bool:
        if self.peek().type in ttypes:
            self.advance()
            return True
        return False

    def expect(self, ttype: TokenType) -> Token:
        if self.peek().type != ttype:
            t = self.peek()
            raise ParseError(f"expected {ttype.name}, got {t.type.name}", t.line, t.col)
        return self.advance()

    def skip_newlines(self) -> None:
        while self.check(TokenType.NEWLINE):
            self.advance()

    def skip_call_separators(self) -> None:
        while self.peek().type in (TokenType.NEWLINE, TokenType.INDENT, TokenType.DEDENT):
            self.advance()

    def _assignment_op_at(self, offset: int = 0) -> str | None:
        tok = self.peek(offset)
        if tok.type == TokenType.ASSIGN:
            return "="
        if tok.type == TokenType.WALRUS:
            return ":="
        if tok.type in COMPOUND_ASSIGN_OPS and self.peek(offset + 1).type == TokenType.ASSIGN:
            return f"{COMPOUND_ASSIGN_OPS[tok.type]}="
        return None

    def _read_assignment_op(self) -> str:
        op = self._assignment_op_at()
        if op is None:
            t = self.peek()
            raise ParseError("expected assignment operator", t.line, t.col)
        self.advance()
        if op.endswith("=") and op not in {"=", ":="}:
            self.expect(TokenType.ASSIGN)
        return op

    def _parse_assign_target_name(self) -> str | None:
        if self.peek().type != TokenType.IDENT:
            return None
        parts = [self.advance().value]
        while self.check(TokenType.DOT):
            self.advance()
            if self.peek().type != TokenType.IDENT:
                return None
            parts.append(self.advance().value)
        return ".".join(parts)

    def _compound_value(self, target: str, op: str, value):
        if op in {"=", ":="}:
            return value
        return BinaryOp(
            op=op[:-1],
            left=Ident(name=target, line=value.line, col=value.col),
            right=value,
            line=value.line,
            col=value.col,
        )

    def _parse_param_names(self) -> list[str] | None:
        params: list[str] = []
        if self.check(TokenType.RPAREN):
            return params
        while True:
            first = self.expect(TokenType.IDENT)
            if self.peek().type == TokenType.IDENT:
                params.append(self.advance().value)
            else:
                params.append(first.value)
            if not self.match(TokenType.COMMA):
                break
        return params

    def _try_parse_funcdef(self):
        saved = self.pos
        if (
            self.peek().type == TokenType.IDENT
            and self.peek().value == "method"
            and self.peek(1).type == TokenType.IDENT
            and self.peek(2).type == TokenType.LPAREN
        ):
            self.advance()
            name_tok = self.advance()
        elif self.peek().type == TokenType.IDENT and self.peek(1).type == TokenType.LPAREN:
            name_tok = self.advance()
        else:
            return None

        self.expect(TokenType.LPAREN)
        try:
            params = self._parse_param_names()
            self.expect(TokenType.RPAREN)
            if not self.match(TokenType.ARROW):
                self.pos = saved
                return None
            if self.check(TokenType.NEWLINE):
                self.skip_newlines()
                self.expect(TokenType.INDENT)
                body = self._parse_block()
                self.expect(TokenType.DEDENT)
            else:
                body = [self.parse_expr()]
            return FuncDef(name=name_tok.value, params=params or [], body=body,
                           line=name_tok.line, col=name_tok.col)
        except ParseError:
            self.pos = saved
            return None

    def _try_parse_typed_assignment(self):
        if (
            self.peek().type != TokenType.IDENT
            or self.peek(1).type != TokenType.IDENT
            or self._assignment_op_at(2) is None
        ):
            return None
        self.advance()  # type annotation
        name_tok = self.advance()
        op = self._read_assignment_op()
        value = self.parse_expr()
        return Assign(
            target=name_tok.value,
            value=self._compound_value(name_tok.value, op, value),
            is_walrus=(op != "="),
            line=name_tok.line,
            col=name_tok.col,
        )

    def _try_parse_assignment(self):
        saved = self.pos
        target = self._parse_assign_target_name()
        if target is None or self._assignment_op_at() is None:
            self.pos = saved
            return None
        op = self._read_assignment_op()
        value = self.parse_expr()
        return Assign(
            target=target,
            value=self._compound_value(target, op, value),
            is_walrus=(op != "="),
            line=self.tokens[saved].line,
            col=self.tokens[saved].col,
        )

    def parse_primary(self):
        tok = self.peek()
        if tok.type == TokenType.LPAREN:
            self.advance()
            inner = self.parse_expr()
            self.expect(TokenType.RPAREN)
            return inner
        if tok.type == TokenType.INT:
            self.advance()
            return Literal(value=int(tok.value), line=tok.line, col=tok.col)
        if tok.type == TokenType.FLOAT:
            self.advance()
            return Literal(value=float(tok.value), line=tok.line, col=tok.col)
        if tok.type == TokenType.BOOL:
            self.advance()
            return Literal(value=(tok.value == "true"), line=tok.line, col=tok.col)
        if tok.type == TokenType.STRING:
            self.advance()
            return Literal(value=tok.value, line=tok.line, col=tok.col)
        if tok.type == TokenType.COLOR:
            self.advance()
            return Literal(value=tok.value, line=tok.line, col=tok.col)
        if tok.type == TokenType.NA:
            self.advance()
            return Literal(value=None, line=tok.line, col=tok.col)
        if tok.type == TokenType.IDENT:
            self.advance()
            return Ident(name=tok.value, line=tok.line, col=tok.col)
        raise ParseError(f"expected primary expression, got {tok.type.name}", tok.line, tok.col)

    def parse_postfix(self):
        node = self.parse_primary()
        while True:
            if self.check(TokenType.DOT):
                self.advance()
                name_tok = self.expect(TokenType.IDENT)
                node = MemberAccess(obj=node, member=name_tok.value,
                                    line=name_tok.line, col=name_tok.col)
                continue
            if self.check(TokenType.LBRACKET):
                lb = self.advance()
                idx = self.parse_expr()
                self.expect(TokenType.RBRACKET)
                node = Index(target=node, index=idx, line=lb.line, col=lb.col)
                continue
            if self.check(TokenType.LPAREN):
                lp = self.advance()
                args, kwargs = [], {}
                self.skip_call_separators()
                if not self.check(TokenType.RPAREN):
                    while True:
                        self.skip_call_separators()
                        if self.check(TokenType.RPAREN):
                            break
                        # Lookahead for IDENT followed by ASSIGN (kwarg)
                        if (self.peek().type == TokenType.IDENT
                                and self.peek(1).type == TokenType.ASSIGN):
                            name_tok = self.advance()
                            self.advance()  # consume '='
                            kwargs[name_tok.value] = self.parse_expr()
                        else:
                            args.append(self.parse_expr())
                        self.skip_call_separators()
                        if not self.match(TokenType.COMMA):
                            break
                        self.skip_call_separators()
                self.expect(TokenType.RPAREN)
                node = Call(callee=node, args=args, kwargs=kwargs, line=lp.line, col=lp.col)
                continue
            break
        return node

    def parse_unary(self):
        if self.check(TokenType.MINUS) or self.check(TokenType.NOT):
            tok = self.advance()
            operand = self.parse_unary()
            op = "-" if tok.type == TokenType.MINUS else "not"
            return UnaryOp(op=op, operand=operand, line=tok.line, col=tok.col)
        return self.parse_postfix()

    def parse_stmt(self):
        # if / else expression
        if self.check(TokenType.IF):
            kw = self.advance()
            cond = self.parse_expr()
            self.skip_newlines()
            self.expect(TokenType.INDENT)
            then_body = self._parse_block()
            self.expect(TokenType.DEDENT)
            other_body = []
            self.skip_newlines()
            if self.check(TokenType.ELSE):
                self.advance()
                if self.check(TokenType.IF):
                    other_body = [self.parse_stmt()]
                else:
                    self.skip_newlines()
                    self.expect(TokenType.INDENT)
                    other_body = self._parse_block()
                    self.expect(TokenType.DEDENT)
            return IfExpr(cond=cond, then=then_body, other=other_body,
                          line=kw.line, col=kw.col)
        # while loop
        if self.check(TokenType.WHILE):
            kw = self.advance()
            cond = self.parse_expr()
            self.skip_newlines()
            self.expect(TokenType.INDENT)
            body = self._parse_block()
            self.expect(TokenType.DEDENT)
            return WhileLoop(cond=cond, body=body, line=kw.line, col=kw.col)
        # switch expression
        if self.check(TokenType.SWITCH):
            kw = self.advance()
            value = None if self.check(TokenType.NEWLINE) else self.parse_expr()
            self.skip_newlines()
            self.expect(TokenType.INDENT)
            cases: list[SwitchCase] = []
            default = None
            while not self.check(TokenType.DEDENT) and not self.check(TokenType.EOF):
                if self.check(TokenType.ARROW):
                    self.advance()
                    default = self.parse_expr()
                else:
                    pattern = self.parse_expr()
                    self.expect(TokenType.ARROW)
                    body_expr = self.parse_expr()
                    cases.append(SwitchCase(pattern=pattern, body=body_expr,
                                            line=pattern.line, col=pattern.col))
                self.skip_newlines()
            self.expect(TokenType.DEDENT)
            return Switch(value=value, cases=cases, default=default,
                          line=kw.line, col=kw.col)
        # for loop: for i = a to b
        if self.check(TokenType.FOR):
            kw = self.advance()
            var_tok = self.expect(TokenType.IDENT)
            self.expect(TokenType.ASSIGN)
            start = self.parse_expr()
            self.expect(TokenType.TO)
            end = self.parse_expr()
            self.skip_newlines()
            self.expect(TokenType.INDENT)
            body = self._parse_block()
            self.expect(TokenType.DEDENT)
            return ForLoop(var=var_tok.value, start=start, end=end, body=body,
                           line=kw.line, col=kw.col)
        # UDT declaration: type TradeState ... — parse and skip the field block.
        if (
            self.peek().type == TokenType.IDENT
            and self.peek().value == "type"
            and self.peek(1).type == TokenType.IDENT
        ):
            kw = self.advance()
            self.advance()
            self.skip_newlines()
            if self.check(TokenType.INDENT):
                self.advance()
                self._parse_block()
                self.expect(TokenType.DEDENT)
            return Literal(value=None, line=kw.line, col=kw.col)
        # var / varip declarations
        if self.check(TokenType.VAR) or self.check(TokenType.VARIP):
            kw = self.advance()
            if (
                self.peek().type == TokenType.IDENT
                and self.peek(1).type == TokenType.IDENT
                and self._assignment_op_at(2) is not None
            ):
                self.advance()  # optional type annotation
            name = self.expect(TokenType.IDENT)
            op = self._read_assignment_op()
            value = self.parse_expr()
            value = self._compound_value(name.value, op, value)
            return VarDecl(name=name.value, value=value,
                           is_varip=(kw.type == TokenType.VARIP),
                           line=kw.line, col=kw.col)
        funcdef = self._try_parse_funcdef()
        if funcdef is not None:
            return funcdef
        typed_assign = self._try_parse_typed_assignment()
        if typed_assign is not None:
            return typed_assign
        assign = self._try_parse_assignment()
        if assign is not None:
            return assign
        return self.parse_expr()

    def _parse_block(self):
        stmts = []
        self.skip_newlines()
        while not self.check(TokenType.DEDENT) and not self.check(TokenType.EOF):
            stmts.append(self.parse_stmt())
            self.skip_newlines()
        return stmts

    def parse_program(self):
        self.skip_newlines()
        stmts = []
        while not self.check(TokenType.EOF):
            stmts.append(self.parse_stmt())
            self.skip_newlines()
        return Program(stmts=stmts, line=1, col=1)

    def parse_expr(self, min_prec: int = 0):
        left = self.parse_unary()
        while True:
            tok = self.peek()
            op_name = OP_NAMES.get(tok.type)
            if op_name is None or PRECEDENCE[op_name] < min_prec:
                break
            self.advance()
            right = self.parse_expr(PRECEDENCE[op_name] + 1)
            left = BinaryOp(op=op_name, left=left, right=right, line=tok.line, col=tok.col)
        # Ternary lowest precedence, right-associative
        if min_prec == 0 and self.check(TokenType.QUESTION):
            q = self.advance()
            then_branch = self.parse_expr(0)
            self.expect(TokenType.COLON)
            else_branch = self.parse_expr(0)
            from .ast_nodes import Ternary
            return Ternary(cond=left, then=then_branch, other=else_branch, line=q.line, col=q.col)
        return left
