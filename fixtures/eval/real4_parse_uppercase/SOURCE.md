# 来源与核验（real4_parse_uppercase）

- 真实 PR：r1chardj0n3s/parse#230「Support uppercase E, G and X format
  type specifiers」https://github.com/r1chardj0n3s/parse/pull/230
  2026-12-23 经 GitHub API 核验：merged 2026-06-21，
  base `4ded1bc8897b29f7a1c905b21ce1cf40f9e733a6`，
  head `ffad578b1129bfe2a572a3eb35329fc37bfcd22b`。
- 许可证：MIT（快照内 `repo/LICENSE`，GitHub SPDX: MIT）。
- 快照：base 提交裁剪子集（`parse/` 全包 + LICENSE/README/pyproject
  + tests 中 6 个模块）。裁剪掉 `tests/test_parse.py`（含
  pytest.mark.skipif，本地函数式 runner 垫片不支持）与
  check_typing/requirements；快照文件与 base 逐字一致，未改动。
- 任务说明：由 PR 描述改写，补足可判定规格（示例值、返回类型）。
- 隐藏验收：`../hidden/test_acceptance_parse_uppercase.py`，取 PR 在
  test_parse.py 新增的 12 条 y() 断言原文改独立脚本入口。
- gold 补丁：PR 对 `parse/__init__.py` 的全部代码改动转
  SEARCH/REPLACE 格式（README 3 行索引未纳入，不影响功能）。
- 依赖：纯标准库。既有测试 47 个（6 模块函数式）。
