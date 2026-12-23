# 证据样例（2026-12-23 刷新新 schema，含消融配置 `ablation.config=A`）

- `sample-run/`：mock 冒烟成功样例。status=completed、model.mock=true、
  双门全过（gates.functional/regression，含 final_recheck 一致）、
  expand_decisions 记录不扩候选依据、隐藏验收 7/7、tests-after 真实输出。
- `sample-failure/`：失败诚实收尾样例（mock 无此功能候选）。
  status=incomplete、failure_class=no_candidate、退出码 4、产物齐全不假过。

复现（agent/ 目录）：`./install.sh && ./run.sh`，或手动：
```bash
./agent run --repo fixtures/toy_repo --task fixtures/toy_repo/TASK.md --out /tmp/agent-smoke-out --model mock
python3 fixtures/hidden/test_acceptance_truncate.py /tmp/agent-smoke-out/repo
python3 -m unittest discover -s tests
```
mock 只证明管道与证据形态，不代表真实模型能力或通过率。
