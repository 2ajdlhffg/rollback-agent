"""确定性导出同步后处理（零模型调用）。

real1 教训：函数实现已对、落点也对，只差 __all__/.pyi/顶层导出，
功能门仍判失败，模型修复轮还要再烧一轮 token 去做机械登记。
导出登记是确定性动作，不该交给弱模型：候选补丁应用后、双门评估前，
本模块检查主契约符号——定义存在但导出缺失时自动补齐：

- 定义文件 __all__（任务要求或文件已有 __all__ 时）；
- 同名 .pyi 声明（任务要求时；无同名存根则补包 __init__.pyi，
  两者皆无才新建同名存根）；
- 契约顶层导入（from pkg import name）的包 __init__/目标模块导出，
  含其已有 __all__。

只补登记、不 invent 实现：符号未在模块级定义（或只是类方法）
一律跳过并记录原因。全部动作返回 actions 供流水线入账本；
同一仓库重复规划结果为空（幂等）。
"""
import ast
import os

from .gates import _all_names_ast, _is_non_package_path, _is_test_path, \
    _module_name_for, _primary_identifiers, _pyi_names_ast


def _read(repo, rel):
    try:
        with open(os.path.join(repo, rel), encoding="utf-8",
                  errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _module_level_defs(repo):
    """{符号: [(相对路径, 定义节点)]}，只收模块级定义（类方法不算）。"""
    defs = {}
    for root, dirs, names in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        for name in sorted(names):
            if not name.endswith(".py"):
                continue
            rel = os.path.relpath(os.path.join(root, name), repo) \
                .replace(os.sep, "/")
            if _is_test_path(rel) or _is_non_package_path(rel):
                continue
            src = _read(repo, rel)
            if src is None:
                continue
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            for node in tree.body:
                found = []
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                    found.append((node.name, node))
                elif isinstance(node, ast.Assign):
                    found += [(t.id, node) for t in node.targets
                              if isinstance(t, ast.Name)]
                elif isinstance(node, ast.AnnAssign) and \
                        isinstance(node.target, ast.Name):
                    found.append((node.target.id, node))
                for sym, def_node in found:
                    defs.setdefault(sym, []).append((rel, def_node))
    return defs


def _splice(src, lineno, col_bytes, insert):
    """按 AST 行号/UTF-8 字节列插入文本。"""
    lines = src.splitlines(keepends=True)
    if lineno < 1 or lineno > len(lines):
        return src + insert
    line = lines[lineno - 1]
    raw = line.encode("utf-8")
    col = len(raw[:col_bytes].decode("utf-8", "ignore"))
    lines[lineno - 1] = line[:col] + insert + line[col:]
    return "".join(lines)


def _public_names(src):
    """模块公开名（定义+导入别名，定义顺序），建 __all__ 时保星号导出不缩水。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    names = []
    for node in tree.body:
        cand = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            cand = [node.name]
        elif isinstance(node, ast.Assign):
            cand = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and \
                isinstance(node.target, ast.Name):
            cand = [node.target.id]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            cand = [(a.asname or a.name).split(".")[0]
                    for a in node.names if a.name != "*"]
        for n in cand:
            if not n.startswith("_") and n not in names:
                names.append(n)
    return names


def _add_to_all(src, idents):
    """把 idents 补进 __all__；已齐返回原样。返回 (新文本, 是否新建)。"""
    missing = [i for i in idents if i not in _all_names_ast(src)]
    if not missing:
        return src, False
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return src, False
    assign = None
    last_touch_end = None
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and \
                isinstance(node.target, ast.Name):
            targets = [node.target.id]
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            fn = node.value.func
            if isinstance(fn, ast.Attribute) and isinstance(
                    fn.value, ast.Name) and fn.value.id == "__all__":
                targets = ["__all__"]
        if "__all__" in targets:
            last_touch_end = node.end_lineno
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and \
                    node.value is not None:
                assign = node
    if assign is not None and isinstance(assign.value, (ast.List, ast.Tuple)):
        value = assign.value
        quote = "'"
        indent = "    "
        if value.elts:
            last = value.elts[-1]
            seg = ast.get_source_segment(src, last) or ""
            if seg[:1] in ("'", '"'):
                quote = seg[:1]
            line = src.splitlines()[last.lineno - 1]
            indent = line[:len(line) - len(line.lstrip(" \t"))] or "    "
        entries = [f"{quote}{i}{quote}" for i in missing]
        end_line = src.splitlines()[value.end_lineno - 1]
        before_bracket = end_line.encode("utf-8")[
            :value.end_col_offset - 1].decode("utf-8", "ignore")
        if value.lineno != value.end_lineno and \
                not before_bracket.strip():  # 闭合括号独占一行：逐行登记
            insert = "".join(f"{indent}{e},\n" for e in entries)
            return _splice(src, value.end_lineno,
                           value.end_col_offset - 1, insert), False
        # 单行：['a'] -> ['a', 'b']；[] -> ['b']；['a', ] -> ['a', 'b', ]
        before = src.splitlines()[value.end_lineno - 1] \
            .encode("utf-8")[:value.end_col_offset - 1].decode(
                "utf-8", "ignore").rstrip()
        if before.endswith(("[", "(")):
            insert = ", ".join(entries)
        elif before.endswith(","):
            insert = " " + ", ".join(entries) + ","
        else:
            insert = ", " + ", ".join(entries)
        return _splice(src, value.end_lineno,
                       value.end_col_offset - 1, insert), False
    if last_touch_end is not None:
        # 非字面量 __all__（拼接/变量/append 等）：在其后追加合并行，
        # list/tuple 都成立，不猜原表达式形态。
        entries = ", ".join(repr(i) for i in missing)
        lines = src.splitlines(keepends=True)
        lines.insert(last_touch_end,
                     f"__all__ = [*__all__, {entries}]\n")
        return "".join(lines), False
    # 无 __all__：新建并登记全部公开名，星号导出不因新登记而缩水。
    names = _public_names(src)
    for i in missing:
        if i not in names:
            names.append(i)
    body = "".join(f"    {n!r},\n" for n in names)
    sep = "" if src.endswith("\n\n") or not src else \
        ("\n" if src.endswith("\n") else "\n\n")
    return src + sep + f"\n__all__ = [\n{body}]\n", True


def _stub_for(node, ident):
    """由定义节点生成 .pyi 声明（签名照抄，默认值以 ... 表示）。"""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        a = node.args
        parts = []

        def fmt(arg, default=None):
            text = arg.arg
            if arg.annotation is not None:
                text += f": {ast.unparse(arg.annotation)}"
            if default is not None:
                text += " = ..."
            return text

        defaults = [None] * (len(a.args) - len(a.defaults)) + \
            list(a.defaults)
        parts += [fmt(arg, d) for arg, d in zip(a.args, defaults)]
        if a.posonlyargs:
            pos_defaults = [None] * (len(a.posonlyargs)
                                     - len(a.defaults)) + list(a.defaults)
            # defaults 对齐 posonly+args 合并序列，上面已按 args 切分；
            # posonly 带默认值时重算，避免错位。
            merged = a.posonlyargs + a.args
            merged_defaults = [None] * (len(merged) - len(a.defaults)) + \
                list(a.defaults)
            parts = [fmt(arg, d) for arg, d in
                     zip(merged, merged_defaults)]
            parts.insert(len(a.posonlyargs), "/")
            del pos_defaults
        if a.vararg is not None:
            parts.append("*" + fmt(a.vararg))
        elif a.kwonlyargs:
            parts.append("*")
        parts += [fmt(arg, d) for arg, d in
                  zip(a.kwonlyargs, a.kw_defaults)]
        if a.kwarg is not None:
            parts.append("**" + fmt(a.kwarg))
        ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) \
            else "def"
        return f"{prefix} {ident}({', '.join(parts)}){ret}: ..."
    if isinstance(node, ast.ClassDef):
        bases = [ast.unparse(b) for b in node.bases]
        suffix = f"({', '.join(bases)})" if bases else ""
        return f"class {ident}{suffix}: ..."
    if isinstance(node, ast.AnnAssign) and node.annotation is not None:
        return f"{ident}: {ast.unparse(node.annotation)}"
    return f"{ident} = ..."


def _resolve_module_file(repo, module):
    """模块名 -> 仓库相对路径（包 __init__ 或模块文件，含 src 布局）。"""
    parts = module.split(".")
    for prefix in ("", "src/"):
        for cand in (prefix + "/".join(parts) + "/__init__.py",
                     prefix + "/".join(parts) + ".py"):
            if os.path.isfile(os.path.join(repo, cand)):
                return cand
    return None


def _import_source_module(node, target_rel, target_module):
    """ImportFrom 节点解析为绝对模块名（相对导入按目标文件包路径）。"""
    if node.level == 0:
        return node.module or ""
    if os.path.basename(target_rel) == "__init__.py":
        package = target_module
    else:
        package = target_module.rpartition(".")[0]
    parts = package.split(".") if package else []
    if node.level > 1:
        parts = parts[:-(node.level - 1)] if node.level - 1 <= len(parts) \
            else []
    base = ".".join(parts)
    return f"{base}.{node.module}" if node.module else base


def _relative_import(target_rel, target_module, defining_module, ident,
                     src):
    """生成顶层导出 import 行：能相对则相对，目标文件惯用绝对则绝对。"""
    if os.path.basename(target_rel) == "__init__.py":
        package = target_module
    else:
        package = target_module.rpartition(".")[0]
    uses_absolute = False
    try:
        for node in ast.parse(src).body:
            if isinstance(node, ast.ImportFrom) and node.level == 0 and \
                    package and (node.module or "").startswith(
                        package.split(".")[0]):
                uses_absolute = True
    except SyntaxError:
        pass
    if package and defining_module.startswith(package + ".") \
            and not uses_absolute:
        rest = defining_module[len(package) + 1:]
        return f"from .{rest} import {ident}"
    if package and defining_module == package:
        return None  # 定义就在包 __init__ 本身，无需再导入
    return f"from {defining_module} import {ident}"


def _insert_import_line(src, line):
    """import 行插入顶部导入区末尾（docstring/__future__ 之后）。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return line + "\n" + src
    insert_after = 0
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            insert_after = node.end_lineno
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            insert_after = node.end_lineno
        else:
            break
    lines = src.splitlines(keepends=True)
    if insert_after == 0:
        return line + "\n" + src
    lines.insert(insert_after, line + "\n")
    return "".join(lines)


def plan_export_sync(repo, contract, changed_files=None,
                     baseline_index=None):
    """规划导出同步：返回 {blocks, actions, skipped}，不落盘。

    blocks 为 Editor 可直接 apply 的整文件块（每文件一块，合并同文件
    全部登记）；actions 逐项记录 kind/identifier/file/detail 供账本；
    skipped 记录未补原因（无模块级定义/目标模块不存在等），不假装补齐。
    changed_files 给定时只同步本候选改动文件中的定义（或基线不存在的
    新符号），不顺手改无关旧符号的登记。
    """
    repo = os.path.abspath(repo)
    contract = contract or {}
    primaries = _primary_identifiers(contract.get("identifiers"),
                                     contract.get("signatures"))
    changed = None if changed_files is None else {
        c.replace(os.sep, "/") for c in changed_files}
    baseline_defined = set((baseline_index or {}).get("defined") or {})
    defs = _module_level_defs(repo)
    texts = {}      # rel -> 规划后文本（同文件多动作合并）
    originals = {}  # rel -> 原文本（None 表示新建）
    actions, skipped = [], []

    def current(rel):
        if rel not in texts:
            originals[rel] = _read(repo, rel)
            texts[rel] = originals[rel]
        return texts[rel]

    def update(rel, new_text, action):
        if new_text is not None and new_text != current(rel):
            texts[rel] = new_text
            actions.append(action)
            return True
        return False

    for ident in primaries:
        entries = defs.get(ident) or []
        if not entries:
            skipped.append({"identifier": ident,
                            "reason": "无模块级定义（未实现或仅类方法），"
                                      "不 invent 导出"})
            continue
        eligible = [(rel, node) for rel, node in entries
                    if changed is None or rel in changed
                    or ident not in baseline_defined]
        if not eligible:
            skipped.append({"identifier": ident,
                            "reason": "定义文件非本候选改动且基线已存在，"
                                      "不顺手改登记"})
            continue
        # 主定义：优先改动文件，其次路径序（确定性）
        eligible.sort(key=lambda e: (changed is not None
                                     and e[0] not in changed, e[0]))
        main_rel, main_node = eligible[0]
        defining_module = _module_name_for(main_rel)

        # 1) 定义文件 __all__（每个 eligible 定义文件，功能门逐文件查）
        for rel, _node in eligible:
            src = current(rel)
            if src is None:
                continue
            if not (contract.get("requires_all")
                    or _has_all_assign(src)):
                continue
            new_text, created = _add_to_all(src, [ident])
            update(rel, new_text, {
                "kind": "all", "identifier": ident, "file": rel,
                "detail": ("新建 __all__ 并登记全部公开名"
                           if created else "补进定义文件 __all__")})

        # 2) .pyi 声明
        if contract.get("requires_pyi"):
            sibling = main_rel[:-3] + ".pyi"
            init_pyi = os.path.join(os.path.dirname(main_rel),
                                    "__init__.pyi").replace(os.sep, "/")
            if current(sibling) is not None:
                pyi_rel = sibling
            elif current(init_pyi) is not None:
                pyi_rel = init_pyi
            else:
                pyi_rel = sibling  # 两者皆无：新建同名存根
            src = current(pyi_rel) or ""
            if ident not in _pyi_names_ast(src):
                stub = _stub_for(main_node, ident)
                sep = "" if not src else \
                    ("\n" if src.endswith("\n\n") else
                     "\n\n" if src.endswith("\n") else "\n\n")
                new_text = src + sep + stub + "\n"
                # 存根已有 __all__ 时一并登记
                if _has_all_assign(new_text):
                    new_text, _ = _add_to_all(new_text, [ident])
                update(pyi_rel, new_text, {
                    "kind": "pyi", "identifier": ident, "file": pyi_rel,
                    "detail": f"补 .pyi 声明：{stub}"})

        # 3) 契约顶层导入导出
        for imp in contract.get("imports") or []:
            if imp.get("name") != ident:
                continue
            attr = imp.get("attr") or ident
            if attr != ident:
                skipped.append({"identifier": ident,
                                "reason": f"契约导入为点分属性 {attr}，"
                                          "非顶层符号，不同步"})
                continue
            target_module = imp.get("module") or ""
            if target_module == defining_module:
                continue  # 定义即在目标模块，导入天然成立
            target_rel = _resolve_module_file(repo, target_module)
            if target_rel is None:
                skipped.append({"identifier": ident,
                                "reason": f"顶层导入目标模块 {target_module} "
                                          "在仓库内不存在，不新建包"})
                continue
            src = current(target_rel)
            if src is None:
                continue
            defining_src = current(main_rel) or ""
            state = _top_level_state(
                src, target_rel, target_module, defining_module, ident,
                planned_all=_planned_all(texts, main_rel, ident)
                or not _has_all_assign(defining_src))
            if state == "present":
                pass
            elif state is not None:  # 显式 import 节点：补进名单
                node = state
                new_text = _add_to_import(src, node, ident)
                update(target_rel, new_text, {
                    "kind": "top_level", "identifier": ident,
                    "file": target_rel,
                    "detail": f"补进已有 from {defining_module} import 名单"})
            else:
                line = _relative_import(target_rel, target_module,
                                        defining_module, ident, src)
                if line is not None:
                    update(target_rel, _insert_import_line(src, line), {
                        "kind": "top_level", "identifier": ident,
                        "file": target_rel,
                        "detail": f"新增顶层导出：{line}"})
            # 目标文件已有 __all__ 时同步登记（无则不新建，防星号缩水）
            src = current(target_rel)
            if src is not None and _has_all_assign(src):
                new_text, _ = _add_to_all(src, [ident])
                update(target_rel, new_text, {
                    "kind": "top_level_all", "identifier": ident,
                    "file": target_rel,
                    "detail": "补进顶层导出处 __all__"})

    blocks = []
    for rel in sorted(texts):
        if texts[rel] is not None and texts[rel] != originals.get(rel):
            blocks.append({"path": rel, "search": "",
                           "replace": texts[rel], "whole": True})
    return {"blocks": blocks, "actions": actions, "skipped": skipped}


def _has_all_assign(src):
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return False
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__"
                for t in node.targets):
            return True
        if isinstance(node, (ast.AnnAssign, ast.AugAssign)) and \
                isinstance(node.target, ast.Name) and \
                node.target.id == "__all__":
            return True
    return False


def _planned_all(texts, rel, ident):
    """规划后定义文件 __all__ 是否含 ident（星号导出判定用）。"""
    src = texts.get(rel)
    return bool(src) and ident in _all_names_ast(src)


def _top_level_state(src, target_rel, target_module, defining_module,
                     ident, planned_all=False):
    """顶层导出状态：'present' 已成立 / ImportFrom 节点可补名单 / None 需新增行。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    explicit = None
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        source = _import_source_module(node, target_rel, target_module)
        if source != defining_module:
            continue
        for alias in node.names:
            if alias.name == ident and (alias.asname in (None, ident)):
                return "present"
            if alias.name == "*":
                # 星号导出：定义文件 __all__ 含符号（或无 __all__ 且
                # 公开名天然导出）即成立；__all__ 规划补齐后同样成立。
                return "present" if planned_all else explicit
        explicit = node
    # 目标文件自身已定义/导入同名（非来自定义模块）也算顶层可达，
    # 不再加重复 import 覆盖。
    if ident in _public_names(src):
        return "present"
    return explicit


def _add_to_import(src, node, ident):
    """把 ident 补进已有 from X import ... 名单（单行/多行括号均可）。"""
    seg = ast.get_source_segment(src, node) or ""
    if "(" in seg:  # 多行括号：插到闭合括号前
        lines = src.splitlines()
        # node 结束位置在闭合括号之后，退一格即括号处
        indent = "    "
        if node.names:
            last = node.names[-1]
            line = lines[last.lineno - 1] if last.lineno <= len(lines) \
                else ""
            indent = line[:len(line) - len(line.lstrip(" \t"))] or "    "
        end_line = lines[node.end_lineno - 1] \
            if node.end_lineno <= len(lines) else ""
        before_paren = end_line.encode("utf-8")[
            :node.end_col_offset - 1].decode("utf-8", "ignore")
        if node.lineno != node.end_lineno and not before_paren.strip():
            insert = f"{indent}{ident},\n"
        elif before_paren.rstrip().endswith(","):
            insert = f" {ident},"
        else:
            insert = f", {ident}"
        return _splice(src, node.end_lineno, node.end_col_offset - 1,
                       insert)
    return _splice(src, node.end_lineno, node.end_col_offset,
                   f", {ident}")
