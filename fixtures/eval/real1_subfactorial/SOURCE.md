# 来源与核验（real1_subfactorial）

- 真实 PR：more-itertools/more-itertools#1166「Add subfactorial()」
  https://github.com/more-itertools/more-itertools/pull/1166
  2026-12-23 经 GitHub API 核验：merged 2026-06-10，
  base `0c48044a70bae53fed919526bb1229d459a3e496`，
  head `842a2b17a8e3f78462fe20cd4a88abd32085c111`。
- 许可证：MIT（快照内 `repo/LICENSE`，GitHub SPDX: MIT）。
- 快照：base 提交的裁剪子集（`more_itertools/` 全包 +
  `tests/test_more.py` + LICENSE/README/pyproject）。
  裁剪掉 docs/ 与 `tests/test_recipes.py`（与本功能无关且使既有测试
  从约 11s 涨到约 26s）；快照内文件与 base 逐字一致，未改动。
- 任务说明：由 PR 描述改写（组合计数函数缺口），补足可判定规格
  （示例值、错误类型、顶层导出）。
- 隐藏验收：`../hidden/test_acceptance_subfactorial.py`，取 PR 新增
  `TestSubfactorial` 三个测试方法原文，改独立脚本入口。
- gold 补丁：PR 对 `more.py`/`more.pyi` 的全部代码改动转
  SEARCH/REPLACE 格式（README/docs 的 1 行索引未纳入，不影响功能）。
- 依赖：纯标准库。既有测试 695 个（test_more）。
