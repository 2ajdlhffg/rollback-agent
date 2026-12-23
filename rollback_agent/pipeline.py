"""固定流水线：地图→计划→基线→检索→编辑(护栏)→回归→收尾。
任何结局都留完整产物（summary/report/patch/ledger/budget）。"""
import hashlib
import json
import os
import shutil
import time

from .budget import BudgetExhausted, BudgetGovernor
from .editor import Editor, EditRejected
from .executor import TestRunner
from .ledger import EvidenceLedger, digest
from .model import (AGENT_TOOLS, ToolCallRejected, content_text,
                    extract_patch_from_reply, parse_tool_calls)
from .planner import make_plan
from .repomapper import RepoMapper
from .gates import (assess_risk, budget_headroom, classify_failure,
                    collect_symbol_index, evaluate_regression,
                    probe_functional, select_candidate, should_expand,
                    static_check)
from .repair import (FingerprintTracker, failure_fingerprint,
                     fingerprint_of_candidate, mask_observation, strategy_for)
from .retriever import Retriever

MAX_REPAIR_ROUNDS = 3  # 上限；实际修复轮由预算策略 strategy_for 下调
MAX_TOOL_TURNS = 4     # 单轮内原生 tool 往返上限（read_file/纠错回传），防死循环烧预算


def _iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


# 消融协议四配置（docs/技术报告骨架.md §5）：开关组合与配置名严格一一对应，
# 组合不在表内记 custom，防把随手组合误报成协议配置。默认全开 = A 完整系统。
_ABLATION_TABLE = {
    ("triggered", True, True): ("A", "完整系统：触发式扩候选+指纹止损+双门"),
    ("off", True, True): ("B", "单次强基线：--candidates off，其余同 A"),
    ("triggered", False, True): ("C", "无指纹止损：--fingerprint-stop off，其余同 A"),
    ("triggered", True, False): ("D", "无双门：--gates off，首个已应用候选直交，其余同 A"),
}


def ablation_config(candidate_mode="triggered", fingerprint_stop=True,
                    gates_enabled=True):
    """本次运行的消融配置（入 summary/report/ledger，评审可对账复现）。"""
    key = (candidate_mode, bool(fingerprint_stop), bool(gates_enabled))
    config, description = _ABLATION_TABLE.get(
        key, ("custom", "非协议组合（开关随手搭配），不得当 A/B/C/D 引用"))
    return {
        "config": config,
        "description": description,
        "candidate_mode": candidate_mode,
        "fingerprint_stop": bool(fingerprint_stop),
        "gates": bool(gates_enabled),
        # D 时双门仍真跑记录、但不参与扩候选/选优/完成判定，
        # 这样事后能对账「双门本会拦下什么」，又不污染消融决策。
        "gates_observational_only": not gates_enabled,
    }


class Pipeline:
    def __init__(self, repo, task_text, out, model, budget=None,
                 candidate_mode="triggered", max_candidates=3,
                 fingerprint_stop=True, gates_enabled=True):
        if candidate_mode not in ("triggered", "off"):
            raise ValueError(f"candidate_mode 须 triggered/off: {candidate_mode}")
        self.candidate_mode = candidate_mode  # triggered|off(单次生成强基线=B)
        # 消融开关（默认全开=A，行为与定版一致）：
        # fingerprint_stop=False 即 C：指纹照记、本应止损记 would_stop，但不真停；
        # gates_enabled=False 即 D：双门照跑观测，但不决定扩候选/选优/完成。
        self.fingerprint_stop = bool(fingerprint_stop)
        self.gates_enabled = bool(gates_enabled)
        self.ablation = ablation_config(candidate_mode, fingerprint_stop,
                                        gates_enabled)
        self.max_candidates = max(1, max_candidates)
        self.candidates = []
        self.expand_decisions = []
        self.repair = {"fingerprints": [], "stop_decisions": [],
                       "would_stop_decisions": [],
                       "policy_history": [], "masked_observations": []}
        self._tracker = FingerprintTracker()
        self.gates = None
        self.failure_class = None
        self.repo = os.path.abspath(repo)
        self.task_text = task_text
        self.out = os.path.abspath(out)
        self.model = model
        self.budget = budget or BudgetGovernor()
        self.work_repo = os.path.join(self.out, "repo")
        self.ledger = None
        self.status = "incomplete"
        self.baseline_failures = []
        self.baseline_result = None
        self.after_failures = []
        self.files_changed = []
        self.notes = []
        # 原生 tool_calls 档：模型声明 supports_tools 才发 tools；
        # 服务端拒绝（parser none/schema 502）后全程降级 JSON 档，不硬重试。
        self._tools_enabled = bool(getattr(model, "supports_tools", False))
        self._tools_disabled_reason = None

    # ---------- 产物 ----------
    def _write_artifacts(self, editor=None):
        os.makedirs(os.path.join(self.out, "logs"), exist_ok=True)
        patch = editor.combined_diff() if editor else ""
        with open(os.path.join(self.out, "changes.patch"), "w", encoding="utf-8") as f:
            f.write(patch)
        summary = {
            "task_id": hashlib.sha256(self.task_text.encode()).hexdigest()[:12],
            "status": self.status,
            "finished_at": _iso(),
            "wall_seconds": round(self.budget.elapsed, 3),
            "model": {"name": getattr(self.model, "name", "unknown"),
                      "tool_call_mode": getattr(self.model, "mode", "unknown"),
                      "mock": getattr(self.model, "name", "") == "mock"},
            "budget": self.budget.snapshot(),
            "tests": {"baseline_failures": self.baseline_failures,
                      "after_failures": self.after_failures,
                      "new_failures": sorted(set(self.after_failures)
                                              - set(self.baseline_failures))},
            "changes": {"files_changed": self.files_changed,
                        "patch_file": "changes.patch"},
            "interventions": 0,
            "ablation": self.ablation,
            "candidate_mode": self.candidate_mode,
            "candidates": self.candidates,
            "expand_decisions": self.expand_decisions,
            "gates": self.gates,
            "failure_class": self.failure_class,
            "repair": self.repair,
            "notes": self.notes,
        }
        with open(os.path.join(self.out, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        with open(os.path.join(self.out, "budget.json"), "w", encoding="utf-8") as f:
            json.dump(self.budget.snapshot(), f, ensure_ascii=False, indent=2)
        report = [
            "# Agent 运行报告（回滚派）", "",
            f"- 状态：{self.status}",
            f"- 消融配置：{self.ablation['config']}（{self.ablation['description']}）",
            f"- 模型：{summary['model']['name']}（{summary['model']['tool_call_mode']}）",
            f"- 改动文件：{', '.join(self.files_changed) or '无'}",
            f"- 基线失败：{self.baseline_failures or '无'}",
            f"- 修改后失败：{self.after_failures or '无'}",
            f"- 新增失败：{summary['tests']['new_failures'] or '无'}",
            f"- 模型调用：{self.budget.model_calls} 次，"
            f"Token 入/出 {self.budget.prompt_tokens}/{self.budget.completion_tokens}"
            f"{'（估算）' if self.budget.tokens_estimated else ''}",
            "", "## 任务说明", "", self.task_text.strip(), "",
            "## 备注", "", "\n".join(f"- {n}" for n in self.notes) or "- 无", "",
            "## 变更 diff", "", "```diff", patch or "（无变更）", "```", "",
        ]
        with open(os.path.join(self.out, "report.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(report))
        return summary

    def _log_test(self, name, result):
        path = os.path.join(self.out, "logs", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(result.get("output", ""))

    # ---------- RepairLoop：指纹止损 / 遮蔽 / 策略 ----------
    def _policy(self, cap):
        pol = strategy_for(budget_headroom(self.budget),
                           self.budget.resource_weight, cap=cap)
        if not self.repair["policy_history"] or \
                self.repair["policy_history"][-1]["tier"] != pol["tier"]:
            self.repair["policy_history"].append(pol)
            self.ledger.emit("budget", {"policy": pol})
        return pol

    def _record_fingerprint(self, fp, where):
        decision = self._tracker.record(fp, where)
        if fp is not None:
            # 消融 C：指纹照常登记计数，本应止损时记 would_stop 供对账
            # 「止损本会省下多少后续调用」，但有效 stop=False 继续跑；
            # 预算上限/重复补丁/轮次上限等其余机制不受影响（隔离变量）。
            decision["would_stop"] = bool(decision["stop"])
            decision["fingerprint_stop_enabled"] = self.fingerprint_stop
            if decision["stop"] and not self.fingerprint_stop:
                decision["stop"] = False
                decision["reason"] += ("；消融C指纹止损已关，不真停，"
                                       "继续修复/扩候选（would_stop 在案）")
                self.repair["would_stop_decisions"].append(decision)
            self.repair["fingerprints"].append(decision)
            self.ledger.emit("error", {"class": "failure_fingerprint",
                                       **decision})
            if decision["stop"]:
                self.repair["stop_decisions"].append(decision)
                self.notes.append(decision["reason"])
        return decision

    def _masked(self, text, limit, where):
        out, stats = mask_observation(text, limit)
        if stats["masked"]:
            self.repair["masked_observations"].append({"where": where, **stats})
            self.ledger.emit("tool", {"observation_masked": where, **stats})
        return out


    # ---------- 原生 tool_calls 档：执行 / ID 配对回传 / 降级 ----------
    def _execute_read_file(self, args):
        rel = str(args.get("path") or "")
        path = os.path.normpath(os.path.join(self.work_repo, rel))
        if path != self.work_repo and \
                not path.startswith(self.work_repo + os.sep):
            return f"错误：路径逃逸仓库范围: {rel}"
        # 符号链接逃逸：normpath 前缀查不出仓内 symlink 指向仓外
        real, repo_real = os.path.realpath(path), os.path.realpath(self.work_repo)
        if real != repo_real and not real.startswith(repo_real + os.sep):
            return f"错误：路径经符号链接逃逸仓库范围: {rel}"
        path = real
        if os.path.isdir(path):
            return "目录内容：\n" + "\n".join(sorted(os.listdir(path))[:100])
        if not os.path.isfile(path):
            return f"错误：文件不存在: {rel}"
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(20001)
        return text[:20000] + ("\n…（已截断）" if len(text) > 20000 else "")

    def _system_prompt(self):
        if self._tools_enabled:
            return ("你是仓库级功能开发智能体。需要看文件时调用 read_file；"
                    "最终必须调用 edit 工具提交 SEARCH/REPLACE 补丁，格式："
                    "<<<<<<< SEARCH <相对路径>\n原文\n=======\n新文\n>>>>>>> REPLACE。"
                    "最小diff，复用仓库风格，新符号须在导出处注册。不要只用文本回答。")
        if self._tools_disabled_reason:
            return ("你是仓库级功能开发智能体。只输出一个 JSON 对象："
                    "{\"patch\": \"<SEARCH/REPLACE 补丁块>\"}，补丁格式："
                    "<<<<<<< SEARCH <相对路径>\n原文\n=======\n新文\n>>>>>>> REPLACE。"
                    "最小diff，复用仓库风格，新符号须在导出处注册。")
        return ("你是仓库级功能开发智能体。只输出 SEARCH/REPLACE 补丁块，"
                "格式：<<<<<<< SEARCH <相对路径>\n原文\n=======\n新文\n>>>>>>> REPLACE。"
                "最小diff，复用仓库风格，新符号须在导出处注册。")

    def _ask_patch(self, user_content, cand_no, round_no):
        """一轮模型往返：原生 tool 多轮 / 截断重试 / 502 降级 JSON。

        返回 (patch_text|None, mode|None)。纯文本无补丁立即返回 None，
        交外层修复轮+指纹逻辑（保持既有语义）；tool 纠错与截断在轮内重试，
        上限 MAX_TOOL_TURNS。BudgetExhausted/ConnectionError 上抛收尾。
        """
        messages = [{"role": "system", "content": self._system_prompt()},
                    {"role": "user", "content": user_content}]
        for turn in range(1, MAX_TOOL_TURNS + 2):
            started = time.monotonic()
            try:
                if self._tools_enabled:
                    reply = self.model.complete(messages, self.budget,
                                                tools=AGENT_TOOLS)
                else:
                    reply = self.model.complete(messages, self.budget)
            except ToolCallRejected as e:
                # parser 未设/schema 502/格式校验：降级第二档 JSON 指令，
                # 历史（含 tool 消息）整段丢弃重开，避免服务端再拒。
                self._tools_enabled = False
                self._tools_disabled_reason = f"{e.code}: {e}"
                if hasattr(self.model, "mode"):
                    self.model.mode = "json"
                self.notes.append(
                    f"原生 tool_calls 被服务端拒绝（{e.code}），降级 JSON 指令档")
                self.ledger.emit("error", {
                    "class": "tools_rejected_downgrade_json",
                    "candidate": cand_no, "round": round_no,
                    "code": e.code, "status": e.status,
                    "action": "retry_without_tools_json_mode"})
                messages = [{"role": "system",
                             "content": self._system_prompt()},
                            {"role": "user", "content": user_content}]
                continue
            if reply.get("sanitize_notes"):
                self.ledger.emit("tool", {
                    "sanitize_notes": reply["sanitize_notes"],
                    "candidate": cand_no, "round": round_no})
            patch_text, mode = extract_patch_from_reply(reply)
            self.ledger.emit("model_call", {
                "candidate": cand_no, "round": round_no, "turn": turn,
                "tool_call_mode": mode,
                "tools_sent": self._tools_enabled,
                "finish_reason": reply.get("finish_reason"),
                "truncated": bool(reply.get("truncated")),
                "seconds": round(time.monotonic() - started, 3),
                "reply_digest": digest(content_text(reply.get("content")))})
            if reply.get("truncated"):
                # 残片绝不执行（哪怕半个补丁能解析）；反馈缩短后重试。
                self.ledger.emit("error", {
                    "class": "budget_truncation", "candidate": cand_no,
                    "round": round_no, "turn": turn,
                    "action": "discard_partial_and_retry"})
                if turn > MAX_TOOL_TURNS:
                    return None, None
                messages.append({"role": "user", "content":
                                 "上一轮输出被截断（finish_reason=length），"
                                 "残缺内容已丢弃。请减少思考、直接提交完整补丁，"
                                 "补丁尽量小。"})
                continue
            calls = reply.get("tool_calls") or []
            if calls and self._tools_enabled:
                parsed, errors = parse_tool_calls(calls)
                edit_calls = [c for c in parsed if c["name"] == "edit"
                              and c["arguments"].get("patch")]
                if edit_calls and not errors:
                    return edit_calls[0]["arguments"]["patch"], "native"
                # 非终结/纠错往返：assistant 原样回传 + 每 call 一条 tool
                # 结果，ID 严格配对（服务端生成前校验，缺一即拒）。
                assistant_msg = {"role": "assistant",
                                 "content": reply.get("content") or "",
                                 "tool_calls": calls}
                # 缺 id / 重复 id 的 call 无法严格配对，不能进历史
                # （进历史会在下一轮发送前自检打成 env_error）；
                # 整批改用户反馈纠错重试。
                call_ids = [c.get("id") for c in calls]
                dup_ids = sorted({i for i in call_ids
                                  if i and call_ids.count(i) > 1})
                if any(e["id"] is None for e in errors) or dup_ids:
                    messages.append({"role": "user", "content":
                                     "上一轮 tool call 缺 id 或 id 重复"
                                     f"（{dup_ids}）已整批丢弃，"
                                     "请重新调用 edit 提交补丁，"
                                     "每个 tool call 用唯一 id。"})
                    if turn > MAX_TOOL_TURNS:
                        return None, None
                    continue
                messages.append(assistant_msg)
                by_id = {c["id"]: c for c in parsed}
                err_by_id = {e["id"]: e for e in errors}
                for call in calls:
                    cid = call.get("id")
                    if cid in err_by_id:
                        result = "错误：" + err_by_id[cid]["error"] + \
                            "。请修正后重新调用可用工具（read_file/edit）。"
                        ok = False
                    elif by_id[cid]["name"] == "read_file":
                        result = self._execute_read_file(
                            by_id[cid]["arguments"])
                        ok = not result.startswith("错误：")
                    elif by_id[cid]["name"] == "edit":
                        result = "错误：edit 缺 patch 参数，请重新提交完整补丁。"
                        ok = False
                    else:
                        result = "错误：不支持的工具。"
                        ok = False
                    messages.append({"role": "tool", "tool_call_id": cid,
                                     "content": result})
                    self.ledger.emit("tool", {
                        "candidate": cand_no, "round": round_no,
                        "tool": (call.get("function") or {}).get("name"),
                        "tool_call_id": cid, "ok": ok})
                if turn > MAX_TOOL_TURNS:
                    return None, None
                continue
            if patch_text:
                return patch_text, mode
            return None, None  # 纯文本无补丁：外层修复轮处理
        return None, None

    # ---------- 主流程 ----------
    def run(self):
        editor = None
        try:
            os.makedirs(self.out, exist_ok=True)
            self.ledger = EvidenceLedger(
                os.path.join(self.out, "ledger.jsonl"))
            # 工作副本：不污染原仓库，产出 repo/ 与 patch 并存
            if os.path.exists(self.work_repo):
                shutil.rmtree(self.work_repo)
            shutil.copytree(self.repo, self.work_repo,
                            ignore=shutil.ignore_patterns(".git", "__pycache__"))

            baseline_index = collect_symbol_index(self.work_repo)
            mapper = RepoMapper(self.work_repo).scan()
            repo_map = mapper.render_map()
            plan = make_plan(self.task_text)
            self.ledger.emit("plan", {"contract": plan["contract"],
                                      "steps": [s["step"] for s in plan["steps"]],
                                      "repo_files": len(mapper.files),
                                      "ablation": self.ablation,
                                      "map_digest": digest(repo_map)})

            runner = TestRunner(self.work_repo, mapper.test_entry(),
                                env_extra=mapper.test_env())
            baseline = runner.run_tests(
                timeout=min(600, self.budget.remaining_seconds()))
            self.baseline_result = baseline
            self.baseline_failures = baseline["failures"]
            self._log_test("tests-baseline.txt", baseline)
            self.ledger.emit("test", {"stage": "baseline", "ran": baseline["ran"],
                                      "exit_code": baseline["exit_code"],
                                      "test_count": baseline.get("test_count"),
                                      "failures": self.baseline_failures})

            retriever = Retriever(self.work_repo, mapper)
            found = retriever.search(plan["keywords"])
            self.ledger.emit("retrieve", {"keywords": plan["keywords"],
                                          "hits": found["hits"][:20],
                                          "truncated": found["truncated"]})
            context = repo_map
            seen_files = []
            for hit in found["hits"]:
                if hit["file"] not in seen_files and len(seen_files) < 5:
                    seen_files.append(hit["file"])
                    win = retriever.read_window(hit["file"], hit["line"])
                    context += f"\n\n--- {win['file']} L{win['start']}-{win['end']} ---\n{win['text']}"

            editor = Editor(self.work_repo)
            risk = assess_risk(self.task_text, plan["contract"], found["hits"])
            cap = 1 if self.candidate_mode == "off" else self.max_candidates
            feedback = ""
            seen_digests = set()
            self._patch_texts = {}
            for cand_no in range(1, cap + 1):
                patch_text = None
                policy = self._policy(cap)
                repair_rounds = min(MAX_REPAIR_ROUNDS, policy["repair_rounds"]) \
                    if cand_no > 1 or self.candidates else MAX_REPAIR_ROUNDS
                for round_no in range(1, repair_rounds + 1):
                    patch_text, mode = self._ask_patch(
                        f"任务说明：\n{self.task_text}\n\n{context}\n{feedback}",
                        cand_no, round_no)
                    if mode and hasattr(self.model, "mode"):
                        self.model.mode = mode  # summary 记实际档位，不记声明档位
                    if patch_text:
                        break
                    self.ledger.emit("error", {"class": "model_format",
                                               "candidate": cand_no,
                                               "round": round_no,
                                               "action": "retry_with_feedback"})
                    fp_decision = self._record_fingerprint(
                        failure_fingerprint("model_format"),
                        f"candidate{cand_no}/round{round_no}")
                    if fp_decision["stop"]:
                        break  # 同格式失败重复：停修，不再烧修复轮
                    feedback = ("\n上一轮未提交补丁：请调用 edit 工具提交 SEARCH/REPLACE 补丁，"
                                "不要只用文本回答。" if self._tools_enabled else
                                "\n上一轮未输出可解析补丁，请严格按 SEARCH/REPLACE 格式输出。")
                if not patch_text:
                    break
                pdigest = digest(patch_text)
                if pdigest in seen_digests:
                    self.ledger.emit("error", {"class": "duplicate_candidate",
                                               "candidate": cand_no,
                                               "action": "stop_expanding"})
                    self.notes.append(f"候选#{cand_no}与已有候选重复，停止扩候选")
                    break
                seen_digests.add(pdigest)
                self._patch_texts[pdigest] = patch_text
                checkpoint = len(editor.checkpoints)
                rec = {"index": cand_no, "patch_digest": pdigest,
                       "applied": False, "files_changed": [], "diff_lines": 0}
                try:
                    done = editor.apply_patch(patch_text)
                    rec["applied"] = True
                    rec["files_changed"] = [r["path"] for r in done]
                    rec["diff_lines"] = sum(r["diff"].count("\n") for r in done)
                    for r in done:
                        self.ledger.emit("edit", {"candidate": cand_no,
                                                  "path": r["path"],
                                                  "diff_digest": digest(r["diff"]),
                                                  "rolled_back": False})
                except EditRejected as e:
                    self.ledger.emit("error", {"class": "edit_rejected",
                                               "candidate": cand_no,
                                               "reason": e.reason,
                                               "action": "rollback_and_retry"})
                    policy = self._policy(cap)
                    feedback = "\n" + self._masked(
                        e.feedback(), policy["observation_limit_chars"],
                        f"edit_rejected/candidate{cand_no}")
                    rec["reject_reason"] = e.reason
                    rec["functional_gate"] = {"passed": False, "sufficient": False}
                    rec["regression_gate"] = {"passed": False, "new_failures": []}
                    rec["static_check"] = {"ok": False, "errors": [e.reason]}
                    self.candidates.append(rec)
                    fp_decision = self._record_fingerprint(
                        failure_fingerprint("edit_rejected", detail=e.reason,
                                            missing=[e.path] if e.path else []),
                        f"candidate{cand_no}")
                    rec["fingerprint"] = fp_decision["fingerprint"]
                    if fp_decision["stop"]:
                        break  # 同拒绝指纹重复：停扩
                    if cand_no >= cap or not policy["allow_expand"]:
                        if cand_no < cap:
                            self.notes.append(
                                f"预算策略{policy['tier']}档：{policy['reason']}")
                        break
                    continue
                # 双门评估：功能门（验收证据）+ 回归门（既有测试无新增失败）。
                # 消融 D 时照跑但仅观测：不决定扩候选/选优/完成，事后对账拦截价值。
                rec["gates_observational_only"] = not self.gates_enabled
                rec["static_check"] = static_check(self.work_repo,
                                                   rec["files_changed"])
                rec["functional_gate"] = probe_functional(
                    self.work_repo, plan["contract"]["identifiers"],
                    rec["files_changed"],
                    signatures=plan["contract"].get("signatures"),
                    baseline_index=baseline_index,
                    timeout=min(60, self.budget.remaining_seconds()))
                after = runner.run_tests(
                    timeout=min(600, self.budget.remaining_seconds()))
                rec["regression_gate"] = evaluate_regression(
                    baseline, after, changed_files=rec["files_changed"])
                new_failures = rec["regression_gate"]["new_failures"]
                rec["budget"] = self.budget.snapshot()
                self.candidates.append(rec)
                self.ledger.emit("test", {
                    "stage": "candidate_gates", "candidate": cand_no,
                    "gates_observational_only": not self.gates_enabled,
                    "functional_passed": rec["functional_gate"]["passed"],
                    "regression_passed": rec["regression_gate"]["passed"],
                    "new_failures": new_failures})
                # 回滚候选，选优后统一应用胜者（证据与产物一致）
                editor.rollback_to(checkpoint)
                self.ledger.emit("edit", {"candidate": cand_no,
                                          "rolled_back": True,
                                          "action": "candidate_evaluated"})
                fp_decision = self._record_fingerprint(
                    fingerprint_of_candidate(rec), f"candidate{cand_no}")
                if fp_decision.get("fingerprint"):
                    rec["fingerprint"] = fp_decision["fingerprint"]
                if not self.gates_enabled:
                    # 消融 D：首个已应用候选直交，不扩候选、不等更好候选。
                    # 被编辑护栏拒绝的尝试不算直交对象（护栏是独立机制），
                    # 仍可重试；一旦有候选成功应用即在此收尾交付。
                    decision = {
                        "expand": False, "triggers": [],
                        "gates_enabled": False,
                        "already": cand_no, "cap": cap,
                        "reason": ("消融D双门已关：首个已应用候选直交，"
                                   "不按双门信号扩候选")}
                    self.expand_decisions.append(decision)
                    self.ledger.emit("budget", {"expand_decision": decision})
                    break
                if cand_no >= cap:
                    break
                policy = self._policy(cap)
                decision = should_expand(
                    risk, rec, budget_headroom(self.budget),
                    already=cand_no,
                    cap=min(cap, policy["candidate_cap"]) if cand_no > 1 else cap,
                    threshold=policy["expand_threshold"])
                decision["policy_tier"] = policy["tier"]
                if fp_decision["stop"]:
                    decision["expand"] = False
                    decision["reason"] = fp_decision["reason"] + "（指纹止损优先于扩候选触发）"
                elif not policy["allow_expand"] and decision["expand"]:
                    decision["expand"] = False
                    decision["reason"] = policy["reason"]
                self.expand_decisions.append(decision)
                self.ledger.emit("budget", {"expand_decision": decision})
                if not decision["expand"]:
                    break
                evidence = self._masked(
                    after.get("output", ""), policy["observation_limit_chars"],
                    f"candidate{cand_no}_tests")
                feedback = (f"\n上一候选双门：功能={rec['functional_gate']['passed']}"
                            f" 回归={rec['regression_gate']['passed']}"
                            f" 新增失败={new_failures}。"
                            f"\n测试证据（遮蔽后保留失败行）：\n{evidence}\n"
                            "请给出一个不同的实现方案补丁，不要重复同一失败模式。")
            best, select_reason = select_candidate(
                self.candidates, use_gates=self.gates_enabled)
            self.notes.append(select_reason)
            if best is not None:
                # 重新应用胜者补丁（按 digest 找回原文需保存：见 patch_texts）
                editor.apply_patch(self._patch_texts[best["patch_digest"]])
                self.files_changed = best["files_changed"]
                # P0-3：重应用后真跑一次测试，tests-after.txt 落真实输出，
                # 并与候选评估结果比对入账；不一致则证据链断裂，降级。
                final = runner.run_tests(
                    timeout=min(600, self.budget.remaining_seconds()))
                self._log_test("tests-after.txt", final)
                final_gate = evaluate_regression(
                    baseline, final, changed_files=best["files_changed"])
                consistent = (
                    final_gate["after_failures"]
                    == best["regression_gate"]["after_failures"]
                    and final_gate["after_exit_code"]
                    == best["regression_gate"].get("after_exit_code")
                    and final_gate["after_test_count"]
                    == best["regression_gate"].get("after_test_count"))
                self.after_failures = final_gate["after_failures"]
                self.gates = {"functional": best["functional_gate"],
                              "regression": best["regression_gate"],
                              "static": best["static_check"],
                              "observational_only": not self.gates_enabled,
                              "selected_candidate": best["index"],
                              "selection_reason": select_reason,
                              "final_recheck": {
                                  "consistent_with_candidate": consistent,
                                  "regression": final_gate}}
                self.ledger.emit("test", {
                    "stage": "final_recheck", "ran": final["ran"],
                    "exit_code": final["exit_code"],
                    "test_count": final.get("test_count"),
                    "failures": self.after_failures,
                    "consistent_with_candidate": consistent})
                if not consistent:
                    self.notes.append(
                        "胜者重应用后复核与候选评估不一致，证据链断裂"
                        + ("，降级 incomplete" if self.gates_enabled
                           else "（消融D双门关，仅记录不降级）"))
                over = self.budget.over_limit()
                if over:
                    # 完成前预算复检：事后超支（usage 报大数/慢滴超时）
                    # 不许 completed，降级 budget_exhausted 交部分成果。
                    # 消融 D 也不例外（预算是独立机制，非双门变量）。
                    self.status = "budget_exhausted"
                    self.notes.append(
                        "完成前预算复检超限，降级 budget_exhausted："
                        + "；".join(over))
                    self.ledger.emit("budget", {
                        "over_limit": over, **self.budget.snapshot()})
                elif not self.gates_enabled:
                    # 消融 D：完成判定也不走双门——首候选直交即 completed，
                    # 这正是要量测的假过通道；summary/report 已标注配置 D
                    # 与 gates.observational_only，不得当 A 的 completed 引用。
                    # 观测到的门失败如实记 notes，证明双门本会拦截什么。
                    self.status = "completed"
                    self.notes.append(
                        "消融D：首候选未经双门判定直交，completed 仅表示"
                        "已交付，不表示功能/回归验收通过")
                    if not best["functional_gate"]["passed"]:
                        self.notes.append(
                            "双门观测（未拦截）功能门未过："
                            + best["functional_gate"].get("reason", ""))
                    if not best["regression_gate"]["passed"] \
                            or not final_gate["passed"]:
                        self.notes.append(
                            "双门观测（未拦截）回归门未过："
                            + (best["regression_gate"].get("reason", "")
                               or final_gate.get("reason", "")))
                elif (best["functional_gate"]["passed"]
                        and best["regression_gate"]["passed"]
                        and final_gate["passed"] and consistent):
                    self.status = "completed"
                else:
                    self.status = "incomplete"
                    if not best["functional_gate"]["passed"]:
                        self.notes.append("功能门未过："
                                          + best["functional_gate"].get("reason", ""))
                    if not best["regression_gate"]["passed"]:
                        self.notes.append(
                            "回归门未过：" + best["regression_gate"].get("reason", ""))
                    elif not final_gate["passed"]:
                        self.notes.append(
                            "最终复核回归门未过：" + final_gate.get("reason", ""))
            else:
                self.status = "incomplete"
                self.notes.append("无可用候选补丁")
                self._log_test("tests-after.txt", {
                    "output": "无可用候选补丁，未应用任何变更，"
                              "修改后测试未运行（基线见 tests-baseline.txt）\n"})
            if self.status == "incomplete" and self.budget.over_limit():
                self.status = "budget_exhausted"
                self.notes.append(
                    "完成前预算复检超限，降级 budget_exhausted："
                    + "；".join(self.budget.over_limit()))
            self.failure_class = classify_failure(self.status, self.candidates)
            self.ledger.emit("budget", self.budget.snapshot())
        except BudgetExhausted as e:
            self.status = "budget_exhausted"
            self.failure_class = "budget_exhausted"
            self.notes.append(str(e))
            if self.ledger:
                self.ledger.emit("budget", {**self.budget.snapshot(), "decision": "收尾交部分成果"})
        except ConnectionError as e:
            self.status = "env_error"
            self.failure_class = "environment"
            self.notes.append(str(e))
            if self.ledger:
                self.ledger.emit("error", {"class": "environment", "reason": str(e)})
        except Exception as e:  # P0-6：未知异常兜底，退出码收敛约定表
            self.status = "env_error"
            self.failure_class = "environment"
            self.notes.append(f"未预期异常 {type(e).__name__}: {e}")
            try:
                if self.ledger:
                    self.ledger.emit("error", {"class": "unexpected",
                                               "exception": type(e).__name__,
                                               "reason": str(e)[:2000]})
            except Exception:
                pass
        finally:
            try:
                summary = self._write_artifacts(editor)
            except Exception as e:
                # 产物写失败也要留最小 summary，CLI 据此退出码 5
                summary = {"status": "env_error",
                           "failure_class": "environment",
                           "ablation": self.ablation,
                           "notes": self.notes + [f"产物写入失败 {type(e).__name__}: {e}"],
                           "changes": {"files_changed": self.files_changed},
                           "tests": {"new_failures": []}}
                try:
                    os.makedirs(self.out, exist_ok=True)
                    with open(os.path.join(self.out, "summary.json"), "w",
                              encoding="utf-8") as f:
                        json.dump(summary, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
            if self.ledger:
                self.ledger.close()
        return summary
