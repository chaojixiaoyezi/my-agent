# LLM: 此处只定义后台完成信封的共享版本/字段，不管理状态或把自然语言作为机器决策。
# 模块用途: 给会话装配与主模型收口提供同一份公开回执协议标识，避免反向导入执行模块。
CONTRACT_KEY = 'background_public_receipt'
RESULT_SCHEMA = 'background-result.v1'
RECEIPT_FAILURE_CODES = frozenset({
    'BACKGROUND_RECEIPT_CONTRACT_INVALID', 'BACKGROUND_RECEIPT_CONTRACT_DISABLED',
    'BACKGROUND_RECEIPT_PUBLIC_OBLIGATION', 'BACKGROUND_RECEIPT_PUBLIC_UNAVAILABLE',
    'MODEL_RESPONSE_PROVENANCE_MISSING', 'MODEL_RESPONSE_PROVENANCE_MISMATCH', 'MODEL_RESPONSE_PURPOSE_MISMATCH',
})
# LLM: 纯文字最终回复的唯一一次格式修复仍失败时，失败结果以此来源标明 internal_response 存的是模型原文（未核验），
#   只供失败提醒摘录，落盘前还原为空；其它来源的 internal_response 是模型的内部总结，不能公开。
UNVERIFIED_REPLY_SOURCE = 'background_public_receipt_unverified_reply'
# 失败提醒正文：说明原因给人看，错误码只经 error_code 出现一次。
_FAILURE_REASONS = {
    'BACKGROUND_RECEIPT_CONTRACT_INVALID': '本轮回复没有按要求的回执格式输出，未作为通知发出',
    'BACKGROUND_RECEIPT_CONTRACT_DISABLED': '显式公开回执已被配置关闭，本轮没有执行',
    'BACKGROUND_RECEIPT_PUBLIC_OBLIGATION': '本轮仍有必须公开的回复或附件，回复却声明不对外通知，未作为通知发出',
    'BACKGROUND_RECEIPT_PUBLIC_UNAVAILABLE': '本轮回复没有可公开的正文，未作为通知发出',
}


# LLM: 此失败使用已登记code，不赋予重新执行业务的权限；后台宿主沿原scheduler异常收口，内部产出仍在原账。
# 类用途: 将不可交付的完成合同错误交给已有后台失败结算，避免空失败回执被当作待外发而重跑业务。
class BackgroundPublicReceiptError(RuntimeError):
    # LLM: 只允许协议固定错误码，error_code 是唯一机器权威；异常正文只给人看，不重复错误码。
    #   调用方传入的摘录须已净化、有界，并且只来自格式修复失败的模型原文，这里只标明“未经核验”。
    # 函数用途: 保存后台宿主消费的结构化失败原因，并给失败记录与提醒一段可读说明。
    def __init__(self, error_code: str, *, unverified_excerpt: str = ''):
        if error_code not in RECEIPT_FAILURE_CODES:
            raise ValueError('未知后台完成合同错误码')
        self.error_code = error_code
        message = _FAILURE_REASONS.get(error_code, '本轮回复的来源核验未通过，未作为通知发出')
        if unverified_excerpt:
            message += f'；模型原文（未经核验）：「{unverified_excerpt}」'
        super().__init__(message)
