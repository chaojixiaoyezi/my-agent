from __future__ import annotations


# LLM: 明确机器错误码供原写入口传播，不按异常自然语言决定恢复或降级。
# 类用途: 表示当前代码不能安全写入更高代际存储。
class StoreSchemaNewerError(RuntimeError):
    code = 'STORE_SCHEMA_NEWER'


# LLM: 持锁的原写入口须在任何替换前检查，不从文件名或展示状态猜代际。
# 函数用途: 校验写者支持的存储代际。
def require_schema_generation(payload: dict, *, supported: int = 1) -> int:
    generation = payload.get('schema_generation', 0)
    if type(generation) is not int or generation < 0:
        raise ValueError('STORE_SCHEMA_INVALID')
    if generation > supported:
        raise StoreSchemaNewerError('STORE_SCHEMA_NEWER')
    return generation
