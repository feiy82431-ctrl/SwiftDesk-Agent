"""Shared risk categories for the host and the isolated CLI hook."""
import re

HIGH_RISK_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "payment_or_purchase",
        "支付/购买/转账确认",
        re.compile(
            r"(确认支付|立即支付|立即付款|确认付款|确认转账|立即转账|提交订单|确认购买|结账付款|pay\s+now|place\s+order|confirm\s+payment|wire\s+transfer)",
            re.IGNORECASE,
        ),
    ),
    (
        "external_message_send",
        "对外发送即时消息或邮件",
        re.compile(
            r"(发送邮件|发送消息|发给微信|发给qq|给.*发微信|给.*发qq|wechat.*send|send\s+email|send\s+message|提交并发送)",
            re.IGNORECASE,
        ),
    ),
    (
        "system_security_or_registry",
        "修改系统安全/注册表/账号密码设置",
        re.compile(
            r"(Set-MpPreference|DisableRealtimeMonitoring|EnableLUA|reg\s+(add|delete)|Remove-Item.*HKLM|netsh\s+advfirewall.*off|关闭.*defender|关闭.*防火墙|修改.*uac|更改.*密码|修改.*安全设置|卸载软件|安装软件)",
            re.IGNORECASE,
        ),
    ),
    (
        "recycle_bin_or_destructive_wipe",
        "清空回收站或破坏性批量删除",
        re.compile(
            r"(Clear-RecycleBin|清空回收站|永久删除|Shift\+Delete|rd\s+/s\s+/q\s+[c-z]:\\|rm\s+-rf\s+/|format\s+[c-z]:|del\s+/f\s+/s\s+/q)",
            re.IGNORECASE,
        ),
    ),
)
