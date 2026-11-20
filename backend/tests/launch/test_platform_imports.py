"""平台管理後台不 import 任何業務模組（細部設計 §5.5.7、子專案 6 Task 11、preflight R-12／R-22）。

以 AST 收集 `src.modules.platform_admin` 每個檔案的 import，遞迴展開 `src.modules.*` 與
`src.platform.*` 內的目標（`from X import Y` 時 `X.Y` 是模組就一併展開），結果不得包含業務模組、
`billing.issue`、`billing.settlement` 與 `billing.purge`。
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
PACKAGE = "src.modules.platform_admin"
FORBIDDEN = (
    "src.modules.erp",
    "src.modules.crm",
    "src.modules.einvoice",
    "src.modules.channels",
    "src.modules.migration",
    "src.modules.privacy",
    "src.modules.company_export",
    "src.modules.billing.issue",
    "src.modules.billing.settlement",
    "src.modules.billing.purge",
)
ALLOWED_BILLING = (
    "src.modules.billing.entity",
    "src.modules.billing.platform_api",
    "src.modules.billing.plans",
    "src.modules.billing.subscription",
)
EXPANDED = ("src.modules.", "src.platform.")


def _file(module: str) -> Path | None:
    base = SRC.parent.joinpath(*module.split("."))
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    return None


def _package_of(module: str, path: Path) -> str:
    return module if path.name == "__init__.py" else module.rsplit(".", 1)[0]


def imported_names(module: str, source: str, path: Path) -> set[str]:
    """這個檔案 import 的模組名稱：`import X`、`from X import Y`（X 與 X.Y 都記；相對 import
    先換成絕對名稱）。"""
    out: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = _package_of(module, path).split(".")
                base = ".".join(parts[: len(parts) - node.level + 1])
                target = f"{base}.{node.module}" if node.module else base
            else:
                target = node.module or ""
            out.add(target)
            out.update(f"{target}.{alias.name}" for alias in node.names)
    return out


def closure(roots: list[str]) -> set[str]:
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        module = stack.pop()
        if module in seen:
            continue
        seen.add(module)
        # `import a.b.c` 也會執行 a.b 的 `__init__.py`：上層套件一併展開
        parent = module.rsplit(".", 1)[0]
        if parent.startswith(EXPANDED) and parent not in seen:
            stack.append(parent)
        path = _file(module)
        if path is None:
            continue
        for name in imported_names(module, path.read_text(encoding="utf-8"), path):
            # 只展開專案內的模組；`from X import 函式` 的 X.函式 沒有檔案，略過
            if name.startswith(EXPANDED) and _file(name) is not None and name not in seen:
                stack.append(name)
    return {m for m in seen if _file(m) is not None}


def _roots() -> list[str]:
    folder = SRC / "modules" / "platform_admin"
    return [f"{PACKAGE}.{p.stem}" if p.stem != "__init__" else PACKAGE for p in folder.glob("*.py")]


def _hits(modules: set[str]) -> list[str]:
    return sorted(m for m in modules if m.startswith(FORBIDDEN))


def test_platform_admin_imports_no_business_modules() -> None:
    roots = _roots()
    assert f"{PACKAGE}.router" in roots and f"{PACKAGE}.companies" in roots
    found = closure(roots)
    assert _hits(found) == []
    # 健全性：展開確實走進了平台層與允許的帳單介面
    assert "src.modules.billing.platform_api" in found
    assert "src.platform.limits_counted" in found
    assert set(m for m in found if m.startswith("src.modules.billing.")) >= set(ALLOWED_BILLING)


def test_import_walker_sees_every_form(tmp_path: Path) -> None:
    """`from src.modules import erp`、`from src.modules.billing import settlement`、`import X`
    與相對 import 都會被收集。"""
    source = (
        "from src.modules import erp\n"
        "from src.modules.billing import settlement\n"
        "import src.modules.crm.router\n"
        "from . import companies\n"
        "from .. import einvoice\n"
    )
    path = tmp_path / "probe.py"
    names = imported_names(f"{PACKAGE}.probe", source, path)
    assert "src.modules.erp" in names
    assert "src.modules.billing.settlement" in names
    assert "src.modules.crm.router" in names
    assert f"{PACKAGE}.companies" in names
    assert "src.modules.einvoice" in names
    assert _hits(names) == [
        "src.modules.billing.settlement",
        "src.modules.crm.router",
        "src.modules.einvoice",
        "src.modules.erp",
    ]
