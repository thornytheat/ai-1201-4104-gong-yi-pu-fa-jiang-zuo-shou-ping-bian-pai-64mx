"""回执续签模块：旧首屏回执按当前目录版本逐场次续签换发。"""

from .service import renew_receipt

__all__ = ['renew_receipt']
