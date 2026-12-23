"""Retriever: 按关键词定向取文件片段，带行号，搜索限额（实证：超50条不返回）。"""
import os
import re

MAX_HITS = 50
WINDOW = 100  # 文件查看窗口行数（SWE-agent 消融最优量级）


class Retriever:
    def __init__(self, repo, mapper):
        self.repo = os.path.abspath(repo)
        self.mapper = mapper

    def search(self, keywords):
        """返回 [{file, line, text}]，超限返回 truncated 标记要求缩小查询。"""
        pats = [re.compile(re.escape(k)) for k in keywords if k]
        hits = []
        for rel in self.mapper.files:
            path = os.path.join(self.repo, rel)
            try:
                lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
            except OSError:
                continue
            for i, line in enumerate(lines, 1):
                if any(p.search(line) for p in pats):
                    hits.append({"file": rel, "line": i, "text": line.strip()[:200]})
                    if len(hits) > MAX_HITS:
                        return {"hits": [], "truncated": True,
                                "hint": f"命中超过{MAX_HITS}条，请缩小查询词"}
        return {"hits": hits, "truncated": False}

    def read_window(self, rel, center_line=1, window=WINDOW):
        path = os.path.join(self.repo, rel)
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
        start = max(1, center_line - window // 2)
        end = min(len(lines), start + window - 1)
        body = "\n".join(f"{i}: {lines[i-1]}" for i in range(start, end + 1))
        return {"file": rel, "start": start, "end": end, "text": body}
