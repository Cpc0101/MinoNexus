from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "mino_nexus"


def _returns_none_only(annotation: ast.AST | None) -> bool:
    if annotation is None:
        return True
    text = ast.unparse(annotation) if hasattr(ast, "unparse") else ""
    flat = text.replace(" ", "")
    if flat in {"None", "NoneType", "NoReturn", "Never", "..."}:
        return True
    if flat.startswith("Optional[") and "None" in flat:
        return True
    if flat.endswith("|None"):
        return True
    return False


def _terminates(stmts: list[ast.stmt]) -> bool:
    for st in reversed(stmts):
        if isinstance(st, (ast.Return, ast.Raise)):
            return True
        if isinstance(st, ast.While) and isinstance(st.test, ast.Constant) and st.test.value is True:
            return True
        if isinstance(st, ast.If):
            body_ok = _terminates(st.body)
            else_ok = _terminates(st.orelse) if st.orelse else False
            if body_ok and else_ok:
                return True
            continue
        if isinstance(st, (ast.With, ast.AsyncWith)):
            if _terminates(st.body):
                return True
            continue
        if isinstance(st, ast.Try):
            body_ok = _terminates(st.body)
            handlers_ok = all(_terminates(h.body) for h in st.handlers) if st.handlers else True
            else_ok = _terminates(st.orelse) if st.orelse else True
            if body_ok and handlers_ok and else_ok:
                return True
            continue
        break
    return False


def _protocol_methods(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [ast.unparse(b).replace(" ", "") for b in node.bases]
        if "Protocol" not in bases and "typing.Protocol" not in bases:
            continue
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.add(id(item))
    return out


def scan() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(PKG.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = path.relative_to(ROOT).as_posix()
        protocol_methods = _protocol_methods(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if id(node) in protocol_methods:
                continue
            if _returns_none_only(node.returns):
                continue
            if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(node)):
                continue
            body = [st for st in node.body if not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str))]
            if not body or _terminates(body):
                continue
            found.append((
                rel,
                f"{node.name}() 声明返回 {ast.unparse(node.returns)}，但最后一条语句不是 return —— "
                f"走到末尾会返回 None",
            ))
    return found


def main(argv: list[str]) -> int:
    verbose = "-v" in argv or "--verbose" in argv
    found = scan()
    if not found:
        if verbose:
            files = [p for p in PKG.rglob("*.py") if "__pycache__" not in p.parts]
            print(f"扫描了 {len(files)} 个模块，没有会掉出末尾的函数")
        print("[OK] 没有会掉出末尾的函数")
        return 0
    print(f"[FAIL] {len(found)} 个函数可能返回 None（调用方取属性会 AttributeError）")
    print("=" * 78)
    for rel, message in found:
        print(f"  {rel}")
        print(f"      {message}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
