from __future__ import annotations

from typing import Type

from .alipay import AlipayInboxAdapter
from .base import AdapterSyncOutput, BaseAdapter
from .cmb_mail import CmbMailAdapter
from .qianji import QianjiAdapter
from .wechat import WeChatInboxAdapter

ADAPTER_REGISTRY: dict[str, Type[BaseAdapter]] = {
    "qianji": QianjiAdapter,
    "cmb_mail": CmbMailAdapter,
    "alipay": AlipayInboxAdapter,
    "wechat": WeChatInboxAdapter,
}

__all__ = [
    "ADAPTER_REGISTRY",
    "AdapterSyncOutput",
    "BaseAdapter",
    "QianjiAdapter",
    "CmbMailAdapter",
    "AlipayInboxAdapter",
    "WeChatInboxAdapter",
]
