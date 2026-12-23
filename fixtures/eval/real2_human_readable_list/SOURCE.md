# 来源与核验（real2_human_readable_list）

- 真实 PR：mahmoud/boltons#388「feat(strutils): add human_readable_list
  function to format lists of strings」
  https://github.com/mahmoud/boltons/pull/388
  2026-12-23 经 GitHub API 核验：merged 2025-12-30，
  base `6b9a2bf202e3e2c5a56718b4fea5914de5a97107`，
  head `afa55f55b35fe9e1036d3b556bd231ad4cfdc9cb`（含 f-string
  兼容修复提交 `ce7c7d2`，gold 取 base→ce7c7d2 的功能改动）。
- 许可证：BSD-3-Clause 文本（快照内 `repo/LICENSE`；GitHub SPDX
  识别为 NOASSERTION，以 LICENSE 原文为准）。
- 快照：base 提交的裁剪子集（`boltons/` 全包 +
  `tests/test_strutils.py` + LICENSE/README）。
  裁剪掉其余模块的测试文件；快照内文件与 base 逐字一致，未改动。
- 任务说明：由 PR 功能改写为可判定规格（签名、牛津逗号、自定义
  分隔符/连接词、空白忽略）。
- 隐藏验收：`../hidden/test_acceptance_human_readable_list.py`，取 PR
  新增两个测试函数原文，包进 unittest 类作独立脚本入口
  （仅给方法加 `self` 参数，断言未改）。
- gold 补丁：PR 功能改动转 SEARCH/REPLACE；PR 里纯 import 排序的
  噪音改动未纳入，仅保留功能所需的 `import typing`。
  注：gold 未把新函数加入 `strutils.__all__`（与 PR 一致；
  后续提交 207651e 才补），隐藏验收按 `strutils.human_readable_list`
  访问，不依赖 `__all__`。
- 依赖：纯标准库。既有测试为函数式（test_strutils，含 1 个
  TestCase 类），用 `eval/run_function_tests.py` 跑。
