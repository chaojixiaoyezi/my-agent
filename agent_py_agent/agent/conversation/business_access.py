"""原 owner 服务和遗留记录的结构化错误合同。"""
from __future__ import annotations

_UNDECLARED_EFFECT = object()


class BusinessError(ValueError):
    def __init__(self, code: str, *, details: dict | None = None, effect_outcome: str | object = _UNDECLARED_EFFECT):
        declared = effect_outcome is not _UNDECLARED_EFFECT
        effect_outcome = effect_outcome if declared else 'not_started'
        if effect_outcome not in {'not_started', 'committed', 'unknown'}:
            raise ValueError('业务拒绝必须声明not_started、committed或unknown副作用事实')
        self.effect_outcome = effect_outcome
        self.effect_outcome_declared = declared
        self.error_code = self.code = code
        self.details = details or {}
        # 不把原参数、路径、票据或外部异常正文带入公开说明。
        super().__init__(code)


    @property
    def effect_outcome(self):
        return self._effect_outcome

    @effect_outcome.setter
    def effect_outcome(self, value):
        # 后端可在真实提交边界补充效果证明；默认拒绝不能冒充这份显式证明。
        self._effect_outcome = value
        self.effect_outcome_declared = True
