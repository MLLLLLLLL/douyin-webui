# coding=utf-8
"""分层依赖约束。

代码库的依赖方向固定为：

    src/douyin_get（协议与核心） → utils / request_builder（基础设施）
        → services / cookie（领域服务） → dy_live（直播运行时） → 根模块（入口）

- **模块级 import 必须严格遵循分层**：底层不得在模块加载期依赖上层。
- **函数内延迟 import** 允许存在，但仅限 `KNOWN_DEFERRED_UPWARD` 记录的既有债务；
  新增向上依赖会导致本用例失败。修复一处就删除对应条目，不要扩大白名单。
- 任何非入口模块都不得依赖 `web_server` / `main` / `app_entry`。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# 层级：数字越小越底层。未列出的顶层包（如测试）不参与检查。
LAYER = {
    "douyin_get": 0,
    "utils": 1,
    "request_builder": 1,
    "cookie": 2,
    "services": 2,
    "dy_live": 3,
}
ENTRY_MODULES = {"web_server", "main", "app_entry"}

# 既有债务：(相对路径, 被导入的顶层包) —— 仅在函数体内延迟 import。
# 修复后请删除对应行，禁止新增。
# 当前已清零：utils.llm_insights 的 Profile 解析上移到 services.live_insight_config、
# SSRF 校验下沉到 douyin_get.core.url_safety；request_builder.auth 的抓取方法是无调用方的死代码。
KNOWN_DEFERRED_UPWARD: set[tuple[str, str]] = set()

SOURCE_DIRS = ("src/douyin_get", "utils", "request_builder", "services", "cookie", "dy_live")
SOURCE_FILES = ("web_server.py", "main.py", "app_entry.py")


def _package_of(path: Path) -> str:
    rel = path.relative_to(ROOT)
    if rel.parts[0] == "src":
        return "douyin_get"
    if len(rel.parts) == 1:
        return rel.stem
    return rel.parts[0]


def _iter_sources():
    for d in SOURCE_DIRS:
        base = ROOT / d
        if base.is_dir():
            yield from sorted(base.rglob("*.py"))
    for name in SOURCE_FILES:
        p = ROOT / name
        if p.is_file():
            yield p


def _top_level_imports(tree: ast.AST):
    """模块级 import 的顶层包名集合。"""
    found = set()
    for node in tree.body:  # 只看模块顶层语句
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[0])
    return found


def _deferred_imports(tree: ast.AST):
    """函数体内 import 的顶层包名集合（含 async 函数）。"""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if isinstance(child, ast.ImportFrom) and child.module and child.level == 0:
                    found.add(child.module.split(".")[0])
                elif isinstance(child, ast.Import):
                    for alias in child.names:
                        found.add(alias.name.split(".")[0])
    return found


def _parse(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8", errors="ignore"))


@pytest.mark.parametrize("path", list(_iter_sources()), ids=lambda p: str(p.relative_to(ROOT)))
def test_module_level_imports_respect_layers(path):
    """模块级不得向上依赖，也不得依赖任何入口模块。"""
    pkg = _package_of(path)
    violations = []
    for dep in _top_level_imports(_parse(path)):
        if dep in ENTRY_MODULES and pkg not in ENTRY_MODULES:
            violations.append(f"依赖入口模块 {dep}")
        elif pkg in LAYER and dep in LAYER and LAYER[dep] > LAYER[pkg]:
            violations.append(f"向上依赖 {dep}（L{LAYER[pkg]} → L{LAYER[dep]}）")
    assert not violations, (
        f"{path.relative_to(ROOT)} 存在模块级分层违规：" + "；".join(violations)
        + "。请改为函数内延迟导入，并加入 KNOWN_DEFERRED_UPWARD。"
    )


@pytest.mark.parametrize("path", list(_iter_sources()), ids=lambda p: str(p.relative_to(ROOT)))
def test_deferred_imports_are_known_debt(path):
    """函数内向上依赖只允许出现在已登记的历史债务中。"""
    pkg = _package_of(path)
    rel = str(path.relative_to(ROOT)).replace("\\", "/")
    violations = []
    for dep in _deferred_imports(_parse(path)):
        if dep in ENTRY_MODULES and pkg not in ENTRY_MODULES:
            if (rel, dep) not in KNOWN_DEFERRED_UPWARD:
                violations.append(f"新增对入口模块 {dep} 的延迟依赖")
        elif pkg in LAYER and dep in LAYER and LAYER[dep] > LAYER[pkg]:
            if (rel, dep) not in KNOWN_DEFERRED_UPWARD:
                violations.append(f"新增向上延迟依赖 {dep}（L{LAYER[pkg]} → L{LAYER[dep]}）")
    assert not violations, (
        f"{path.relative_to(ROOT)} 引入未登记的反向依赖：" + "；".join(violations)
        + "。若确有必要，需在 ADR 中说明理由后再加入白名单。"
    )


def test_debt_whitelist_has_no_stale_entries():
    """白名单条目必须仍然真实存在，避免修复后残留过期豁免。"""
    stale = []
    for rel, dep in sorted(KNOWN_DEFERRED_UPWARD):
        path = ROOT / rel
        if not path.is_file():
            stale.append(f"{rel} 已不存在")
            continue
        if dep not in _deferred_imports(_parse(path)):
            stale.append(f"{rel} 已不再延迟依赖 {dep}")
    assert not stale, "以下白名单条目已过期，请从 KNOWN_DEFERRED_UPWARD 删除：" + "；".join(stale)


# ——— 导入符号可解析性 ——————————————————————————————————————————
# 重构把符号迁到新模块后，旧的 `from X import Y` 会变成运行期 ImportError，
# 而静态编译与未使用导入检查都发现不了。本用例静态核对内部模块导入的每个名字
# 是否真实存在于目标模块的顶层定义中。

_INTERNAL_ROOTS = ("api", "utils", "services", "dy_live", "cookie", "request_builder", "douyin_get")


def _module_path(module: str) -> Path | None:
    """把内部模块名映射到源文件路径；非内部模块返回 None。"""
    parts = module.split(".")
    if not parts or parts[0] not in _INTERNAL_ROOTS:
        return None
    base = ROOT / "src" if parts[0] == "douyin_get" else ROOT
    target = base.joinpath(*parts)
    if target.with_suffix(".py").is_file():
        return target.with_suffix(".py")
    init = target / "__init__.py"
    return init if init.is_file() else None


def _top_level_names(path: Path) -> set[str]:
    """模块可被导入的名字：定义、赋值目标与 import 别名。"""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8", errors="ignore"))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
    return names


def test_internal_imports_resolve_to_definitions():
    """所有内部 `from X import Y` 的 Y 必须存在于 X 的顶层定义。"""
    missing = []
    for path in sorted(list(_iter_sources()) + list((ROOT / "ci_tests").glob("*.py"))):
        tree = _parse(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module or node.level:
                continue
            target = _module_path(node.module)
            if target is None:
                continue
            defined = _top_level_names(target)
            for alias in node.names:
                if alias.name == "*" or alias.name in defined:
                    continue
                # 从包导入子模块：from api import dashboard
                if _module_path(f"{node.module}.{alias.name}") is not None:
                    continue
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno} 导入 {node.module}.{alias.name}")
    assert not missing, (
        "以下导入指向不存在的符号（重构后未同步更新）：\n  " + "\n  ".join(missing)
    )


# ——— 有意保留的门面 ————————————————————————————————————————————
# utils/app_paths 是 douyin_get.core.paths 的转发层，职责有且只有两个：
# 导入时把 src/ 注入 sys.path；作为测试替换运行根目录的唯一接缝。
# 一旦往里加第二个职责，它就会长成与 core.paths 并行的真相来源。

_FACADE_MODULE = "utils/app_paths.py"
_FACADE_ALLOWED_IMPORTS = {"__future__", "bootstrap", "douyin_get.core.paths"}
_FACADE_ALLOWED_CALLS = {"ensure_src_path"}
_FACADE_ALLOWED_ASSIGNS = {"__all__"}


def test_app_paths_facade_holds_no_logic():
    path = ROOT / _FACADE_MODULE
    assert path.is_file(), f"{_FACADE_MODULE} 是路径注入的惰性保证点，不应删除"

    tree = _parse(path)
    imports: set[str] = set()
    calls: set[str] = set()
    assigns: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            imports.add(node.module or "")
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            calls.add(getattr(node.value.func, "id", ""))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                assigns.add(getattr(target, "id", ""))
        elif isinstance(node, ast.AnnAssign):
            assigns.add(getattr(node.target, "id", ""))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            raise AssertionError(
                f"{_FACADE_MODULE} 不应定义 {node.name}：门面只做转发，逻辑请放进 douyin_get.core.paths"
            )

    assert imports <= _FACADE_ALLOWED_IMPORTS, (
        f"{_FACADE_MODULE} 引入了计划外的模块：{sorted(imports - _FACADE_ALLOWED_IMPORTS)}"
    )
    assert calls <= _FACADE_ALLOWED_CALLS, (
        f"{_FACADE_MODULE} 出现了计划外的模块级调用：{sorted(calls - _FACADE_ALLOWED_CALLS)}"
    )
    assert assigns <= _FACADE_ALLOWED_ASSIGNS, (
        f"{_FACADE_MODULE} 出现了计划外的模块级赋值：{sorted(assigns - _FACADE_ALLOWED_ASSIGNS)}"
    )
