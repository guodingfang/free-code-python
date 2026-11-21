from typing import Any


class AgentApiError(Exception):
    """业务异常。

    ``status_code`` 是**语义**上的 HTTP 类别（401/404/429…），只用于日志与测试
    表达「这是什么类别的错误」，**不驱动响应状态**：平台的其它服务（Java）
    一律返回 HTTP 200，业务成败只看 ``body.code``，本服务在 ``main.py`` 的异常
    处理器里做了同样的收敛。

    保留这个字段而不是删掉，是因为「未认证」「资源不存在」「并发超限」在日志与
    告警里需要可区分的类别；把它压成一个 code 会丢掉这个信息。
    """

    def __init__(self, status_code: int, code: int, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


def ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "ok", "data": data}


def fail_data(code: int, message: str, data: Any = None) -> dict[str, Any]:
    return {"code": code, "message": message, "data": data}
