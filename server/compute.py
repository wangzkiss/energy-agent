"""受限表达式计算：让模型对已取回的行做聚合/比率，而不是靠心算。

安全模型：只解析单个表达式，白名单 AST 节点 + 白名单函数，禁止属性访问、
禁止 import/lambda/赋值/推导式以外的复杂结构，且不暴露任何内置函数。
"""
from __future__ import annotations

import ast
import statistics
from typing import Any

MAX_EXPR_CHARS = 4000
MAX_ROWS = 2000


class ComputeError(ValueError):
    """表达式不安全或运行时出错。"""


def mean(values: list[float]) -> float:
    return statistics.mean(values) if values else 0.0


def median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def pct(values: list[float], q: float) -> float:
    """简单分位：排序后取最近秩，q 取 0~100。"""
    if not values:
        return 0.0
    order = sorted(values)
    rank = max(0, min(len(order) - 1, round((float(q) / 100.0) * (len(order) - 1))))
    return order[rank]


SAFE_FUNCS: dict[str, Any] = {
    "sum": sum,
    "len": len,
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "sorted": sorted,
    "any": any,
    "all": all,
    "float": float,
    "int": int,
    "mean": mean,
    "median": median,
    "pct": pct,
}

ALLOWED_NODES: tuple[type[ast.AST], ...] = (
    ast.Expression,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.Subscript,
    ast.Slice,
    ast.ListComp,
    ast.SetComp,
    ast.GeneratorExp,
    ast.comprehension,
    ast.Store,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.keyword,
    ast.And,
    ast.Or,
    ast.Not,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.USub,
    ast.UAdd,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Is,
    ast.IsNot,
)


def _check(tree: ast.AST) -> None:
    # 推导式绑定的临时变量（如 [r['x'] for r in rows] 里的 r）是合法的。
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.comprehension):
            for target in ast.walk(node.target):
                if isinstance(target, ast.Name):
                    bound.add(target.id)
    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_NODES):
            raise ComputeError(f"不允许的语法：{type(node).__name__}")
        if isinstance(node, ast.Name):
            if node.id.startswith("__"):
                raise ComputeError("不允许访问双下划线名字")
            if node.id not in SAFE_FUNCS and node.id != "rows" and node.id not in bound:
                raise ComputeError(f"未知名字：{node.id}（只能用 rows、推导式变量和白名单函数）")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in SAFE_FUNCS:
                raise ComputeError("只允许调用白名单函数（sum/len/min/max/abs/round/sorted/any/all/float/int/mean/median/pct）")


def evaluate(expr: str, rows: list[dict[str, Any]]) -> Any:
    """在 rows 上求值；出错抛 ComputeError。"""
    text = (expr or "").strip()
    if not text:
        raise ComputeError("表达式为空")
    if len(text) > MAX_EXPR_CHARS:
        raise ComputeError(f"表达式过长（>{MAX_EXPR_CHARS} 字符）")
    if len(rows) > MAX_ROWS:
        rows = rows[:MAX_ROWS]
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ComputeError(f"语法错误：{exc.msg}") from exc
    _check(tree)
    env: dict[str, Any] = {"rows": rows}
    env.update(SAFE_FUNCS)
    # 白名单函数同时放进 globals：推导式/排序 key 会在新帧里按 globals 解析名字，
    # 只放 locals 会报 “name 'float' is not defined”。
    global_env: dict[str, Any] = {"__builtins__": {}, "rows": rows}
    global_env.update(SAFE_FUNCS)
    try:
        return eval(compile(tree, "<compute>", "eval"), global_env, env)
    except ZeroDivisionError as exc:
        raise ComputeError("除数为 0：先过滤掉空值或改口径") from exc
    except (KeyError, IndexError, TypeError) as exc:
        raise ComputeError(f"取值失败：{exc}；确认列名与 rows 里的字段一致") from exc


__all__ = ["ComputeError", "SAFE_FUNCS", "evaluate", "mean", "median", "pct"]
