"""Retriever: 按关键词定向取文件片段，带行号，搜索限额（实证：超50条不返回）。"""
import os
import re

MAX_HITS = 50
WINDOW = 40  # 窗口行数：100 行×5 文件曾把 prompt 顶到 1.2 万，40×3 足够定位
_CODE_EXT = (".py", ".pyi", ".js", ".ts", ".c", ".cpp", ".go", ".java", ".rs")


class Retriever:
    def __init__(self, repo, mapper):
        self.repo = os.path.abspath(repo)
        self.mapper = mapper

    def search(self, keywords, pinned=()):
        """返回 [{file, line, text, score}]，按相关性排序。

        相关性：钉住文件 > 定义行（def/class 关键词）> 词边界命中
        > 子串命中；导入行/注释降权。旧版按文件名+行号排，real1
        前几名全是 import 行、real3 是 max_years_between_matches
        这类子串噪声，真正的 def derangements/match 被埋掉。
        钉住文件零命中（新符号尚未存在，如 human_readable_list）
        时补一条锚点命中，保证落点文件进上下文。
        """
        kws = [k for k in (keywords or ()) if k]
        pats = [(k, re.compile(re.escape(k)),
                 re.compile(r"\b" + re.escape(k) + r"\b")) for k in kws]
        pinned = set(pinned or ())
        hits = []
        for rel in self.mapper.files:
            rel = rel.replace(os.sep, "/")
            path = os.path.join(self.repo, rel)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except OSError:
                continue
            for i, line in enumerate(lines, 1):
                matched = [(k, bool(w.search(line)))
                           for k, p, w in pats if p.search(line)]
                if not matched:
                    continue
                stripped = line.strip()
                score = 0
                if rel in pinned:
                    score += 100
                for k, word in matched:
                    score += 10 if word else 3
                    if re.match(rf"(async\s+)?(def|class)\s+{re.escape(k)}\b",
                                stripped):
                        score += 50
                    elif re.match(rf"(async\s+)?(def|class)\s+\w*{re.escape(k)}\w*\b",
                                  stripped):
                        score += 40  # def __missing__ 对关键词 missing
                if "__all__" in stripped:
                    score += 15
                if stripped.startswith(("import ", "from ")):
                    score -= 8
                if stripped.startswith("#"):
                    score -= 3
                if "test" not in rel.lower():
                    score += 5
                if os.path.splitext(rel)[1].lower() in _CODE_EXT:
                    score += 5
                if os.path.basename(rel) == "__init__.py":
                    score += 2
                hits.append({"file": rel, "line": i,
                             "text": stripped[:200], "score": score})
        for rel in pinned:
            if not any(h["file"] == rel for h in hits):
                hits.append({"file": rel, "line": 1, "score": 100,
                             "text": "[钉住锚点文件：任务落点，新符号待新增]"})
        truncated = len(hits) > MAX_HITS
        hits.sort(key=lambda h: (-h["score"], h["file"], h["line"]))
        return {"hits": hits[:MAX_HITS], "truncated": truncated,
                "hint": "命中超限已按相关优先截断" if truncated else ""}

    def read_window(self, rel, center_line=1, window=WINDOW):
        path = os.path.join(self.repo, rel)
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        start = max(1, center_line - window // 2)
        end = min(len(lines), start + window - 1)
        body = "\n".join(f"{i}: {lines[i-1]}" for i in range(start, end + 1))
        return {"file": rel, "start": start, "end": end, "text": body}
