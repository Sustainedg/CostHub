# -*- coding: utf-8 -*-
"""统一异常类型。

四层共用一个异常基类，方便上层统一捕获；每层再各自派生具体异常，
这样「连接器失败」和「标准化失败」在日志里能被一眼区分。
"""

from __future__ import annotations


class CostHubError(Exception):
    """所有 costhub 异常的基类。"""


class ConnectorError(CostHubError):
    """第一层：连接器失败（凭证、网络、接口返回错误、限流等）。"""


class CredentialError(ConnectorError):
    """第一层：账号凭证解析失败（缺少配置、环境变量或凭证文件不可读等）。"""


class NormalizationError(CostHubError):
    """第二层：标准化失败（时间无法解析、金额非法、币种未知等）。"""


class HubError(CostHubError):
    """第三层：费用管理中心失败（落库、去重、对账、归档等）。"""


class IntegrationError(CostHubError):
    """第四层：业务出口失败（推送、导出、对接外部系统等）。"""


class AuthError(CostHubError):
    """认证 / 账户管理失败（口令校验、会话、用户名重复等）。"""


class SettingsError(CostHubError, ValueError):
    """系统设置校验失败（配置值非法、账号或输出端配置错误等）。"""


__all__ = [
    "CostHubError",
    "ConnectorError",
    "CredentialError",
    "NormalizationError",
    "HubError",
    "IntegrationError",
    "AuthError",
    "SettingsError",
]
