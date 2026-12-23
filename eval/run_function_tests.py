"""函数式既有测试运行器：跑 pytest 风格 test_* 函数 + unittest.TestCase 类。

真实开源仓库的既有测试多为函数式且环境无 pytest 时用。只垫片
pytest.raises / pytest.mark.parametrize / pytest.main；用到其他
pytest 特性（fixture 等）会显式报错，不静默跳过。测试文件本身不改。
用法：python3 eval/run_function_tests.py <repo> <module> [module...]
      [--pythonpath <相对repo的目录>]...
"""
import contextlib
import importlib
import inspect
import os
import sys
import traceback
import types
import unittest


def install_pytest_shim():
    if "pytest" in sys.modules:
        return
    try:
        import pytest  # noqa: F401  真 pytest 在场就用真的
        return
    except ImportError:
        pass
    shim = types.ModuleType("pytest")

    @contextlib.contextmanager
    def raises(exc, match=None):
        try:
            yield
        except exc as e:
            if match is not None:
                import re
                if not re.search(match, str(e)):
                    raise AssertionError(f"异常信息不匹配 {match!r}: {e}")
            return
        raise AssertionError(f"DID NOT RAISE {exc}")

    def parametrize(argnames, argvalues):
        names = [n.strip() for n in argnames.split(",")]

        def deco(fn):
            fn.__parametrize__ = (names, list(argvalues))
            return fn
        return deco

    shim.raises = raises
    shim.main = lambda *a, **k: 0
    shim.mark = types.SimpleNamespace(parametrize=parametrize)
    sys.modules["pytest"] = shim


def collect(module_name):
    mod = importlib.import_module(module_name)
    cases = []  # (label, callable)
    for name, obj in sorted(vars(mod).items()):
        if getattr(obj, "__module__", None) != module_name:
            continue
        if name.startswith("test_") and inspect.isfunction(obj):
            param = getattr(obj, "__parametrize__", None)
            if param:
                names, values = param
                for i, v in enumerate(values):
                    args = v if isinstance(v, tuple) else (v,)
                    cases.append((f"{module_name}::{name}[{i}]",
                                  lambda o=obj, a=args: o(*a)))
            else:
                cases.append((f"{module_name}::{name}", obj))
        elif inspect.isclass(obj) and issubclass(obj, unittest.TestCase):
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(obj)
            for test in suite:
                cases.append((f"{module_name}::{test.id().split('.')[-1]}",
                              lambda t=test: _run_unittest(t)))
    return cases


def _run_unittest(test):
    result = unittest.TestResult()
    test.run(result)
    if result.failures or result.errors:
        msgs = [tb for _, tb in result.failures + result.errors]
        raise AssertionError("\n".join(msgs))


def main(argv):
    pythonpaths = []
    args = []
    i = 0
    while i < len(argv):
        if argv[i] == "--pythonpath":
            pythonpaths.append(argv[i + 1])
            i += 2
        else:
            args.append(argv[i])
            i += 1
    if len(args) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    repo = os.path.abspath(args[0])
    for p in [repo] + [os.path.join(repo, p) for p in pythonpaths]:
        if p not in sys.path:
            sys.path.insert(0, p)
    install_pytest_shim()
    passed = failed = 0
    failures = []
    for module_name in args[1:]:
        for label, fn in collect(module_name):
            try:
                fn()
                passed += 1
            except Exception:
                failed += 1
                failures.append(f"FAIL: {label}\n{traceback.format_exc()}")
    for f in failures:
        print(f)
    print(f"function-tests: {passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
