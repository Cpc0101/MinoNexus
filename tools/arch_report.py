#!/usr/bin/env python3
"""只读架构体检。

统计 MinoNexus 的 import 方向（**含函数内 import**）、模块级环、状态散落程度。
不改任何业务代码，不连数据库，不跑 pytest。

用法：
    python3 tools/arch_report.py               # 文本报告
    python3 tools/arch_report.py --json        # JSON
    python3 tools/arch_report.py --check       # 有违规时退出码 1
    python3 tools/arch_report.py --top 40      # fan-in 前 N

扫描模块和函数内的静态导入，向上依赖严格按 UPWARD_BASELINE 核对。
"""
from __future__ import annotations

import argparse
import ast
import collections
from importlib.util import resolve_name
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "mino_nexus")

# 目标分层（ring 越小越底层）。尚未迁移的旧包名单独标注，不参与强制校验。
LAYER = {
    # 0：地基。只互相依赖，不依赖任何业务概念
    "core": 0,
    "contract": 0,
    "models": 0,
    # 1：事件与账本
    "records": 1,
    # 2：身份、凭证、节点、集成插件
    "platform": 2,
    # 3：资源（设备 / 账号 / 项目 / 设计稿 / 文档库）
    "resources": 3,
    # 4：能力目录
    "catalog": 4,
    # 5：知识（政策 / 文档 / 意图面）
    "knowledge": 5,
    # 6：运行时（RunContext / 菜单 / 会话闸门）
    "runtime": 6,
    # 7：导航（图谱 / 几何 / 登录链 / 控件定位）
    "navigation": 7,
    # 8：动作空间与智能
    "action_space": 8,
    "ai": 8,
    # 9：用例工作台
    "casework": 9,
    # 10：助手（对话 / 工作区协作 / 连接器）
    "assistant": 10,
    # 11：执行循环
    "loop": 11,
    # 12：HTTP 与实时通道
    "api": 12,
    # 13：装配根
    "<root>": 13,
    # 非代码目录
    "prompts": -1,
}

# 旧包名 → 新名。services/websocket/semantic/routers 已解散（2026-10-22），现在没有别名了。
LEGACY: dict[str, str] = {}

# 存量反向依赖精确到源模块、目标模块和次数。拆掉调用时同步删除相应额度。
UPWARD_BASELINE = {
    ("assistant.assistant_tools", "app"): 1,  # 未绑定进程内 ASGI app 时的回退
}


def pkg_of(rel_path: str) -> str:
    parts = rel_path.split(os.sep)
    if len(parts) == 1:
        return "<root>"
    head = parts[0]
    return LEGACY.get(head, head)


def module_of(rel_path: str) -> str:
    return "mino_nexus." + rel_path[:-3].replace(os.sep, ".")


def _targets(node: ast.Import | ast.ImportFrom, module: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names if a.name.split(".")[0] in {"mino_nexus", "mino_scout"}]
    name = node.module or ""
    if node.level:
        name = resolve_name("." * node.level + name, module.rpartition(".")[0])
    if name == "mino_nexus":
        return [f"mino_nexus.{a.name}" for a in node.names]
    return [name] if name.split(".")[0] in {"mino_nexus", "mino_scout"} else []


def _dst_pkg(dep: str, modules: dict) -> str:
    # app/cli/startup 是装配根模块，不是未声明分层的包。
    if dep in modules:
        return modules[dep]["pkg"]
    head = dep.removeprefix("mino_nexus.").split(".")[0]
    return LEGACY.get(head, head)


def scan() -> dict:
    modules: dict[str, dict] = {}
    total_imports = 0
    lazy_imports = 0
    setattr_total = 0
    ctx_setattr = 0
    files_with_setattr: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(PKG):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, PKG)
            mod = module_of(rel)
            with open(path, encoding="utf-8") as file:
                src = file.read()
            deps: list[str] = []
            lines: list[int] = []
            try:
                for node in ast.walk(ast.parse(src)):
                    if not isinstance(node, (ast.Import, ast.ImportFrom)):
                        continue
                    targets = _targets(node, mod)
                    if not targets:
                        continue
                    count = len(targets) if isinstance(node, ast.Import) else 1
                    total_imports += count
                    if node.col_offset > 0:
                        lazy_imports += count
                    deps.extend(targets)
                    lines.extend([node.lineno] * len(targets))
            except (SyntaxError, ImportError) as exc:
                modules[mod] = {"rel": rel, "pkg": pkg_of(rel), "deps": [], "error": str(exc)}
                continue
            setattr_total += src.count("setattr(")
            ctx_setattr += src.count("setattr(ctx")
            if "setattr(" in src:
                files_with_setattr.add(rel)
            modules[mod] = {"rel": rel, "pkg": pkg_of(rel), "deps": deps, "lines": lines, "error": None}

    edges = collections.Counter()
    for mod, info in modules.items():
        src_pkg = info["pkg"]
        for dep in info["deps"]:
            dst = _dst_pkg(dep, modules)
            if dst != src_pkg:
                edges[(src_pkg, dst)] += 1

    return {
        "modules": modules,
        "edges": edges,
        "total_imports": total_imports,
        "lazy_imports": lazy_imports,
        "setattr_total": setattr_total,
        "ctx_setattr": ctx_setattr,
        "files_with_setattr": len(files_with_setattr),
    }


def violations(data: dict) -> list[dict]:
    mods = data["modules"]
    out: list[dict] = []

    def add(rule: str, mod: str, dep: str, lineno: int = 0) -> None:
        out.append({"rule": rule, "module": mod, "imports": dep, "line": lineno})

    remaining = collections.Counter(UPWARD_BASELINE)
    for mod, info in mods.items():
        pkg = info["pkg"]
        layer = LAYER.get(pkg, -1)
        if info.get("error"):
            add("R0-import-scan-failed", mod, info["error"])
        for index, dep in enumerate(info["deps"]):
            line = info["lines"][index] if "lines" in info else 0
            dst = _dst_pkg(dep, mods)
            if dep.split(".")[0] == "mino_scout":
                add("R0-imports-scout", mod, dep, line)
            elif pkg in {"core", "contract", "models"} and dst not in {"core", "contract", "models"}:
                add("R1-base-imports-upper", mod, dep, line)
            elif pkg == "records" and dst not in {"core", "contract", "models", "records"}:
                add("R2-records-not-leaf", mod, dep, line)
            elif pkg not in {"api", "<root>"} and dst == "api":
                add("R3-domain-imports-api", mod, dep, line)
            elif 0 <= layer < LAYER.get(dst, -1):
                key = mod.removeprefix("mino_nexus."), dep.removeprefix("mino_nexus.")
                if remaining[key] > 0:
                    remaining[key] -= 1
                else:
                    add("R4-imports-upper-layer", mod, dep, line)
    for (source, target), count in remaining.items():
        if count:
            add("R4-reduce-stale-baseline", "mino_nexus." + source, "mino_nexus." + target)
    return out


def cycles(data: dict) -> list[list[str]]:
    """Tarjan SCC on module graph（模块级，只看 mino_nexus 内部边）。"""
    mods = data["modules"]
    graph: dict[str, list[str]] = {}
    for mod, info in mods.items():
        graph[mod] = []
    for mod, info in mods.items():
        for dep in info["deps"]:
            # dep 可能是包或模块；能精确匹配就加边
            if dep in mods and dep != mod:
                graph[mod].append(dep)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    result: list[list[str]] = []
    counter = [0]

    def strongconnect(v: str) -> None:
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph.get(v, []):
            if w not in index:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                result.append(sorted(comp))

    for v in graph:
        if v not in index:
            strongconnect(v)
    result.sort(key=len, reverse=True)
    return result


def package_cycles(data: dict, *, collapse_base: bool = False) -> list[list[str]]:
    """包级 SCC：跨包环才是"无法单独理解一个包"的原因。包内环单独看。

    collapse_base=True 时把 ring 0（core/contract/models）并成一个 `ring0` 节点：
    底座内部互相 import 是允许的（R1），不该在"包级环"里记成环。
    """
    def name(pkg: str) -> str:
        if collapse_base and LAYER.get(pkg) == 0:
            return "ring0(core+contract+models)"
        return pkg

    graph: dict[str, set[str]] = collections.defaultdict(set)
    for info in data["modules"].values():
        src = name(info["pkg"])
        for dep in info["deps"]:
            parts = dep.split(".")
            dst_raw = parts[1] if len(parts) > 1 else "<root>"
            dst = LEGACY.get(dst_raw, dst_raw)
            dst = name(dst)
            if dst != src:
                graph[src].add(dst)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on: set[str] = set()
    out: list[list[str]] = []
    n = [0]

    def sc(v: str) -> None:
        index[v] = low[v] = n[0]
        n[0] += 1
        stack.append(v)
        on.add(v)
        for w in graph.get(v, ()):
            if w not in index:
                sc(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                out.append(sorted(comp))

    for v in list(graph):
        if v not in index:
            sc(v)
    out.sort(key=len, reverse=True)
    return out


def fan_in(data: dict) -> list[tuple[str, int]]:
    counter: collections.Counter[str] = collections.Counter()
    for info in data["modules"].values():
        for dep in info["deps"]:
            counter[dep] += 1
    return counter.most_common()


def report(data: dict, top: int = 25) -> str:
    lines: list[str] = []
    mods = data["modules"]
    total = data["total_imports"]
    lazy = data["lazy_imports"]
    lines.append("=" * 78)
    lines.append("MinoNexus 架构体检（只读）")
    lines.append("=" * 78)
    lines.append(f"模块数（含 __init__）       {len(mods)}")
    lines.append(f"mino_nexus import 总数       {total}")
    pct = (100.0 * lazy / total) if total else 0.0
    lines.append(f"其中函数内 import（延迟）    {lazy}  ({pct:.1f}%)")
    lines.append(f"setattr(...) 总数            {data['setattr_total']}")
    lines.append(f"setattr(ctx, ...)            {data['ctx_setattr']}")
    lines.append(f"含 setattr 的文件            {data['files_with_setattr']}")
    lines.append("")

    lines.append("-- 包间依赖（只列跨包，按条数） " + "-" * 40)
    for (src, dst), count in data["edges"].most_common(30):
        lines.append(f"  {src:24} -> {dst:24} {count}")
    lines.append("")

    psccs = package_cycles(data)
    lines.append(f"-- 包级环（原始）：{len(psccs)} 个 SCC " + "-" * 38)
    for comp in psccs:
        lines.append(f"  [{len(comp)}] " + ", ".join(comp))
    lines.append("")
    rsccs = package_cycles(data, collapse_base=True)
    lines.append(f"-- 包级环（底座合并）：{len(rsccs)} 个 SCC " + "-" * 34)
    for comp in rsccs:
        lines.append(f"  [{len(comp)}] " + ", ".join(comp))
    lines.append("")

    sccs = cycles(data)
    lines.append(f"-- 模块级环：{len(sccs)} 个 SCC（>1 模块） " + "-" * 30)
    for comp in sccs[:10]:
        lines.append(f"  [{len(comp)}] " + ", ".join(m.replace("mino_nexus.", "") for m in comp[:8])
                     + (" ..." if len(comp) > 8 else ""))
    lines.append("")

    viol = violations(data)
    by_rule: dict[str, list[dict]] = collections.defaultdict(list)
    for v in viol:
        by_rule[v["rule"]].append(v)
    lines.append(f"-- 存量向上依赖额度（含装配根）：{sum(UPWARD_BASELINE.values())} 处")
    lines.append(f"-- 分层规则违规：{len(viol)} 条 " + "-" * 40)
    for rule in sorted(by_rule):
        rows = by_rule[rule]
        lines.append(f"  {rule:36} {len(rows)}")
        for row in rows[:8]:
            pos = f":{row['line']}" if row["line"] else ""
            lines.append(f"      {row['module'].removeprefix('mino_nexus.')}{pos} -> {row['imports'].removeprefix('mino_nexus.')}")
    lines.append("")

    lines.append(f"-- fan-in 前 {top} " + "-" * 40)
    for mod, count in fan_in(data)[:top]:
        lines.append(f"  {count:4}  {mod.replace('mino_nexus.', '')}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--top", type=int, default=25)
    args = parser.parse_args()

    data = scan()
    if args.json:
        payload = {
            "modules": len(data["modules"]),
            "total_imports": data["total_imports"],
            "lazy_imports": data["lazy_imports"],
            "setattr_total": data["setattr_total"],
            "ctx_setattr": data["ctx_setattr"],
            "edges": {f"{s}->{d}": c for (s, d), c in data["edges"].items()},
            "cycles": cycles(data),
            "package_cycles": package_cycles(data),
            "ring_cycles": package_cycles(data, collapse_base=True),
            "upward_baseline": {f"{s}->{d}": c for (s, d), c in UPWARD_BASELINE.items()},
            "violations": violations(data),
            "fan_in": [{"module": m, "count": c} for m, c in fan_in(data)[: args.top]],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(report(data, top=args.top))

    if args.check:
        viol = violations(data)
        if viol:
            print(f"\n[FAIL] {len(viol)} 条分层规则违规", file=sys.stderr)
            return 1
        if not args.json:
            print("\n[OK] 分层规则通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
