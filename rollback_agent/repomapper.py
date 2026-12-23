"""RepoMapper: 文件树 + 符号粗索引，生成紧凑仓库地图替代全量塞上下文。"""
import ast
import os
import re
import sys

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build", ".tox"}
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".c", ".h", ".cpp", ".hpp", ".cc", ".go", ".java", ".rs"}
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
            methods = [n.name for n in node.body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            out.append(f"class {node.name}({', '.join(methods)})  # L{node.lineno}")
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
            return [sys.executable, "-m", "pytest", "-q"] + targets[:3]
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

    def render_map(self, budget_chars=6000):
        """紧凑地图；超预算按文件截断并标注（弱模型降级：纯文件树+签名）。"""
        lines = ["# 仓库地图（只读索引，勿直接编辑）"]
        for rel in self.files:
            lines.append(rel)
            for sym in self.symbols.get(rel, []):
                lines.append(f"  {sym}")
        text = "\n".join(lines)
        if len(text) > budget_chars:
            text = text[:budget_chars] + "\n... [地图按预算截断]"
        return text
