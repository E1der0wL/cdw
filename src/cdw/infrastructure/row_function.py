"""Compile a finite subset of Python into row operations, never execute user code."""
import ast
from datetime import timedelta
import operator

from cdw.i18n import tr


FUNCTIONS = {"abs": abs, "round": round, "min": min, "max": max, "sum": sum,
             "len": len, "int": int, "float": float, "str": str, "bool": bool,
             "timedelta": timedelta}
METHODS = {"lower", "upper", "strip", "split", "startswith", "endswith", "date", "total_seconds"}
OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
             ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
             ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
             ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Is: operator.is_, ast.IsNot: operator.is_not,
             ast.In: lambda x, y: x in y, ast.NotIn: lambda x, y: x not in y}


def _binary(op, x, y):
    if op == ast.Mult and any(isinstance(item, (str, list, bytes, tuple)) for item in (x, y)):
        raise ValueError(tr("calc.invalid"))
    if op == ast.Mod and isinstance(x, (str, bytes)):
        raise ValueError(tr("calc.invalid"))
    value = OPERATORS[op](x, y)
    if ((isinstance(value, int) and value.bit_length() > 4096)
            or (isinstance(value, (str, bytes, list, tuple)) and len(value) > 1000000)):
        raise ValueError(tr("calc.invalid"))
    return value


def _unsupported(node):
    raise ValueError(tr("calc.python_error").format(line=getattr(node, "lineno", 1)))


class RowFunction:
    """One function with literal row keys, local assignments, conditionals and returns."""

    def __init__(self, text):
        try:
            root = ast.parse(text)
        except (SyntaxError, RecursionError) as exc:
            raise ValueError(tr("calc.python_error").format(line=getattr(exc, "lineno", 1))) from exc
        if len(root.body) != 1 or sum(1 for _ in ast.walk(root)) > 256:
            _unsupported(root)
        fn = root.body[0]
        if (not isinstance(fn, ast.FunctionDef) or fn.decorator_list or fn.returns or fn.type_params
                or len(fn.args.args) != 1 or fn.args.args[0].arg != "row" or fn.args.args[0].annotation
                or fn.args.defaults or fn.args.vararg or fn.args.kwarg or fn.args.kwonlyargs
                or fn.args.posonlyargs or not any(isinstance(n, ast.Return) and n.value for n in ast.walk(fn))):
            _unsupported(fn)
        self.columns = []
        self._names = set()
        self._run = self._block(fn.body, lambda _: None)

    def _block(self, statements, otherwise):
        operations = []
        for node in statements:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name == "row" or name in FUNCTIONS:
                    _unsupported(node)
                operations.append((name, self._expr(node.value)))
                self._names.add(name)
            elif isinstance(node, ast.Return):
                operations.append((None, self._expr(node.value) if node.value else lambda _: None))
            elif isinstance(node, ast.If):
                before = self._names.copy()
                test = self._expr(node.test)
                yes = self._block(node.body, None)
                self._names = before.copy()
                no = self._block(node.orelse, None)
                self._names = before
                operations.append((test, (yes, no)))
            else:
                _unsupported(node)

        def run(env):
            for key, value in operations:
                if key is None:
                    return value(env)
                if isinstance(key, str):
                    env[key] = value(env)
                else:
                    result = value[0 if key(env) else 1](env)
                    if result is not missing:
                        return result
            return otherwise(env) if otherwise else missing
        return run

    def _expr(self, node):
        expr = self._expr
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str, type(None))):
            return lambda env: node.value
        if isinstance(node, ast.Name) and node.id in self._names:
            return operator.itemgetter(node.id)
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Name) and node.value.id == "row":
                if not isinstance(node.slice, ast.Constant) or not isinstance(node.slice.value, str):
                    _unsupported(node)
                name = node.slice.value
                if name not in self.columns:
                    self.columns.append(name)
                index = self.columns.index(name)
                return lambda env: env["row"][index]
            base, key = expr(node.value), expr(node.slice)
            return lambda env: base(env)[key(env)]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub, ast.UAdd)):
            f = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos}[type(node.op)]
            value = expr(node.operand)
            return lambda env: f(value(env))
        if isinstance(node, ast.BoolOp):
            parts = [expr(item) for item in node.values]

            def combine(env):
                for part in parts:
                    result = part(env)
                    if bool(result) == isinstance(node.op, ast.Or):
                        break
                return result
            return combine
        if isinstance(node, ast.IfExp):
            test, yes, no = expr(node.test), expr(node.body), expr(node.orelse)
            return lambda env: yes(env) if test(env) else no(env)
        if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
            left, right = expr(node.left), expr(node.right)
            return lambda env: _binary(type(node.op), left(env), right(env))
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in OPERATORS:
            left, right = expr(node.left), expr(node.comparators[0])
            return lambda env: OPERATORS[type(node.ops[0])](left(env), right(env))
        if isinstance(node, ast.Call):
            args = [expr(x) for x in node.args]
            if isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS:
                func = FUNCTIONS[node.func.id]
                if node.keywords and (func is not timedelta or any(k.arg is None for k in node.keywords)):
                    _unsupported(node)
                kwargs = {k.arg: expr(k.value) for k in node.keywords}
                return lambda env: func(*(arg(env) for arg in args), **{k: v(env) for k, v in kwargs.items()})
            if isinstance(node.func, ast.Attribute) and node.func.attr in METHODS and not node.keywords:
                base = expr(node.func.value)
                return lambda env: getattr(base(env), node.func.attr)(*(arg(env) for arg in args))
        _unsupported(node)

    def values(self, table, spec, offset=0):
        for key in self.columns:
            if key not in table.column_names:
                raise ValueError(tr("calc.missing").format(name=key))
        for batch in table.to_batches(max_chunksize=4096):
            columns = [batch.column(key).to_pylist() for key in self.columns]
            for i in range(batch.num_rows):
                try:
                    value = self._run({"row": tuple(col[i] for col in columns)})
                    yield None if value is None else str(value)
                except (ArithmeticError, ValueError, TypeError, LookupError, AttributeError) as exc:
                    if not spec.null_on_error:
                        raise ValueError(tr("calc.row_error").format(row=offset+i+1, error=exc)) from exc
                    yield None
            offset += batch.num_rows


missing = object()
