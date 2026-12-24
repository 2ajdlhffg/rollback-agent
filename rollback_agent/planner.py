"""Planner: 任务拆解为接口契约清单 + 可验证子目标（启发式提取，模型规划留接口）。"""
import ast
import re

_IDENT = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*)`")
_SIGNATURE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*\([^)]*\))")
# 显式路径：任务里写明的文件（如 `boltons/strutils.py`）是落点锚点，
# 必须钉住进地图/上下文，不能被预算截断挤掉（real2 实测：地图被
# cacheutils 等无关文件填满，strutils.py 反而不在首屏，模型无锚点）。
_PATH = re.compile(
    r"(?<![\w./-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\."
    r"(?:pyi|py|js|ts|tsx|jsx|c|h|cpp|hpp|cc|go|java|rs|md|toml|txt))"
    r"(?![\w.-])")
_BARE_FILE = re.compile(
    r"`([A-Za-z0-9_.-]+\.(?:pyi|py|js|ts|tsx|jsx|c|h|cpp|hpp|cc|go|java|rs))`")
_FROM_IMPORT = re.compile(r"from\s+([A-Za-z_][\w.]*)\s+import")
_DOTTED = re.compile(r"`([a-z_][\w]*(?:\.[a-z_][\w]*)+)(?:\(\))?`")


_BUILTINS = {"ValueError", "TypeError", "KeyError", "IndexError", "RuntimeError",
             "Exception", "True", "False", "None", "str", "int", "float",
             "bool", "list", "dict", "set", "tuple"}


def extract_pinned_paths(task_text):
    """提取任务显式写明的文件路径（钉住锚点），保持出现顺序去重。"""
    text = (task_text or "").replace("\\", "/")
    paths = []
    for m in _PATH.finditer(text):
        p = m.group(1).lstrip("./")
        # 测试入口路径（tests/test_x.py、eval/run_*.py）不是落点，
        # 钉住只会挤占地图预算，排除。
        base = p.rsplit("/", 1)[-1]
        if base.startswith("test_") or "/tests/" in f"/{p}" \
                or p.startswith(("tests/", "eval/")):
            continue
        if p not in paths:
            paths.append(p)
    for m in _BARE_FILE.finditer(text):
        if m.group(1).startswith("test_"):
            continue
        if m.group(1) not in paths and \
                not any(p.endswith("/" + m.group(1)) for p in paths):
            paths.append(m.group(1))
    return paths


def extract_module_hints(task_text):
    """提取模块提示：from X import / 反引号点分名（如 boltons.strutils）。

    解析为文件由 RepoMapper.resolve_pinned 做（逐级缩短前缀试探），
    这里只收集候选；d.inner.missing 这类属性链解析不到文件会被丢弃。
    """
    text = task_text or ""
    hints = []
    for rx in (_FROM_IMPORT, _DOTTED):
        for m in rx.finditer(text):
            h = m.group(1).strip(".")
            if h and h not in hints and h.split(".")[0] not in _BUILTINS:
                hints.append(h)
    return hints


def _node_value(node):
    """AST 节点 -> JSON 可序列化字面量；datetime(...) 等构造调用保留标记。"""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_node_value(x) for x in node.elts]
    if isinstance(node, ast.Set):
        return [_node_value(x) for x in node.elts]
    if isinstance(node, ast.Dict):
        return {str(_node_value(k)): _node_value(v)
                for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _node_value(node.operand)
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
        a, b = _node_value(node.left), _node_value(node.right)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return {ast.Add: a + b, ast.Sub: a - b,
                    ast.Mult: a * b, ast.Div: a / b}[type(node.op)]
    if isinstance(node, ast.Call):
        fn = node.func
        fname = fn.id if isinstance(fn, ast.Name) else \
            fn.attr if isinstance(fn, ast.Attribute) else None
        if fname in ("datetime", "date", "time", "timedelta"):
            return {"__call__": fname,
                    "args": [_node_value(x) for x in node.args],
                    "kwargs": {k.arg: _node_value(k.value)
                               for k in node.keywords if k.arg}}
    raise ValueError("not literal")


def _literal(text):
    return _node_value(ast.parse(text.strip(), mode="eval").body)


def format_contract_value(value):
    """契约内部标记 -> 模型可读的 Python 表达式。

    planner 为 JSON 可序列化把 datetime/tuple/inf 存成
    __call__/__tuple__/__float__ 字典；直接 repr 进 prompt 会变成
    {'__call__': 'datetime', ...} 这种内部表示，弱模型照抄即错。
    清单与失败反馈共用此渲染，禁止各处再 repr 原始标记。
    """
    if isinstance(value, dict):
        if "__call__" in value:
            args = [format_contract_value(x)
                    for x in value.get("args") or []]
            args += [f"{k}={format_contract_value(v)}"
                     for k, v in (value.get("kwargs") or {}).items()]
            return f"{value['__call__']}({', '.join(args)})"
        if "__tuple__" in value:
            items = [format_contract_value(x) for x in value["__tuple__"]]
            return "(" + ", ".join(items) + ("," if len(items) == 1 else "") + ")"
        if "__float__" in value:
            return repr(float(value["__float__"]))
        inner = ", ".join(
            f"{format_contract_value(k)}: {format_contract_value(v)}"
            for k, v in value.items())
        return "{" + inner + "}"
    if isinstance(value, (list, tuple)):
        inner = ", ".join(format_contract_value(x) for x in value)
        if isinstance(value, tuple):
            return "(" + inner + ("," if len(value) == 1 else "") + ")"
        return "[" + inner + "]"
    if isinstance(value, (set, frozenset)):
        inner = ", ".join(sorted(format_contract_value(x) for x in value))
        return "{" + inner + "}" if inner else "set()"
    return repr(value)


def format_contract_call(item):
    """示例/异常/探针条目 -> 可读调用或场景（stmt 不得渲染成空）。"""
    if item.get("scenario"):
        sc = item["scenario"]
        setup = "; ".join(sc.get("setup") or [])
        tail = sc.get("expr") or sc.get("stmt") or ""
        return f"{setup} => {tail}" if setup else tail
    name = item.get("attr") or item.get("name") or "?"
    args = [format_contract_value(a) for a in item.get("args") or []]
    args += [f"{k}={format_contract_value(v)}"
             for k, v in (item.get("kwargs") or {}).items()]
    return f"{name}({', '.join(args)})"


def format_contract_import(imp):
    """导入契约 -> 合法 Python 导入/属性访问表述。

    attr 是模块内属性链（如 croniter.match、Dict.freeze），
    写成 from croniter import croniter.match 是非法语法且误导落点；
    正确表述是先导入链首对象，再要求属性链可调用。
    """
    module = imp.get("module") or "?"
    name = imp.get("name") or "?"
    attr = imp.get("attr")
    if not attr or attr == name:
        return f"from {module} import {name}"
    # attr 是从 module 对象出发的属性链（与 gates 探针遍历一致）：
    # croniter.match 不是 from croniter import match（包未导出
    # match），而是 from croniter import croniter 后取 .match。
    head = attr.split(".", 1)[0]
    return f"from {module} import {head}，且 {attr} 可调用"


def _parse_call_args(arg_text):
    call = ast.parse(f"_f({arg_text})", mode="eval").body
    args = [_node_value(x) for x in call.args]
    kwargs = {k.arg: _node_value(k.value) for k in call.keywords if k.arg}
    return args, kwargs


def _find_calls(text):
    """扫描 name(...) / recv.name(...)，平衡括号（字符串内括号不计）。"""
    out = []
    for m in re.finditer(r"(?:([A-Za-z_]\w*)\.)?([A-Za-z_]\w*)\s*\(", text):
        depth, quote, esc, i = 0, None, False, m.end() - 1
        while i < len(text):
            ch = text[i]
            if quote:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == quote:
                    quote = None
            elif ch in "'\"":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        if depth == 0 and i < len(text):
            chained = m.start() > 0 and text[m.start() - 1] == "."
            out.append({"receiver": None if chained else m.group(1),
                        "name": m.group(2),
                        "args_text": text[m.end():i],
                        "start": m.start(), "end": i + 1})
    return out


def _is_param_like(args_text):
    """签名参数表判定：标识符/默认值/标注/*，字面量示例调用不算签名。"""
    if not args_text.strip():
        return True
    try:
        call = ast.parse(f"def _f({args_text}): pass").body[0]
    except SyntaxError:
        return False
    return True


_BUILTIN_RECEIVERS = {"str", "int", "float", "list", "dict", "set",
                      "tuple", "bool", "bytes", "object", "math"}


def _extract_signatures(text):
    sigs, primaries = [], []
    fenced = [(m.start(), m.end())
              for m in re.finditer(r"```.*?```", text, re.S)]
    for call in _find_calls(text):
        name, recv = call["name"], call["receiver"]
        if name in _BUILTINS or recv in _BUILTIN_RECEIVERS:
            continue
        in_fence = any(a <= call["start"] < b for a, b in fenced)
        # 返回标注只在代码块签名里出现，args_text 不含 ->，无需处理。
        if not in_fence and not _is_param_like(call["args_text"]):
            continue
        # 散文里的无参提及（如 `parse()` 目前拒绝）只在反引号内算签名，
        # 避免普通英文括号噪声；方法 d.freeze() 同理。
        if not call["args_text"].strip() and \
                text[max(0, call["start"] - 1):call["start"]] != "`":
            continue
        sig = f"{name}({call['args_text'].strip()})"
        if sig not in sigs:
            sigs.append(sig)
        if name not in primaries:
            primaries.append(name)
    # 新增可选参数句式：`precision_in_seconds=None`（两个类方法都要）
    # -> 给每个主契约补关键字参数签名，供签名门核查末个定义。
    added = re.findall(r"新增可选参数\s*`([A-Za-z_]\w*)\s*=\s*([^`]+)`", text)
    for pname, default in added:
        for name in list(primaries):
            sig = f"{name}({pname}={default.strip()})"
            if sig not in sigs:
                sigs.append(sig)
    return sigs, primaries


def _required_arity(signatures, name):
    """主契约必填位置参数数；无可信签名返回 None。"""
    for sig in signatures:
        m = re.match(rf"{re.escape(name)}\s*\((.*)\)\s*$", sig, re.S)
        if not m or not m.group(1).strip():
            if m:
                return 0
            continue
        try:
            fn = ast.parse(f"def _f({m.group(1)}): pass").body[0]
        except SyntaxError:
            continue
        a = fn.args
        required = len(a.posonlyargs) + len(a.args) - len(a.defaults)
        # 只有关键字参数的合成签名（precision=..）不代表真实 arity，
        # 跳过找更完整的签名；全是这种则未知。
        if required == 0 and (a.posonlyargs or a.args):
            continue
        if a.vararg:
            return None
        return required
    return None


def extract_contract(task_text):
    """从任务说明提取接口契约（句式覆盖 real1-5 实测任务文本）。

    覆盖：== 示例、箭头示例、kwargs 上下文箭头、调用应为、解析得、
    格式类型可解析清单、空/单元素散文、冻结场景；imports 覆盖
    from-import/别名/钉住路径模块/点分调用。提取为空必须显式标记
    （empty_fields/extraction），不许空列表冒充已核查。
    """
    text = task_text or ""
    sigs, primaries = _extract_signatures(text)
    params = set(re.findall(r"[(,]\s*([A-Za-z_]\w*)\s*=", text))
    idents = [i for i in dict.fromkeys(_IDENT.findall(text))
              if i not in _BUILTINS and i not in params
              and not i[0].isupper()
              and not re.match(r"^[a-z]\.", i)]  # d.inner.missing 是场景非符号
    # d.inner.missing 场景链的末段（missing）是检索锚点，保留为上下文词
    chain_tails = [i.rsplit(".", 1)[-1] for i in _IDENT.findall(text)
                   if re.match(r"^[a-z]\.", i)
                   and i.rsplit(".", 1)[-1] not in ("inner", "newKey")]
    merged = list(dict.fromkeys(primaries + idents + chain_tails))

    # ---- imports -----------------------------------------------------
    imports = []

    def add_import(module, name, attr=None):
        item = {"module": module, "name": name}
        if attr and attr != name:
            item["attr"] = attr
        if item not in imports:
            imports.append(item)

    for m in re.finditer(r"from\s+([A-Za-z_][\w.]*)\s+import\s+"
                         r"(\([^)]*\)|[A-Za-z_][\w, ]*(?:\s+as\s+\w+)?)",
                         text, re.S):
        body = m.group(2).strip("()")
        for part in body.split(","):
            part = part.strip()
            mm = re.match(r"([A-Za-z_]\w*)(?:\s+as\s+(\w+))?", part)
            if mm and mm.group(1) in primaries:
                add_import(m.group(1), mm.group(1))
    # 钉住路径模块：在 `boltons/strutils.py` 新增 human_readable_list
    for path in extract_pinned_paths(text):
        if path.endswith(".py") and primaries:
            mod = path[:-3].replace("/", ".")
            if mod.startswith("src."):
                mod = mod[4:]
            if mod.endswith(".__init__"):
                mod = mod[:-len(".__init__")]
            for name in primaries:
                # 仅当任务把新增/实现指向该路径时才绑，避免误绑测试路径
                if re.search(rf"{re.escape(path)}`?\s*(?:新增|实现|中|里)", text) \
                        or f"`{path}`" in text:
                    add_import(mod, name)
    # 点分调用：croniter.match(...) / parse.parse(...) / Dict 场景方法
    class_names = [i for i in dict.fromkeys(_IDENT.findall(text))
                   if i[0].isupper() and i not in _BUILTINS]
    repo_hint = None
    rm = re.search(r"仓库是\s*([A-Za-z_][\w-]*)", text)
    if rm:
        repo_hint = rm.group(1).replace("-", "_")
    for call in _find_calls(text):
        recv, name = call["receiver"], call["name"]
        if name not in primaries or not recv or recv in _BUILTIN_RECEIVERS:
            continue
        if len(recv) == 1:  # d.freeze()：类名+仓库名推断 addict.Dict.freeze
            if class_names and repo_hint:
                add_import(repo_hint, name, f"{class_names[0]}.{name}")
        elif recv[0].isupper():
            if repo_hint:
                add_import(repo_hint, name, f"{recv}.{name}")
        else:
            add_import(recv, name, f"{recv}.{name}" if recv != name else name)

    # ---- examples ----------------------------------------------------
    examples = []

    def add_example(item):
        if item not in examples:
            examples.append(item)

    def call_example(call, expected):
        try:
            args, kwargs = _parse_call_args(call["args_text"])
        except Exception:
            return
        item = {"name": call["name"], "args": args, "expected": expected}
        if kwargs:
            item["kwargs"] = kwargs
        if call["receiver"] and len(call["receiver"]) > 1 \
                and call["receiver"] not in _BUILTIN_RECEIVERS:
            item["attr"] = f"{call['receiver']}.{call['name']}"
        add_example(item)

    # == 示例（支持 kwargs/datetime/复合字面量）
    for call in _find_calls(text):
        if call["name"] not in primaries:
            continue
        tail = text[call["end"]:call["end"] + 80]
        m = re.match(r"[\s`]*==\s*(`[^`]+`|[-+0-9][\w.]*|'[^']*'|\"[^\"]*\"|"
                     r"\[[^\]]*\]|\([^)]*\)|True|False|None)", tail)
        if m:
            try:
                call_example(call, _literal(m.group(1).strip("`")))
            except Exception:
                pass
        # 调用应为/应返回/返回 X：croniter.match(...) 应为 `False`
        m = re.match(r"[\s`]*(?:应为|应返回|返回|结果为)\s*"
                     r"`?(True|False|None|-?[\d.]+|'[^']*'|\"[^\"]*\")`?", tail)
        if m:
            try:
                call_example(call, _literal(m.group(1)))
            except Exception:
                pass
    # 箭头示例：`['a','b']` → `'a and b'`；`oxford=False` → `...`
    prev_args = None
    for m in re.finditer(r"`([^`]+)`\s*(?:→|->)\s*`([^`]+)`", text):
        left, right = m.group(1).strip(), m.group(2).strip()
        try:
            expected = _literal(right)
        except Exception:
            continue
        name = primaries[0] if len(primaries) == 1 else None
        if not name:
            continue
        try:
            if re.fullmatch(r"[A-Za-z_]\w*\s*=.*", left, re.S) \
                    and prev_args is not None:
                _, kwargs = _parse_call_args(left)
                add_example({"name": name, "args": prev_args,
                             "kwargs": kwargs, "expected": expected})
            else:
                args = [_literal(left)]
                prev_args = args
                add_example({"name": name, "args": args,
                             "expected": expected})
        except Exception:
            continue
    # 空序列/单元素散文（real2）
    if len(primaries) == 1:
        if re.search(r"空序列返回\s*`''`", text):
            add_example({"name": primaries[0], "args": [[]], "expected": ""})
        if "单元素返回该元素本身" in text:
            add_example({"name": primaries[0], "args": [["apple"]],
                         "expected": "apple"})
    # 解析得句式（real4）：`"a 1.0E10 b"` 用 `"a {:E} b"` 解析得 `1.0e10`
    for m in re.finditer(r"`\"([^\"]*)\"`\s*用\s*`\"([^\"]*)\"`\s*"
                         r"解析得\s*`([^`]+)`", text):
        if "parse" in primaries:
            try:
                add_example({"name": "parse", "attr": "parse.parse",
                             "args": [m.group(2), m.group(1)],
                             "expected": [_literal(m.group(3))],
                             "result_fixed": True})
            except Exception:
                pass
    # 格式类型可解析清单：`{:E}` ... `1.0e10`、`INF` 均须可解析
    if "parse" in primaries:
        for m in re.finditer(r"`\{:([EGX])\}`(.*?)(?=\n- |\Z)", text, re.S):
            fmt, seg = m.group(1), m.group(2)
            vals = re.findall(r"`(-?[\w.-]+)`", seg)
            for v in vals:
                if v in (fmt, fmt.lower()) or "{:" in v:
                    continue
                try:
                    if fmt == "X":
                        expected = int(v, 16)
                    elif v.upper() in ("INF", "+INF"):
                        expected = {"__float__": "inf"}
                    elif v.upper() == "-INF":
                        expected = {"__float__": "-inf"}
                    else:
                        expected = float(v)
                except ValueError:
                    continue
                add_example({"name": "parse", "attr": "parse.parse",
                             "args": [f"{{:{fmt}}}", v],
                             "expected": [expected],
                             "result_fixed": True})

    # ---- error_cases ---------------------------------------------------
    error_cases = []

    def add_error(item):
        if item not in error_cases:
            error_cases.append(item)

    for name in primaries:
        # 单参才合成负数/类型探针：多参/无参函数传单值只会误杀。
        if _required_arity(sigs, name) != 1:
            continue
        if re.search(r"负数[^。\n]*ValueError", text):
            add_error({"name": name, "args": [-1], "raises": "ValueError"})
        if "TypeError" in text and re.search(r"非整数|float|str", text):
            add_error({"name": name, "args": [5.0], "raises": "TypeError"})
            add_error({"name": name, "args": ["5"], "raises": "TypeError"})
    # 显式调用抛异常（排除现状描述：目前/现状/拒绝语境，如 real4 旧行为）
    for call in _find_calls(text):
        if call["name"] not in primaries:
            continue
        ctx = text[max(0, call["start"] - 40):call["end"] + 40]
        if re.search(r"目前|现状|拒绝", ctx):
            continue
        # 必须紧贴调用后（scale(3)==6。负数抛出... 是下一句契约，
        # 不是 scale(3) 抛异常，search 会误提取）
        m = re.match(r"[\s`]*(?:抛|抛出|raise)\s*`?([A-Z]\w*Error)`?",
                     text[call["end"]:call["end"] + 40])
        if m:
            try:
                args, kwargs = _parse_call_args(call["args_text"])
                item = {"name": call["name"], "args": args,
                        "raises": m.group(1)}
                if kwargs:
                    item["kwargs"] = kwargs
                add_error(item)
            except Exception:
                pass
    # 冻结场景（real5）：方法行为契约用场景探针表达，不硬编码实现。
    if "freeze" in primaries and "KeyError" in text:
        cls = class_names[0] if class_names else "Dict"
        # base 必须落键：addict __missing__ 只返回带父链的临时子对象、
        # 不写进 d，`_ = d.inner` 后 d.inner.freeze() 冻的是弃子对象，
        # 下一行 d.inner 又新建未冻结对象——gold 实现也过不了功能门
        # （real5 P0，检查组 12-23 晚离线实证）。赋值才经父链回写落键，
        # 与隐藏验收 setup（d.inner.present = ...）同口径。
        base = [f"d = {cls}()", "d.inner.present = 1"]
        add_error({"name": "freeze", "raises": "KeyError",
                   "scenario": {"setup": base + ["d.freeze()"],
                                "expr": "d.inner.missing"}})
        add_error({"name": "freeze", "raises": "KeyError",
                   "scenario": {"setup": base + ["d.freeze()"],
                                "stmt": "d.newKey = 1"}})
        add_error({"name": "freeze", "raises": "KeyError",
                   "scenario": {"setup": base + ["d.inner.freeze()"],
                                "expr": "d.inner.missing"}})
        if "unfreeze" in primaries:
            add_example({"name": "unfreeze",
                         "scenario": {"setup": base + ["d.freeze()",
                                                       "d.unfreeze()"],
                                      "expr": "d.missing2"},
                         "expected_type": cls})
            add_example({"name": "freeze",
                         "scenario": {"setup": base + ["d.inner.freeze()"],
                                      "expr": "d.missing"},
                         "expected_type": cls})

    # ---- extra_probes：查表防假过（未见输入/等价形式） ----------------
    extra_probes = []

    def add_probe(item):
        if item not in extra_probes:
            extra_probes.append(item)

    by_name = {}
    for e in examples:
        by_name.setdefault(e["name"], []).append(e)
    for name, exs in by_name.items():
        plain = [e for e in exs if "scenario" not in e]
        # 关键字形式等价调用（签名首参名）
        sig = next((s for s in sigs
                    if re.match(rf"{re.escape(name)}\s*\(", s)), None)
        first_param = None
        if sig:
            pm = re.search(r"\(\s*\*{0,2}([A-Za-z_]\w*)", sig)
            first_param = pm.group(1) if pm else None
        for e in plain[:2]:
            if first_param and len(e.get("args") or []) == 1 \
                    and not e.get("kwargs"):
                item = {"name": name, "kind": "keyword_form",
                        "args": [], "kwargs": {first_param: e["args"][0]},
                        "expected": e["expected"]}
                if e.get("attr"):
                    item["attr"] = e["attr"]
                if e.get("result_fixed"):
                    item["result_fixed"] = True
                add_probe(item)
        # 数值单参未见输入：查表实现对未见 n 只会给默认值/抛错
        numeric = [e for e in plain
                   if len(e.get("args") or []) == 1
                   and isinstance(e["args"][0], int)
                   and isinstance(e.get("expected"), int)
                   and not e.get("kwargs")]
        if len(numeric) >= 3:
            top = max(numeric, key=lambda e: e["args"][0])
            for delta in (1, 2):
                add_probe({"name": name, "kind": "unseen_numeric",
                           "args": [top["args"][0] + delta],
                           "check": {"type": "int", "not_trivial": True,
                                     "gt": top["expected"]}})
        # 列表参数未见元素 + tuple 等价形式
        list_ex = [e for e in plain
                   if len(e.get("args") or []) == 1
                   and isinstance(e["args"][0], list)
                   and e["args"][0] and not e.get("kwargs")]
        if list_ex:
            e = max(list_ex, key=lambda x: len(x["args"][0]))
            add_probe({"name": name, "kind": "unseen_element",
                       "args": [list(e["args"][0]) + ["date"]],
                       "check": {"contains": "date",
                                 "not_in_expected":
                                     [x.get("expected") for x in plain]}})
            add_probe({"name": name, "kind": "tuple_form",
                       "args": [{"__tuple__": list(e["args"][0])}],
                       "expected": e["expected"]})
        # 首尾空白忽略（real2）：散文写明等效时，字符串 kwargs 加空白
        # 探针期望不变。不 strip 的实现组装出多余空格，过示例却挂隐藏
        # （delimiter=' , '/conjunction=' or '），门禁须先拦下并反馈。
        if re.search(r"首尾空白[^。\n]*(忽略|等效)|空白[^。\n]*忽略|"
                     r"strip[^。\n]*(等效|忽略)", text):
            seen_kw = set()
            for e in plain:
                for k, v in (e.get("kwargs") or {}).items():
                    if isinstance(v, str) and v and v == v.strip() \
                            and (k, v) not in seen_kw:
                        seen_kw.add((k, v))
                        add_probe({"name": name, "kind": "strip_equiv",
                                   "args": e["args"],
                                   "kwargs": {k: f" {v} "},
                                   "expected": e["expected"],
                                   **({"attr": e["attr"]}
                                      if e.get("attr") else {})})
            # 签名默认字符串参数同理（delimiter=','/conjunction='and'）：
            # 配无 kwargs 示例，探针即任务明写的 ' , '/' and ' 等效。
            cands = [e for e in plain if not e.get("kwargs")
                     and isinstance(e.get("expected"), str) and e.get("args")]
            # 取元素最多的示例：两元素不用分隔符，delimiter 探针会假过
            base_ex = max(cands, key=lambda e: len(e["args"][0])
                          if isinstance(e["args"][0], list) else 0,
                          default=None)
            if sig and base_ex:
                for k, v in re.findall(
                        r"([A-Za-z_]\w*)\s*=\s*'([^']+)'", sig):
                    if (k, v) not in seen_kw and v == v.strip():
                        seen_kw.add((k, v))
                        add_probe({"name": name, "kind": "strip_equiv",
                                   "args": base_ex["args"],
                                   "kwargs": {k: f" {v} "},
                                   "expected": base_ex["expected"]})
        # 精度参数未见值（real3）：同一时刻换 precision 期望翻转
        for e in plain:
            kw = e.get("kwargs") or {}
            if "precision_in_seconds" in kw and isinstance(
                    e.get("expected"), bool):
                add_probe({"name": name, "kind": "unseen_precision",
                           "args": e["args"],
                           "kwargs": {"precision_in_seconds": 60},
                           "expected": not e["expected"],
                           **({"attr": e["attr"]} if e.get("attr") else {})})
                # match_range 同理（real3 任务明写两个类方法都要）：
                # 只探 match 时模型漏改 match_range 也能过功能门。
                # 5 字段表达式、precision=1 时 59 秒偏差应为 False，
                # 放宽到 60 应为 True；from=to=testdate 与 match 等价。
                if (name == "match" and "match_range" in primaries
                        and kw.get("precision_in_seconds") == 1
                        and e["expected"] is False
                        and len(e.get("args") or []) >= 2
                        and isinstance(e["args"][0], str)
                        and len(e["args"][0].split()) == 5):
                    attr = e.get("attr") or ""
                    range_attr = (attr[:-len(".match")] + ".match_range"
                                  if attr.endswith(".match") else None)
                    for precision, expected in ((1, False), (60, True)):
                        item = {"name": "match_range",
                                "kind": "unseen_precision_range",
                                "args": [e["args"][0], e["args"][1],
                                         e["args"][1]],
                                "kwargs": {
                                    "precision_in_seconds": precision},
                                "expected": expected}
                        if range_attr:
                            item["attr"] = range_attr
                        add_probe(item)
        # 格式类型未见值（real4）
        fmts = {e["args"][0] for e in plain
                if e.get("result_fixed") and e.get("args")}
        for fmt in fmts:
            if fmt == "{:E}":
                add_probe({"name": name, "kind": "unseen_format",
                           "attr": "parse.parse", "args": [fmt, "2.5E3"],
                           "expected": [2500.0], "result_fixed": True})
            elif fmt == "{:G}":
                add_probe({"name": name, "kind": "unseen_format",
                           "attr": "parse.parse", "args": [fmt, "2E3"],
                           "expected": [2000.0], "result_fixed": True})
            elif fmt == "{:X}":
                add_probe({"name": name, "kind": "unseen_format",
                           "attr": "parse.parse", "args": [fmt, "FF"],
                           "expected": [255], "result_fixed": True})

    if "freeze" in primaries and class_names:
        cls = class_names[0]
        add_probe({"name": "freeze", "kind": "unseen_scenario",
                   "scenario": {"setup": [f"d = {cls}()", "d.x = 1",
                                          "d.freeze()", "d.x = 2"],
                                "expr": "d.x"},
                   "expected": 2})
        if "unfreeze" in primaries:
            add_probe({"name": "unfreeze", "kind": "unseen_scenario",
                       "scenario": {"setup": [f"d = {cls}()", "d.freeze()",
                                              "d.unfreeze()",
                                              "d.brand_new = 3"],
                                    "expr": "d.brand_new"},
                       "expected": 3})
    contract = {"identifiers": merged, "signatures": sigs,
                "imports": imports, "examples": examples,
                "error_cases": error_cases, "extra_probes": extra_probes,
                "requires_all": "__all__" in text,
                "requires_pyi": ".pyi" in text}
    # 空提取显式标记：空 != 已核查，账本/功能门必须能看见。
    fields = ("identifiers", "signatures", "imports", "examples",
              "error_cases", "extra_probes")
    contract["extraction"] = {
        f: {"count": len(contract[f]), "empty": not contract[f]}
        for f in fields}
    contract["empty_fields"] = [f for f in fields if not contract[f]]
    detail = ("imports", "examples", "error_cases")
    contract["coverage"] = (
        "empty" if all(not contract[f] for f in detail)
        else "partial" if any(not contract[f] for f in detail)
        else "full")
    return contract

def make_plan(task_text):
    contract = extract_contract(task_text)
    pinned_paths = extract_pinned_paths(task_text)
    module_hints = extract_module_hints(task_text)
    steps = [
        {"step": "理解任务与接口契约", "verify": "契约清单写入账本"},
        {"step": "基线测试记录失败集", "verify": "baseline_failures 落盘"},
        {"step": "定向检索相关文件", "verify": "命中文件与行号入账本"},
        {"step": "生成补丁并过编辑护栏", "verify": "语法检查通过或拒绝回滚"},
        {"step": "回归测试与基线对比", "verify": "新增失败集为空"},
        {"step": "一致性收尾与报告", "verify": "导出注册/diff/summary 齐全"},
    ]
    keywords = [i.split(".")[-1] for i in contract["identifiers"]] or \
        re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", task_text or "")[:8]
    # 钉住文件/模块的词干进关键词：新符号在仓内零命中时（如
    # human_readable_list），靠 strutils 仍能检索到落点文件周边。
    for p in pinned_paths:
        stem = p.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if stem and stem not in keywords:
            keywords.append(stem)
    return {"contract": contract, "steps": steps,
            "keywords": list(dict.fromkeys(keywords)),
            "pinned_paths": pinned_paths, "module_hints": module_hints}
