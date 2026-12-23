# 来源与核验（real3_croniter_precision）

- 真实 PR：pallets-eco/croniter#202「Add precision_in_seconds
  parameter to match and match_range」
  https://github.com/pallets-eco/croniter/pull/202
  2026-12-23 经 GitHub API 核验：merged 2026-03-14，
  base `289bf733a7cc718cdcf49c7d13f3c9f16998ea00`，
  squash 提交 `7415d1e47052627eb91a8ca53440615ab823b23e`。
  （仓库原在 kiorky/croniter，现已迁移 pallets-eco。）
- 许可证：MIT（快照内 `repo/LICENSE`，GitHub SPDX: MIT）。
- 快照：base 提交的裁剪子集（`src/croniter/` 包 +
  tests 中 test_croniter/range/hash/dst_repetition 四个文件 +
  LICENSE/README/pyproject）。裁剪掉 speed/random 测试（慢/随机）
  与 uv.lock、Dockerfile 等；快照内文件与 base 逐字一致，未改动。
- 任务说明：由 PR 描述改写（默认精度、覆盖语义、兼容性）。
- 隐藏验收：`../hidden/test_acceptance_croniter_precision.py`，取 PR
  新增 `test_match_precision`/`test_match_range_precision` 原文，
  改独立脚本入口（自行把 `src/` 加入 sys.path）。
- gold 补丁：PR 对 `src/croniter/croniter.py` 的全部代码改动转
  SEARCH/REPLACE 格式（README 文档改动未纳入）。
- 依赖：python-dateutil（croniter 上游依赖，本机已装 2.8.2；
  无此依赖的环境跑不了本题目，manifest 已标注）。
  既有测试 207 个（四文件合计）。
- 已知缺口：agent 的 test_entry 只探测根目录 `tests/`，src 布局
  仓库回归门会空转/误报；TASK.md 已写明正确测试命令，
  harness 修复另行排期，不在本题快照里伪造 tests/ 目录。
