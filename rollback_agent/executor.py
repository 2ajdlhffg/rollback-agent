"""Executor/TestRunner: 命令执行（超时/截断/危险拦截）+ 基线测试失败集。"""
import os
import re
import subprocess
import time

DANGEROUS = re.compile(r"(rm\s+-rf\s+/|mkfs|dd\s+if=|:\(\)\s*\{|shutdown|reboot)")
MAX_OUTPUT = 20_000


def truncate(text, limit=MAX_OUTPUT):
    """长输出遮蔽：保留头部+证据行+尾部收尾行（repair.mask_observation），
    不再头尾对半砍——失败行常在中段，对半砍会丢收尾证据。"""
    from .repair import mask_observation
    out, stats = mask_observation(text or "", limit)
    return out, stats["masked"]


class Executor:
    def __init__(self, cwd, env_extra=None):
        self.cwd = os.path.abspath(cwd)
        self.env_extra = env_extra or {}

    def run(self, argv, timeout=300):
        if timeout is not None and timeout <= 0:
            return {"argv": argv, "exit_code": -2, "stdout": "",
                    "stderr": "预算剩余时间不足，未执行", "truncated": False,
                    "seconds": 0.0, "blocked": False}
        cmd_text = " ".join(argv)
        if DANGEROUS.search(cmd_text):
            return {"argv": argv, "exit_code": -1, "stdout": "", "stderr": "危险命令被拦截",
                    "truncated": False, "seconds": 0.0, "blocked": True}
        started = time.monotonic()
        try:
            env = dict(os.environ)
            env.update(self.env_extra)
            proc = subprocess.run(argv, cwd=self.cwd, capture_output=True, text=True,
                                  timeout=timeout, stdin=subprocess.DEVNULL, env=env)
            out, t1 = truncate(proc.stdout or "")
            err, t2 = truncate(proc.stderr or "")
            return {"argv": argv, "exit_code": proc.returncode, "stdout": out, "stderr": err,
                    "truncated": t1 or t2, "seconds": round(time.monotonic() - started, 3),
                    "blocked": False}
        except subprocess.TimeoutExpired as e:
            out, _ = truncate((e.stdout or b"").decode("utf-8", "replace")
                              if isinstance(e.stdout, bytes) else (e.stdout or ""))
            return {"argv": argv, "exit_code": -2, "stdout": out, "stderr": "命令超时被终止",
                    "truncated": True, "seconds": round(time.monotonic() - started, 3),
                    "blocked": False}


_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+(\S+)", re.M)
# pytest 短摘要：FAILED tests/test_a.py::test_b - AssertionError
_PYTEST_SUMMARY_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+::\S+)", re.M)
# pytest -v 行：tests/test_a.py::test_b FAILED [ 50%]
_PYTEST_VERBOSE_RE = re.compile(r"^(\S+::\S+)\s+(?:FAILED|ERROR)\b", re.M)
_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?")
_PYTEST_COUNT_RE = re.compile(
    r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed)\b")
_NO_TESTS_RE = re.compile(r"no tests ran|collected 0 items|Ran 0 tests")


def parse_failures(output):
    """解析失败集：unittest FAIL:/ERROR: + pytest 摘要/-v 两种格式。"""
    text = output or ""
    found = set(_FAIL_RE.findall(text))
    found.update(_PYTEST_SUMMARY_RE.findall(text))
    found.update(_PYTEST_VERBOSE_RE.findall(text))
    return sorted(found)


_SKIPPED_RE = re.compile(r"skipped=(\d+)")


def parse_test_count(output):
    """实际运行（非 skipped）的测试数；解析不出返回 None（证据不足）。

    unittest: 取末个 Ran N（测试代码先打印假 Ran 不能掩盖缩水），
    再扣 OK (skipped=K)；pytest: 末行汇总求和但 skipped 不计入
    （全 skipped = 一条没真跑，有效数 0，回归门判空转）。
    收集崩溃（无汇总行）=> None，与退出码不一致时回归门判未过。
    """
    text = output or ""
    if _NO_TESTS_RE.search(text):
        return 0
    ran = _RAN_RE.findall(text)
    if ran:
        skipped = _SKIPPED_RE.findall(text)
        return max(0, int(ran[-1]) - (int(skipped[-1]) if skipped else 0))
    counts = _PYTEST_COUNT_RE.findall(text)
    if counts:
        # 只取最后一行汇总（避免 -v 进度行干扰）：汇总行含 " in " 秒数或 ====
        summary_lines = [ln for ln in text.splitlines()
                         if _PYTEST_COUNT_RE.search(ln)
                         and (" in " in ln or "=" in ln)]
        chosen = (_PYTEST_COUNT_RE.findall(summary_lines[-1])
                  if summary_lines else counts)
        return sum(int(n) for n, kind in chosen if kind != "skipped")
    return None


class TestRunner:
    def __init__(self, repo, test_argv, env_extra=None):
        self.repo = repo
        self.test_argv = test_argv
        self.executor = Executor(repo, env_extra=env_extra)

    def _run_argv(self, argv, timeout):
        res = self.executor.run(argv, timeout=timeout)
        output = (res["stdout"] + "\n" + res["stderr"]).strip()
        return {"ran": True, "exit_code": res["exit_code"],
                "failures": parse_failures(output),
                "test_count": parse_test_count(output), "output": output,
                "seconds": res["seconds"]}

    def run_tests(self, timeout=600):
        if not self.test_argv:
            return {"ran": False, "exit_code": None, "failures": [],
                    "test_count": None, "output": "未探测到测试入口",
                    "runner": None}
        result = self._run_argv(self.test_argv, timeout)
        argv = self.test_argv
        result["runner"] = ("pytest" if argv[1:3] == ["-m", "pytest"]
                            else "function" if argv[1:2] and
                            argv[1].endswith("function_runner.py")
                            else "unittest")
        # 运行时兜底一：addopts 含未装插件参数（--cov*，入口剥离
        # 没覆盖到的配置位置/PYTEST_ADDOPTS）=> pytest exit 4，
        # 剥空 addopts 重跑，不把环境崩溃记成回归证据不足。
        if result["runner"] == "pytest" \
                and result["exit_code"] == 4 \
                and "unrecognized arguments" in result["output"] \
                and "--cov" in result["output"]:
            retry_argv, i = [], 0
            while i < len(argv):
                if argv[i] == "-o" and i + 1 < len(argv) \
                        and argv[i + 1].startswith("addopts="):
                    i += 2
                    continue
                retry_argv.append(argv[i])
                i += 1
            retry = self._run_argv(retry_argv + ["-o", "addopts="],
                                   timeout)
            retry["output"] = ("[addopts 含未装插件参数 --cov*，"
                               "剥离后重跑]\n" + retry["output"])
            retry["runner"] = "pytest"
            return retry
        # 运行时兜底二：入口探测时 pytest 在、子进程环境却缺失
        # （解释器不一致等）=> 降级 function runner 重跑同一目标，
        # 不把环境崩溃记成回归证据不足。
        if result["runner"] == "pytest" \
                and "No module named pytest" in result["output"]:
            targets, skip_next = [], False
            for a in argv[3:]:
                if skip_next:
                    skip_next = False
                elif a == "-o":
                    skip_next = True
                elif not a.startswith("-"):
                    targets.append(a)
            targets = targets or ["."]
            runner = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "function_runner.py")
            fallback = self._run_argv([argv[0], runner] + targets, timeout)
            fallback["output"] = (
                "[pytest 缺失，降级 function runner]\n"
                + fallback["output"])
            fallback["runner"] = "function_fallback"
            return fallback
        return result
