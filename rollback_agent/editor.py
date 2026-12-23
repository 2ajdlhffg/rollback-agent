"""Editor: SEARCH/REPLACE 文本补丁协议 + 编辑护栏（语法检查失败拒绝并回滚）。

协议（每块）:
    <<<<<<< SEARCH <相对路径>
    <原文，必须在文件中唯一匹配；为空表示新建文件>
    =======
    <新文>
    >>>>>>> REPLACE
"""
import ast
import difflib
import os
import re

_BLOCK = re.compile(
    r"<{7}\s*SEARCH\s+(?P<path>\S+)\s*\n(?P<search>.*?)\n?={7}\s*\n(?P<replace>.*?)\n?>{7}\s*REPLACE",
    re.S)


class EditRejected(Exception):
    """护栏拒绝：携带错误+尝试diff+原代码三件套，供喂回模型修复。"""

    def __init__(self, reason, path="", attempted_diff="", original=""):
        super().__init__(reason)
        self.reason = reason
        self.path = path
        self.attempted_diff = attempted_diff
        self.original = original

    def feedback(self):
        return (f"编辑被拒绝：{self.reason}\n文件：{self.path}\n"
                f"尝试的diff：\n{self.attempted_diff}\n原代码：\n{self.original}")


def parse_patch(text):
    return [{"path": m.group("path"), "search": m.group("search"),
             "replace": m.group("replace")} for m in _BLOCK.finditer(text or "")]


def _guard_syntax(rel, new_text):
    if rel.endswith(".py"):
        try:
            ast.parse(new_text)
        except SyntaxError as e:
            raise EditRejected(f"Python语法检查失败: {e}", path=rel)


_TEST_DIRS = {"tests", "test", "testing"}


def is_test_path(rel):
    parts = rel.replace(os.sep, "/").split("/")
    base = parts[-1]
    return (any(part in _TEST_DIRS for part in parts[:-1])
            or base.startswith("test_") or base.endswith("_test.py")
            or base == "conftest.py")


class Editor:
    def __init__(self, repo):
        self.repo = os.path.abspath(repo)
        self.repo_real = os.path.realpath(repo)
        self.checkpoints = []  # [(rel, 原文或None)]
        self.applied = []      # [{path, diff}]

    def _abs(self, rel):
        path = os.path.normpath(os.path.join(self.repo, rel))
        if not path.startswith(self.repo + os.sep) and path != self.repo:
            raise EditRejected("路径逃逸仓库范围", path=rel)
        # 符号链接写穿：normpath 前缀查不出仓内 symlink 指向仓外，
        # 须 realpath 复核（新建文件查最近已存在祖先目录）。
        probe = path
        while not os.path.lexists(probe) and probe != self.repo:
            probe = os.path.dirname(probe)
        real = os.path.realpath(probe)
        if real != self.repo_real and \
                not real.startswith(self.repo_real + os.sep):
            raise EditRejected("路径经符号链接逃逸仓库范围", path=rel)
        return path

    def apply_block(self, block):
        rel, search, replace = block["path"], block["search"], block["replace"]
        if is_test_path(rel):
            # 验收标准不许被被测对象改写：改/删/弱化既有测试是假过通道。
            raise EditRejected(
                "禁止改动测试文件（回归验收标准不许改写），"
                "请只改实现代码", path=rel)
        path = self._abs(rel)
        exists = os.path.exists(path)
        original = open(path, encoding="utf-8").read() if exists else None

        if search.strip() == "":
            if exists:
                raise EditRejected("新建文件但文件已存在", path=rel, original=original or "")
            new_text = replace if replace.endswith("\n") else replace + "\n"
        else:
            if not exists:
                raise EditRejected("目标文件不存在", path=rel)
            count = original.count(search)
            if count == 0:
                raise EditRejected("SEARCH原文未匹配", path=rel, original=original)
            if count > 1:
                raise EditRejected(f"SEARCH原文匹配{count}处，不唯一", path=rel, original=original)
            new_text = original.replace(search, replace, 1)

        diff = "".join(difflib.unified_diff(
            (original or "").splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{rel}", tofile=f"b/{rel}"))
        try:
            _guard_syntax(rel, new_text)
        except EditRejected as e:
            e.attempted_diff = diff
            e.original = original or ""
            raise  # 拒绝：不落盘，等于回滚到编辑前状态

        self.checkpoints.append((rel, original))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_text)
        rec = {"path": rel, "diff": diff}
        self.applied.append(rec)
        return rec

    def apply_patch(self, text):
        blocks = parse_patch(text)
        if not blocks:
            raise EditRejected("未解析到任何SEARCH/REPLACE块")
        done = []
        try:
            for block in blocks:
                done.append(self.apply_block(block))
        except EditRejected:
            self.rollback_to(len(self.checkpoints) - len(done))
            raise
        return done

    def rollback_to(self, checkpoint_index):
        """回滚到指定检查点（回滚派核心动作）。"""
        while len(self.checkpoints) > checkpoint_index:
            rel, original = self.checkpoints.pop()
            path = self._abs(rel)
            if original is None:
                if os.path.exists(path):
                    os.remove(path)
            else:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(original)
            if self.applied:
                self.applied.pop()

    def combined_diff(self):
        return "".join(rec["diff"] for rec in self.applied)
