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
# 整文件块（模型给 content/整文件代码时）：覆盖或新建，仍过语法/测试文件护栏
_WHOLE = re.compile(
    r"<{7}\s*WHOLE_FILE\s+(?P<path>\S+)\s*\n(?P<replace>.*?)\n?>{7}\s*REPLACE",
    re.S)
# 宽松标记：符号数不足/路径在下一行/SEARCH: 写法（弱模型常见）
_LOOSE = re.compile(
    r"<{3,7}\s*SEARCH[:\s]*\n?\s*(?P<path>[\w./\-]+)\s*\n"
    r"(?P<search>.*?)\n?={3,7}\s*\n(?P<replace>.*?)\n?>{3,7}\s*REPLACE",
    re.S)
# 路径行 + markdown 代码围栏 = 整文件
_FENCED_FILE = re.compile(
    r"(?:^|\n)\s*(?:文件[:：]?\s*)?`?(?P<path>[\w./\-]+\.[A-Za-z0-9]+)`?\s*[:：]?\s*\n"
    r"```[^\n]*\n(?P<replace>.*?)```", re.S)


class EditRejected(Exception):
    """护栏拒绝：携带错误+真实原文片段+尝试diff，供喂回模型修复重试。

    snippet 是文件里与 SEARCH 最接近的真实原文（带行号），放反馈最前面，
    避免观察遮蔽截断时先丢关键证据；模型应逐字复制 snippet 作新 SEARCH。
    """

    def __init__(self, reason, path="", attempted_diff="", original="",
                 snippet=""):
        super().__init__(reason)
        self.reason = reason
        self.path = path
        self.attempted_diff = attempted_diff
        self.original = original
        self.snippet = snippet

    def feedback(self):
        parts = [f"编辑被拒绝：{self.reason}", f"文件：{self.path}"]
        if self.snippet:
            parts.append("文件真实原文片段（把其中连续行逐字复制为新的 "
                         "search，缩进不要改）：\n" + self.snippet)
        if self.attempted_diff:
            parts.append(f"尝试的diff：\n{self.attempted_diff}")
        elif self.original and not self.snippet:
            parts.append(f"原代码：\n{self.original}")
        parts.append("请立即重新调用 edit 填满 path/search/replace，"
                     "不要只用文本回答。")
        return "\n".join(parts)


def _norm_line(line):
    """空白归一：去首尾空白、内部连续空白压成单空格（tab/多空格容错）。"""
    s = re.sub(r"\s+", " ", line.strip())
    return re.sub(r"\s*([=+\-*/%(),:\[\]{}<>])\s*", r"\1", s)


def _indent_of(line):
    return len(line) - len(line.lstrip(" \t"))


def _reindent(text, file_prefix, search_prefix):
    """replace 按 search 与文件真实缩进前缀平移（保留 tab/空格风格）。"""
    if file_prefix == search_prefix:
        return text
    out = []
    for line in text.split("\n"):
        if not line.strip():
            out.append(line)
        elif search_prefix and line.startswith(search_prefix):
            out.append(file_prefix + line[len(search_prefix):])
        elif not search_prefix:
            out.append(file_prefix + line)
        else:
            out.append(file_prefix + line.lstrip(" \t"))
    return "\n".join(out)


def _line_offsets(text):
    lines = text.splitlines(keepends=True)
    offsets, pos = [], 0
    for line in lines:
        offsets.append(pos)
        pos += len(line)
    return lines, offsets


def _snippet_around(original, search, context=6):
    """与 SEARCH 首行最相似的真实行附近片段，带行号。"""
    lines = original.splitlines()
    if not lines:
        return ""
    probe = next((ln.strip() for ln in search.splitlines() if ln.strip()), "")
    best_i, best_r = 0, -1.0
    for i, line in enumerate(lines):
        r = difflib.SequenceMatcher(None, probe, line.strip()).ratio()
        if r > best_r:
            best_i, best_r = i, r
    span = max(context, len([ln for ln in search.splitlines() if ln.strip()]))
    lo, hi = max(0, best_i - 2), min(len(lines), best_i + span + 2)
    return "\n".join(f"L{i + 1}: {lines[i]}" for i in range(lo, hi))


def find_search(original, search):
    """四级定位 SEARCH：精确 -> 空白/缩进归一 -> 首尾锚点行 -> None。

    返回 (start, end, mode, (文件缩进前缀, search缩进前缀)) 字符区间；多处匹配返回
    ("ambiguous", count)。归一匹配忽略空行与缩进差异，唯一才接受。
    """
    count = original.count(search)
    if count == 1:
        i = original.index(search)
        return i, i + len(search), "exact", ("", "")
    if count > 1:
        return "ambiguous", count

    lines, offsets = _line_offsets(original)
    # 文件非空行索引：(行号, 归一文本)
    file_nb = [(i, _norm_line(ln)) for i, ln in enumerate(lines) if ln.strip()]
    search_nb = [ln for ln in search.splitlines() if ln.strip()]
    if not search_nb:
        return None
    want = [_norm_line(ln) for ln in search_nb]
    search_prefix = search_nb[0][:_indent_of(search_nb[0])]

    def span_of(first_idx, last_idx, mode):
        start = offsets[first_idx]
        end = offsets[last_idx] + len(lines[last_idx])
        # 区间末尾换行不吃掉，replace 也不带尾换行时保持原换行
        if end > start and original[end - 1] == "\n":
            end -= 1
        file_prefix = lines[first_idx][:_indent_of(lines[first_idx])]
        return start, end, mode, (file_prefix, search_prefix)

    # 二级：归一序列窗口匹配（缩进/tab/多空格/空行差异全容忍）
    hits = []
    for j in range(len(file_nb) - len(want) + 1):
        if [t for _, t in file_nb[j:j + len(want)]] == want:
            hits.append((file_nb[j][0], file_nb[j + len(want) - 1][0]))
    if len(hits) == 1:
        return span_of(hits[0][0], hits[0][1], "fuzzy_whitespace")
    if len(hits) > 1:
        return "ambiguous", len(hits)

    # 三级：首尾锚点行定位（中间行被模型记错/改写时靠两端夹住真实区间）
    if len(want) >= 2:
        firsts = [i for i, t in file_nb if t == want[0]]
        lasts = [i for i, t in file_nb if t == want[-1]]
        max_span = len(want) + 30
        pairs = [(a, b) for a in firsts for b in lasts
                 if a < b <= a + max_span]
        # 嵌套同锚点取最紧一对（同起点取最小终点、同终点取最大起点）
        pairs = [p for p in pairs
                 if not any(q != p and q[0] >= p[0] and q[1] <= p[1]
                            for q in pairs)]
        if len(pairs) == 1:
            return span_of(pairs[0][0], pairs[0][1], "anchor")
        if len(pairs) > 1:
            return "ambiguous", len(pairs)
    return None


def _looks_like_whole_file(rel, original, replace):
    """replace 是否像完整文件（整文件兜底门槛，防片段误吞全文件）。"""
    if not replace.strip() or len(replace) < 0.5 * max(len(original), 1):
        return False
    if rel.endswith(".py"):
        try:
            tree = ast.parse(replace)
            orig_tree = ast.parse(original)
        except SyntaxError:
            return False
        names = {n.name for n in tree.body
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef))}
        orig_names = {n.name for n in orig_tree.body
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                        ast.ClassDef))}
        # 原有顶层定义须大体保留（新增目标函数时 names 多一个，允许）
        return bool(names) and orig_names <= names | set()
    return len(replace.splitlines()) >= 0.6 * len(original.splitlines())


def _clean_path(path):
    path = (path or "").strip().strip("`'\"")
    for prefix in ("a/", "b/", "./"):
        if path.startswith(prefix):
            path = path[len(prefix):]
    return path


def _parse_unified_diff(text):
    """unified diff -> SEARCH/REPLACE 块（上下文+删除行=search，上下文+新增行=replace）。"""
    blocks, path, search, replace, in_hunk = [], None, [], [], False

    def flush():
        if path and (search or replace):
            blocks.append({"path": path, "search": "\n".join(search),
                           "replace": "\n".join(replace)})

    for line in (text or "").splitlines():
        if line.startswith("+++ "):
            flush()
            search, replace, in_hunk = [], [], False
            target = line[4:].strip().split("\t")[0]
            path = None if target == "/dev/null" else _clean_path(target)
        elif line.startswith("--- "):
            if path is None:
                target = line[4:].strip().split("\t")[0]
                if target != "/dev/null":
                    path = _clean_path(target)
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in (" ", "-", "+"):
            if line[0] in (" ", "-"):
                search.append(line[1:])
            if line[0] in (" ", "+"):
                replace.append(line[1:])
        elif line.startswith("diff --git"):
            flush()
            search, replace, in_hunk, path = [], [], False, None
    flush()
    return blocks


def parse_patch(text):
    """容错解析：严格块 / 整文件块 / 宽松标记 / unified diff / 路径+围栏整文件。

    markdown 围栏包裹的严格块由 finditer 天然穿透。返回块列表，
    整文件块带 whole=True、search=""。
    """
    text = text or ""
    blocks = [{"path": _clean_path(m.group("path")),
               "search": m.group("search"), "replace": m.group("replace")}
              for m in _BLOCK.finditer(text)]
    blocks += [{"path": _clean_path(m.group("path")), "search": "",
                "replace": m.group("replace"), "whole": True}
               for m in _WHOLE.finditer(text)]
    if blocks:
        return blocks
    blocks = [{"path": _clean_path(m.group("path")),
               "search": m.group("search"), "replace": m.group("replace")}
              for m in _LOOSE.finditer(text)]
    if blocks:
        return blocks
    blocks = _parse_unified_diff(text)
    if blocks:
        return blocks
    return [{"path": _clean_path(m.group("path")), "search": "",
             "replace": m.group("replace"), "whole": True}
            for m in _FENCED_FILE.finditer(text)]


def blocks_to_patch(blocks):
    """块列表 -> 规范补丁文本（落盘/重放/账本统一格式）。"""
    out = []
    for b in blocks or []:
        if b.get("whole"):
            out.append(f"<<<<<<< WHOLE_FILE {b['path']}\n{b['replace']}\n"
                       ">>>>>>> REPLACE")
        else:
            out.append(f"<<<<<<< SEARCH {b['path']}\n{b['search']}\n=======\n"
                       f"{b['replace']}\n>>>>>>> REPLACE")
    return "\n".join(out)


def normalize_patch_text(text, path_hint=None):
    """任意模型补丁文本 -> 规范补丁文本；无可解析块返回 None。

    path_hint 时纯代码文本（无标记）按整文件处理。
    """
    blocks = parse_patch(text)
    if blocks:
        return blocks_to_patch(blocks)
    if path_hint and (text or "").strip():
        code = re.sub(r"^```[^\n]*\n|```\s*$", "", text.strip(), flags=re.S)
        return blocks_to_patch([{"path": _clean_path(path_hint), "search": "",
                                 "replace": code, "whole": True}])
    return None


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

        # 恒等编辑判无效（real4 12-24：SEARCH 匹配 2 处被拒后模型
        # 交 SEARCH=REPLACE 原样交回，diff 0 行却被当候选送双门，
        # 白烧一轮）。编辑层直接拒绝并反馈重试，不进双门。
        if exists and search.strip() \
                and search.rstrip("\n") == replace.rstrip("\n"):
            raise EditRejected(
                "恒等编辑无效：replace 与 search 完全相同，文件不会有"
                "任何变化（空补丁）。请给出真正改变实现行为的 replace，"
                "不要把原文原样交回", path=rel, original=original,
                snippet=_snippet_around(original, search))

        match_mode = "whole" if block.get("whole") else "new_file"
        if block.get("whole"):
            if not replace.strip():
                raise EditRejected("整文件内容为空", path=rel,
                                   original=original or "")
            new_text = replace if replace.endswith("\n") else replace + "\n"
        elif search.strip() == "":
            if exists:
                raise EditRejected("新建文件但文件已存在", path=rel,
                                   original=original or "",
                                   snippet=_snippet_around(original, replace))
            if not replace.strip():
                raise EditRejected(
                    "空补丁：新建文件内容为空。请填入完整文件内容，"
                    "或改用 SEARCH/REPLACE 修改已有文件", path=rel)
            new_text = replace if replace.endswith("\n") else replace + "\n"
        else:
            if not exists:
                raise EditRejected("目标文件不存在", path=rel)
            found = find_search(original, search)
            if found is None:
                # 四级兜底：replace 本身是完整文件则整文件替换
                # （回归门随后把关，片段误吞由完整性门槛先拦）
                if _looks_like_whole_file(rel, original, replace):
                    match_mode = "whole_fallback"
                    new_text = replace if replace.endswith("\n") \
                        else replace + "\n"
                else:
                    raise EditRejected(
                        "SEARCH原文未匹配（精确/空白归一/锚点均未命中）",
                        path=rel, original=original,
                        snippet=_snippet_around(original, search))
            elif found[0] == "ambiguous":
                raise EditRejected(
                    f"SEARCH原文匹配{found[1]}处，不唯一，请扩大search上下文",
                    path=rel, original=original,
                    snippet=_snippet_around(original, search))
            else:
                start, end, match_mode, prefixes = found
                new_text = (original[:start]
                            + _reindent(replace.rstrip("\n"), *prefixes)
                            + original[end:])

        diff = "".join(difflib.unified_diff(
            (original or "").splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{rel}", tofile=f"b/{rel}"))
        if exists and not diff:
            # 整文件原样交回 / fuzzy 落点后与原文一致：同恒等编辑，
            # 编辑层拒绝反馈重试，不送双门空转。
            raise EditRejected(
                "空补丁：编辑后文件与原文完全相同，无任何变化。"
                "请给出真正改变实现行为的修改，不要原样交回原文",
                path=rel, original=original,
                snippet=_snippet_around(original, search or replace))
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
        rec = {"path": rel, "diff": diff, "match_mode": match_mode}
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
