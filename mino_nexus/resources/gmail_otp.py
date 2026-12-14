from __future__ import annotations

import re
from typing import Any

OTP_CODE_RE = re.compile(r"\d{4,8}")


class OtpError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code or "otp_failed")
        self.message = message or self.code
        super().__init__(self.message)


class NodeUnavailable(OtpError):
    def __init__(self, message: str) -> None:
        super().__init__("otp_node_unavailable", message)


def fetch_otp(**_kwargs: Any) -> dict[str, Any]:
    raise NodeUnavailable("Scout Gmail 插件已下线，请配置账号固定验证码或使用原生邮件集成")
