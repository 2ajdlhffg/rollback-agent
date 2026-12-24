"""Function runner: pytest 缺失时的降级测试运行器（real4 教训）。

real4 parse 仓带 [tool.pytest] 标记，评审/服务器环境却没装 pytest，
旧逻辑直接 `python -m pytest` 崩溃（No module named pytest），
回归门证据不足 sufficient=False，候选扩到 3 个也救不回，白烧 token。

降级策略：不装包、不联网，用标准库直接导入 test_*.py 并逐个调用
test_* 函数 / TestCase / Test* 类方法；测试文件 `import pytest` 时
注入最小 shim（raises/parametrize/fixture/approx/skip 等常用面，
real4 只用 pytest.raises）。shim 无条件注入并遮蔽真 pytest：
服务器有真 pytest 时旧逻辑不注入，parametrize 走真装饰器不写
__parametrize__，展开拿不到用例表、带参函数被裸调用
（12-24 服务器单测 238/240 根因）。输出格式与 unittest 对齐
（FAIL:/ERROR: + Ran N tests），executor.parse_* 可直接解析，
回归门拿到的是真跑证据而非空转。

诚实边界：conftest fixture 注入、插件、async 测试不支持——
需要 fixture 参数的测试会记 ERROR 进失败集，基线/修改后同口径
比较，不冒充通过。独立脚本运行（不依赖包导入），
argv = 目标目录/文件列表，cwd 为仓库根。
"""
import importlib.util
import inspect
import os
import re
import sys
import time
import traceback
import types
import unittest


# ---------- 最小 pytest shim（无条件注入，遮蔽真 pytest） ----------

class _Raises:
    def __init__(self, expected, match=None):
        self.expected = expected
        self.match = match
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            raise AssertionError(
                f"DID NOT RAISE {self.expected!r}")
        if not issubclass(exc_type, self.expected):
            return False
        self.value = exc
        if self.match and not re.search(self.match, str(exc)):
            raise AssertionError(
                f"异常信息 {exc!r} 不匹配 {self.match!r}")
        return True


class _Approx:
    def __init__(self, expected, rel=None, abs=None):
        self.expected = expected
        self.rel = 1e-6 if rel is None else rel
        self.abs = 1e-12 if abs is None else abs

    def __eq__(self, actual):
        try:
            return abs(actual - self.expected) <= max(
                self.rel * abs(self.expected), self.abs)
        except TypeError:
            return False

    __repr__ = lambda self: f"approx({self.expected!r})"


class _Mark:
    """pytest.mark.*：parametrize 记录用例，skip/skipif 标跳过，
    其余标记为无操作装饰器。"""

    def parametrize(self, argnames, argvalues, **_kw):
        names = [n.strip() for n in str(argnames).split(",")]

        def deco(fn):
            cases = []
            for values in argvalues:
                if len(names) == 1:
                    cases.append({names[0]: values})
                else:
                    cases.append(dict(zip(names, values)))
            fn.__parametrize__ = getattr(fn, "__parametrize__", []) + [cases]
            return fn
        return deco

    def skip(self, reason=""):
        def deco(fn):
            fn.__skip__ = reason or "skip"
            return fn
        return deco

    def skipif(self, condition, reason=""):
        def deco(fn):
            if condition:
                fn.__skip__ = reason or "skipif"
            return fn
        return deco

    def __getattr__(self, _name):
        def deco(*dargs, **_kw):
            if dargs and callable(dargs[0]) and len(dargs) == 1:
                return dargs[0]
            return lambda fn: fn
        return deco


def _install_pytest_shim():
    """无条件注入 shim 并遮蔽真 pytest（不 setdefault）。

    function runner 的 parametrize 展开靠 shim 写的 __parametrize__；
    环境有真 pytest 时若不遮蔽，测试文件 import 到真 pytest，
    装饰器不写 __parametrize__，带参函数被裸调用报错
    （12-24 服务器 238/240）。本进程只跑降级收集，遮蔽无副作用。
    返回真 pytest 是否存在（仅供日志措辞）。"""
    had_real = importlib.util.find_spec("pytest") is not None
    shim = types.ModuleType("pytest")
    shim.raises = _Raises
    shim.approx = _Approx
    shim.mark = _Mark()
    shim.fixture = lambda *a, **kw: (a[0] if a and callable(a[0])
                                     else (lambda fn: fn))
    shim.fail = lambda msg="": (_ for _ in ()).throw(AssertionError(msg))
    shim.skip = lambda reason="": (_ for _ in ()).throw(
        unittest.SkipTest(reason))
    shim.importorskip = lambda name, **kw: __import__(name)
    shim.main = lambda *a, **kw: 0
    sys.modules["pytest"] = shim
    return had_real


# ---------- 收集与运行 ----------

def _test_files(targets):
    files = []
    for target in targets or ["."]:
        if os.path.isfile(target):
            files.append(target)
            continue
        for root, dirs, names in os.walk(target):
            dirs[:] = sorted(d for d in dirs
                             if d not in ("__pycache__", ".git")
                             and not d.startswith("."))
            for name in sorted(names):
                if (name.startswith("test_") or name.endswith("_test.py")) \
                        and name.endswith(".py"):
                    files.append(os.path.join(root, name))
    return files


def _load_module(path, index):
    mod_name = f"_function_runner_test_{index}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _expand_cases(fn):
    """parametrize 笛卡尔展开；无标记返回 [{}]。"""
    groups = getattr(fn, "__parametrize__", None)
    if not groups:
        return [{}]
    cases = [{}]
    for group in groups:
        cases = [{**base, **case} for base in cases for case in group]
    return cases


def _collect(module, rel):
    """(用例id, 无参可调用) 列表：模块函数 + TestCase + Test* 类。"""
    cases = []
    for name, obj in sorted(vars(module).items()):
        if name.startswith("test_") and callable(obj) \
                and getattr(obj, "__module__", None) == module.__name__:
            for i, kwargs in enumerate(_expand_cases(obj)):
                suffix = f"[{i}]" if kwargs else ""
                cases.append((f"{rel}::{name}{suffix}",
                              lambda o=obj, k=kwargs: o(**k),
                              getattr(obj, "__skip__", None)))
        elif name.startswith("Test") and inspect.isclass(obj) \
                and obj.__module__ == module.__name__:
            if issubclass(obj, unittest.TestCase):
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(obj)
                for test in suite:
                    method = test._testMethodName
                    cases.append((f"{rel}::{name}::{method}",
                                  lambda t=test: _run_unittest_case(t),
                                  None))
            else:
                for method in sorted(dir(obj)):
                    if method.startswith("test_"):
                        fn = getattr(obj, method)
                        for i, kwargs in enumerate(_expand_cases(fn)):
                            suffix = f"[{i}]" if kwargs else ""
                            cases.append((
                                f"{rel}::{name}::{method}{suffix}",
                                lambda c=obj, m=method, k=kwargs:
                                    _run_class_method(c, m, k),
                                getattr(fn, "__skip__", None)))
    return cases


def _run_unittest_case(test):
    result = unittest.TestResult()
    test.run(result)
    if result.skipped:
        raise unittest.SkipTest(str(result.skipped[0][1]))
    problems = result.failures + result.errors
    if problems:
        raise AssertionError(problems[0][1][-2000:])


def _run_class_method(cls, method, kwargs):
    instance = cls()
    setup = getattr(instance, "setup_method", None)
    teardown = getattr(instance, "teardown_method", None)
    if setup:
        setup()
    try:
        getattr(instance, method)(**kwargs)
    finally:
        if teardown:
            teardown()


def main(argv=None):
    targets = list(argv if argv is not None else sys.argv[1:]) or ["."]
    started = time.monotonic()
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    had_real_pytest = _install_pytest_shim()
    print("[function-runner] 已注入最小 pytest shim 降级运行"
          + ("（遮蔽真 pytest，保证 parametrize 可展开）"
             if had_real_pytest else "（pytest 未安装）"))
    ran = failures = errors = skipped = 0
    for index, path in enumerate(_test_files(targets)):
        rel = os.path.relpath(path, cwd).replace(os.sep, "/")
        parent = os.path.dirname(os.path.abspath(path))
        if parent not in sys.path:
            sys.path.insert(0, parent)
        try:
            module = _load_module(path, index)
        except unittest.SkipTest as exc:
            skipped += 1
            print(f"SKIP: {rel}::import ({exc})")
            continue
        except BaseException:
            ran += 1
            errors += 1
            print(f"ERROR: {rel}::import")
            traceback.print_exc(limit=5)
            continue
        for case_id, run, skip_reason in _collect(module, rel):
            if skip_reason is not None:
                skipped += 1
                print(f"SKIP: {case_id} ({skip_reason})")
                continue
            ran += 1
            try:
                run()
            except unittest.SkipTest as exc:
                ran -= 1
                skipped += 1
                print(f"SKIP: {case_id} ({exc})")
            except AssertionError:
                failures += 1
                print(f"FAIL: {case_id}")
                traceback.print_exc(limit=5)
            except BaseException:
                errors += 1
                print(f"ERROR: {case_id}")
                traceback.print_exc(limit=5)
    print(f"Ran {ran} tests in {time.monotonic() - started:.3f}s")
    if ran == 0:
        print("FAILED (no tests ran)")
        return 5
    if failures or errors:
        print(f"FAILED (failures={failures}, errors={errors}, "
              f"skipped: {skipped})")
        return 1
    print(f"OK (skipped: {skipped})" if skipped else "OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
