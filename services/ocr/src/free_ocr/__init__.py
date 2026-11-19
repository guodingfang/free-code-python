"""free-ocr：把图片字节变成文本/行/置信度的无状态 OCR 推理服务。

设计约束（与 free-knowledge 的边界）：
  * 不连数据库、不写磁盘、不发外部网络请求、不感知文档/用户/权限；
  * 日志只记录字节数、像素、耗时、行数与失败原因类型，永不记录图片内容或识别文本；
  * 引擎层与 HTTP 层解耦，便于测试注入 FakeEngine，也便于在 rapidocr/paddleocr/none
    之间切换而不改契约。
"""

from free_ocr.config import Settings, get_settings

__all__ = ["Settings", "__version__", "get_settings"]
__version__ = "0.1.0"
