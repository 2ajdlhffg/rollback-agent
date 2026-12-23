"""BudgetGovernor: token/调用/时间计量与上限；超限触发收尾而非烂尾。"""
import time


class BudgetExhausted(Exception):
    pass


class BudgetGovernor:
    def __init__(self, max_tokens=200_000, max_calls=60, timeout=1800,
                 resource_weight=0.3):
        # 资源权重：评分中资源开销占比的估计，权重公布后由 CLI/env 调档
        # （--resource-weight / AGENT_RESOURCE_WEIGHT），策略见 repair.strategy_for
        self.resource_weight = min(1.0, max(0.0, float(resource_weight)))
        self.max_tokens = max_tokens
        self.max_calls = max_calls
        self.timeout = timeout
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.tokens_estimated = False
        self.model_calls = 0
        self.started = time.monotonic()

    @property
    def elapsed(self):
        return time.monotonic() - self.started

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens

    def remaining_tokens(self):
        return max(0, self.max_tokens - self.total_tokens)

    def remaining_calls(self):
        return max(0, self.max_calls - self.model_calls)

    def remaining_seconds(self):
        return max(0.0, self.timeout - self.elapsed)

    def over_limit(self):
        """事后超支复检（完成判定前必查）：返回超限原因列表，空=未超。

        请求侧封顶挡不住服务端 usage 事后报大数/慢滴超时/mock 估算
        超支；只记账不拦截等于没有硬上限（QC 验收残留）。
        """
        reasons = []
        if self.total_tokens > self.max_tokens:
            reasons.append(
                f"token 超支 {self.total_tokens}>{self.max_tokens}")
        if self.model_calls > self.max_calls:
            reasons.append(
                f"调用超支 {self.model_calls}>{self.max_calls}")
        if self.elapsed > self.timeout:
            reasons.append(
                f"时间超支 {self.elapsed:.1f}s>{self.timeout}s")
        return reasons

    def check(self):
        """调用模型前检查；超限抛 BudgetExhausted，由流水线收尾交部分成果。"""
        if self.model_calls >= self.max_calls:
            raise BudgetExhausted(f"model call limit {self.max_calls} reached")
        if self.total_tokens >= self.max_tokens:
            raise BudgetExhausted(f"token limit {self.max_tokens} reached")
        if self.elapsed >= self.timeout:
            raise BudgetExhausted(f"timeout {self.timeout}s reached")

    def record_call(self, prompt_tokens, completion_tokens, estimated=False):
        self.model_calls += 1
        self.prompt_tokens += int(prompt_tokens or 0)
        self.completion_tokens += int(completion_tokens or 0)
        if estimated:
            self.tokens_estimated = True

    def snapshot(self):
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tokens_estimated": self.tokens_estimated,
            "model_calls": self.model_calls,
            "wall_seconds": round(self.elapsed, 3),
            "limits": {
                "max_tokens": self.max_tokens,
                "max_calls": self.max_calls,
                "timeout": self.timeout,
            },
            "resource_weight": self.resource_weight,
        }
