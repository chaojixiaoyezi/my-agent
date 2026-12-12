class WorkflowTemplateError(ValueError):
    def __init__(self, code, *, field_path='', details=None, next_action='修正模板后从原包重新取得完整source_ref，再用新的Owner工作流ID保存。'):
        self.code = code
        self.details = {'error_code': code, 'field_path': field_path, **(details or {}),
            'effect_outcome': 'not_started', 'next_action': next_action}
        super().__init__(code)
