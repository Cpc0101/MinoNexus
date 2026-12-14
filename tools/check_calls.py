from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "mino_nexus"


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


def _signatures(tree: ast.AST) -> dict[str, tuple[set[str], bool]]:
    out: dict[str, tuple[set[str], bool]] = {}
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            names = {
                a.arg
                for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
            }
            out[node.name] = (names, args.kwarg is not None)
    return out


def scan() -> list[tuple[str, str]]:
    trees: dict[str, ast.AST] = {}
    for path in sorted(PKG.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            trees[_module_name(path)] = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
    sigs = {mod: _signatures(tree) for mod, tree in trees.items()}
    modules = set(trees)

    found: list[tuple[str, str]] = []
    for mod, tree in trees.items():
        named: dict[str, tuple[str, str]] = {}
        aliases: dict[str, str] = {}
        for node in getattr(tree, "body", []):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("mino_nexus"):
                        bound = alias.asname or alias.name.split(".")[0]
                        aliases[bound] = alias.name if alias.asname else alias.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("mino_nexus"):
                for alias in node.names:
                    target_mod = f"{node.module}.{alias.name}"
                    if target_mod in modules:
                        aliases[alias.asname or alias.name] = target_mod
                    else:
                        named[alias.asname or alias.name] = (node.module, alias.name)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            target: tuple[str, str] | None = None
            if isinstance(func, ast.Name) and func.id in named:
                target = named[func.id]
            elif isinstance(func, ast.Name) and func.id in sigs[mod]:
                target = (mod, func.id)
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                target_mod = aliases.get(func.value.id)
                if target_mod:
                    target = (target_mod, func.attr)
            if not target:
                continue
            sig = sigs.get(target[0], {}).get(target[1])
            if sig is None:
                continue
            params, has_kwargs = sig
            if has_kwargs:
                continue
            for keyword in node.keywords:
                if keyword.arg and keyword.arg not in params:
                    rel = Path(*mod.split(".")).with_suffix(".py").as_posix()
                    found.append((
                        rel,
                        f"L{node.lineno} 调用 {target[0].split('.')[-1]}.{target[1]}() 传了不存在的参数 "
                        f"`{keyword.arg}`（形参: {', '.join(sorted(params)) or '无'}）",
                    ))
    return found


def main(argv: list[str]) -> int:
    verbose = "-v" in argv or "--verbose" in argv
    found = scan()
    if not found:
        if verbose:
            files = [p for p in PKG.rglob("*.py") if "__pycache__" not in p.parts]
            print(f"扫描了 {len(files)} 个模块，关键字参数与形参一致")
        print("[OK] 关键字参数与形参一致")
        return 0
    print(f"[FAIL] {len(found)} 处调用传了不存在的关键字参数（首次调用就 TypeError）")
    print("=" * 78)
    for rel, message in found:
        print(f"  {rel}")
        print(f"      {message}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
