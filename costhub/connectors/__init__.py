# -*- coding: utf-8 -*-
"""第一层：数据源连接器包。

导入本包即完成全部内置连接器注册。注册表见 ``costhub.connectors.base.CONNECTORS``。

内置连接器：
    aliyun_bailian  阿里云百炼（Model Studio OpenAPI）
    deepseek       DeepSeek 开放平台
    openai         OpenAI（用量 API / 后台 CSV）
    aws            AWS Cost Explorer
    stripe         Stripe 用量与账单
    saas           SaaS 订阅（手工账单 / CSV）
    volcengine     火山引擎账单（ListBillDetail）
    tencent_cloud  腾讯云账单（DescribeBillDetail）
"""

from .base import (  # noqa: F401
    BaseConnector,
    CONNECTORS,
    CONNECTOR_ALIASES,
    create_connector,
    get_connector_class,
    list_connectors,
    register,
)
from ..core.errors import ConnectorError  # noqa: F401

# 触发注册（顺序即 README 里的展示顺序）
from . import aliyun_bailian  # noqa: F401,E402
from . import deepseek  # noqa: F401,E402
from . import openai  # noqa: F401,E402
from . import aws  # noqa: F401,E402
from . import stripe  # noqa: F401,E402
from . import saas  # noqa: F401,E402
from . import volcengine  # noqa: F401,E402
from . import tencent_cloud  # noqa: F401,E402


__all__ = [
    "BaseConnector",
    "ConnectorError",
    "CONNECTORS",
    "CONNECTOR_ALIASES",
    "create_connector",
    "get_connector_class",
    "list_connectors",
    "register",
    "aliyun_bailian",
    "deepseek",
    "openai",
    "aws",
    "stripe",
    "saas",
    "volcengine",
    "tencent_cloud",
]
