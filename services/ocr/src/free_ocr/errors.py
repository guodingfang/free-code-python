"""错误类型与错误码。

与 Java 侧的约定：
  * 422 / code=1001：请求体非法、base64 解码失败、图片无法识别尺寸
  * 413 / code=1001：字节数或像素数超限
  * 429 / code=1200：并发已满（立即失败，不排队）
  * 503 / code=1203：引擎未就绪 / 推理异常（可重试）
  * 401 / code=1002：内部令牌缺失或不匹配

``detail`` 只放尺寸、异常类型这类诊断信息，绝不携带图片内容或识别文本。
"""

from __future__ import annotations


class ApiError(Exception):
    """带 HTTP 状态码与业务 code 的异常，由 main 里的异常处理器统一序列化。"""

    def __init__(self, status_code: int, code: int, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail


class EngineUnavailable(ApiError):
    """引擎未就绪：模型加载中、加载失败、依赖缺失或引擎被配置为 none。"""

    def __init__(self, detail: str = "") -> None:
        super().__init__(503, 1203, "OCR 引擎未就绪，请稍后重试", detail)


def bad_request(message: str, detail: str = "") -> ApiError:
    """422 / 1001：请求体或图片本身有问题。"""

    return ApiError(422, 1001, message, detail)


def payload_too_large(detail: str = "") -> ApiError:
    """413 / 1001：字节数或像素数超过配置上限。"""

    return ApiError(413, 1001, "图片超过服务端限制", detail)


def too_many(max_concurrency: int) -> ApiError:
    """429 / 1200：并发位已满。"""

    return ApiError(
        429,
        1200,
        f"OCR 并发已满（上限 {max_concurrency}），请稍后重试",
        "并发已满",
    )


def unauthorized(detail: str = "") -> ApiError:
    """401 / 1002：内部令牌校验失败。"""

    return ApiError(401, 1002, "内部鉴权失败", detail)
