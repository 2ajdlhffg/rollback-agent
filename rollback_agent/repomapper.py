"""RepoMapper: 文件树 + 符号粗索引，生成紧凑仓库地图替代全量塞上下文。"""
import ast
import configparser
import importlib.util
import os
import re
import shlex
import sys

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build", ".tox"}
CODE_EXT = {".py", ".pyi", ".js", ".ts", ".tsx", ".c", ".h", ".cpp", ".hpp", ".cc", ".go", ".java", ".rs"}
MAX_FILE_BYTES = 512_000


def _py_symbols(path):
    try:
        tree = ast.parse(open(path, encoding="utf-8", errors="replace").read())
    except (SyntaxError, OSError):
        return []
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = ", ".join(a.arg for a in node.args.args)
            out.append(f"def {node.name}({args})  # L{node.lineno}")
        elif isinstance(node, ast.ClassDef):
            methods = [n for n in node.body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            out.append(f"class {node.name}({', '.join(n.name for n in methods)})"
                       f"  # L{node.lineno}")
            # 方法单独成行带行号：任务锚点常是类方法（croniter.match
            # L1292、Dict.__missing__ L64），只列类名模型找不到落点。
            for n in methods:
                args = ", ".join(a.arg for a in n.args.args)
                out.append(f"def {node.name}.{n.name}({args})  # L{n.lineno}")
    return out


_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)|^\s*(?:[\w:*&<>]+\s+)+(\w+)\s*\([^;{]*\)\s*\{",
    re.M)


def _generic_symbols(path):
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return []
    names = []
    for m in _FUNC_RE.finditer(text):
        name = m.group(1) or m.group(2)
        if name and name not in ("if", "for", "while", "switch", "return"):
            names.append(name)
    return [f"fn {n}" for n in dict.fromkeys(names)][:40]


# ---------- addopts 里 --cov* 剥离（real4 baseline exit4 根因） ----------
# parse 仓 pyproject addopts 带 --cov=parse 等 pytest-cov 参数，服务器
# 没装该插件时 pytest 直接 exit 4（unrecognized arguments），
# test_count 解析不出、回归证据不足、扩候选被阻断。覆盖率不是回归
# 证据的一部分：入口构造时把 --cov* 从 addopts 剥掉，其余参数
# （--doctest-modules 等仓内自有口径）原样保留，经 -o addopts= 注入。

_COV_VALUE_OPTS = {"--cov", "--cov-report", "--cov-config",
                   "--cov-fail-under", "--cov-context"}


def strip_cov_addopts(tokens):
    """addopts token 列表 -> (保留列表, 剥离数)。--cov* 全剥，
    带空格值的形式（--cov-report term-missing）连值一起剥。"""
    kept, stripped, i = [], 0, 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--no-cov" or tok.startswith("--cov"):
            stripped += 1
            i += 1
            if tok in _COV_VALUE_OPTS and i < len(tokens) \
                    and not tokens[i].startswith("-"):
                i += 1
            continue
        kept.append(tok)
        i += 1
    return kept, stripped


def _read_addopts(repo):
    """读目标仓 pytest 配置的 addopts token 列表；无配置/无 addopts
    返回 None。按 pytest 查找顺序：pytest.ini > pyproject.toml >
    tox.ini > setup.cfg。"""
    ini = os.path.join(repo, "pytest.ini")
    if os.path.isfile(ini):
        return _ini_addopts(ini, "pytest")
    toml_path = os.path.join(repo, "pyproject.toml")
    if os.path.isfile(toml_path):
        try:
            import tomllib
            with open(toml_path, "rb") as f:
                data = tomllib.load(f)
            addopts = data.get("tool", {}).get("pytest", {}) \
                .get("ini_options", {}).get("addopts")
        except Exception:
            addopts = None
        if isinstance(addopts, str):
            return shlex.split(addopts)
        if isinstance(addopts, list):
            return [str(t) for t in addopts]
        return None
    for name, section in (("tox.ini", "pytest"),
                          ("setup.cfg", "tool:pytest")):
        path = os.path.join(repo, name)
        if os.path.isfile(path):
            return _ini_addopts(path, section)
    return None


def _ini_addopts(path, section):
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
        raw = parser.get(section, "addopts", fallback=None)
    except configparser.Error:
        return None
    return shlex.split(raw) if raw else None


def pytest_addopts_override(repo):
    """addopts 含 --cov* 时返回 ['-o', 'addopts=<剥离后>']，否则 []。"""
    tokens = _read_addopts(repo)
    if not tokens:
        return []
    kept, stripped = strip_cov_addopts(tokens)
    if not stripped:
        return []
    return ["-o", "addopts=" + shlex.join(kept)]


class RepoMapper:
    def __init__(self, repo):
        self.repo = os.path.abspath(repo)
        self.files = []          # 相对路径列表
        self.symbols = {}        # 相对路径 -> [符号行]

    def scan(self):
        for root, dirs, names in os.walk(self.repo):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            for name in sorted(names):
                path = os.path.join(root, name)
                rel = os.path.relpath(path, self.repo)
                self.files.append(rel)
                ext = os.path.splitext(name)[1].lower()
                if ext in CODE_EXT and os.path.getsize(path) <= MAX_FILE_BYTES:
                    syms = _py_symbols(path) if ext == ".py" else _generic_symbols(path)
                    if syms:
                        self.symbols[rel] = syms
        return self

    def _test_dirs(self):
        """含 test_*.py/*_test.py 的目录（相对路径），根 tests 优先、
        其次 src 布局 src/<pkg>/tests、再按深度。"""
        dirs = set()
        for f in self.files:
            rel = f.replace(os.sep, "/")
            base = os.path.basename(rel)
            if (base.startswith("test_") or base.endswith("_test.py")) \
                    and base.endswith(".py"):
                dirs.add(os.path.dirname(rel) or ".")
        def rank(d):
            if d in ("tests", "test"):
                return (0, d)
            if d.startswith("src/") and d.rsplit("/", 1)[-1] in ("tests", "test"):
                return (1, d)
            if d == ".":
                return (3, d)
            return (2, d.count("/"), d)
        return sorted(dirs, key=rank)

    def _is_pytest_repo(self):
        for f in self.files:
            rel = f.replace(os.sep, "/")
            if os.path.basename(rel) in ("conftest.py", "pytest.ini"):
                return True
            if os.path.basename(rel) in ("pyproject.toml", "setup.cfg"):
                try:
                    text = open(os.path.join(self.repo, f),
                                encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                if "[tool.pytest" in text or "[tool:pytest]" in text:
                    return True
        return False

    def test_entry(self):
        """探测测试入口：pytest 标记仓走 pytest；否则 unittest discover
        并按布局选 -s/-t（根 tests/、src/<pkg>/tests、嵌套 tests/）。
        解释器用 sys.executable，保证测的是当前 Python。"""
        dirs = self._test_dirs()
        if not dirs:
            return None
        if self._is_pytest_repo():
            targets = [d for d in dirs if d != "."] or ["."]
            if importlib.util.find_spec("pytest") is not None:
                # addopts --cov* 剥离：pytest-cov 未装时不让 baseline
                # exit 4 把回归证据打没（real4 12-24 同版本跑）。
                return [sys.executable, "-m", "pytest", "-q"] \
                    + pytest_addopts_override(self.repo) + targets[:3]
            # pytest 缺失降级 function runner（real4）：评审环境不保证
            # 装 pytest，直接 -m pytest 崩溃会让回归门证据不足、
            # 候选白扩。标准库逐个调用 test_* 函数拿真跑证据。
            runner = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "function_runner.py")
            return [sys.executable, runner] + targets[:3]
        d = dirs[0]
        argv = [sys.executable, "-m", "unittest", "discover",
                "-s", d, "-p", "test_*.py"]
        if d.startswith("src/"):
            argv += ["-t", "src"]
        elif "/" in d:
            argv += ["-t", "."]
        return argv

    def test_env(self):
        """src 布局把 src/ 加入 PYTHONPATH，测试才能导入包。"""
        src = os.path.join(self.repo, "src")
        if os.path.isdir(src):
            return {"PYTHONPATH": src}
        return {}

    def resolve_pinned(self, pinned_paths=(), module_hints=()):
        """把钉住路径/模块提示解析为仓内相对路径（全路径）。

        显式路径先精确匹配、再后缀匹配（任务写 strutils.py 或
        boltons/strutils.py 而仓根不同）；模块提示逐级缩短前缀试
        a/b.py、a/b/__init__.py 及 src/ 布局。解析不到的丢弃
        （d.inner.missing 这类属性链不是文件）。
        """
        files = [f.replace(os.sep, "/") for f in self.files]
        out = []
        def add(rel):
            if rel in files and rel not in out:
                out.append(rel)
        for p in pinned_paths or ():
            p = str(p).replace("\\", "/").lstrip("./")
            if p in files:
                add(p)
                continue
            suffix = [f for f in files if f.endswith("/" + p)]
            if suffix:
                add(sorted(suffix, key=len)[0])
        for hint in module_hints or ():
            parts = str(hint).strip(".").split(".")
            for n in range(len(parts), 0, -1):
                stem = "/".join(parts[:n])
                last = parts[n - 1]
                cands = [f"{stem}.py", f"src/{stem}.py",
                         f"{stem}/{last}.py", f"src/{stem}/{last}.py",
                         f"{stem}/__init__.py", f"src/{stem}/__init__.py"]
                hit = next((c for c in cands if c in files), None)
                if hit:
                    add(hit)
                    break
        return out

    @staticmethod
    def _select_symbols(symbols, kws, cap):
        """相关符号优先：关键词命中的符号（带行号）排前，其余按
        原序补位到 cap。旧版取前 12 个，derangements(L892)/
        croniter.match(L1292) 这类锚点永远进不了地图。"""
        def rank(sym):
            # 精确符号名 > 名字含关键词 > 参数/类方法表含关键词：
            # 否则 real4 的 def parse(L943) 会被一串 format 子串挤掉。
            m = re.match(r"(?:def|class)\s+([\w.]+)", sym)
            name = (m.group(1) if m else "").lower()
            short = name.rsplit(".", 1)[-1]
            if short in kws:
                return 0
            if any(k in short for k in kws):
                return 1
            if any(k in sym.lower() for k in kws):
                return 2
            return 3
        ordered = sorted(enumerate(symbols),
                           key=lambda t: (rank(t[1]), t[0]))
        return [s for _, s in ordered][:cap]

    def render_map(self, budget_chars=2400, keywords=(), pinned_paths=(),
                   module_hints=()):
        """紧凑地图（默认 2400 字符≈600 token）：钉住锚点置顶。

        钉住文件（任务显式路径/模块提示解析结果）全路径置顶标注，
        不受预算截断；其余文件按相关符号/路径打分，每文件只列
        相关优先的至多 6 个符号（带行号），测试文件只列路径；
        超预算整文件丢弃并标注省略数，不切半行。
        """
        kws = [k.lower() for k in (keywords or ()) if k]
        pinned = self.resolve_pinned(pinned_paths, module_hints)
        def score(rel):
            low = rel.lower()
            syms = self.symbols.get(rel, [])
            rel_syms = 0 if "test" in low else sum(
                1 for s in syms if any(k in s.lower() for k in kws))
            sc = rel_syms * 4 + sum(2 for k in kws if k in low)
            if os.path.splitext(rel)[1].lower() in CODE_EXT:
                sc += 1
            if os.path.basename(rel) == "__init__.py":
                sc += 1
            if "test" in low:
                sc -= 6
            return -sc, rel
        lines = ["# 仓库地图（只读索引，★钉住=任务落点锚点，全路径，符号带行号）"]
        omitted = 0
        ordered = pinned + [f for f in sorted(self.files, key=score)
                            if f not in pinned]
        for rel in ordered:
            is_pinned = rel in pinned
            block = [f"★钉住 {rel}" if is_pinned else rel]
            if is_pinned or "test" not in rel.lower():
                cap = 10 if is_pinned else 6
                block += [f"  {sym}" for sym in
                          self._select_symbols(self.symbols.get(rel, []),
                                               kws, cap)]
            if not is_pinned and \
                    len("\n".join(lines + block)) > budget_chars - 60:
                omitted += 1
                continue
            lines += block
        if omitted:
            lines.append(f"... [地图省略 {omitted} 个低相关文件，可 read_file 查看]")
        return "\n".join(lines)
