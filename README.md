# SwiftDesk Agent

Windows 11 上的中文桌面助手。按 `Ctrl+Alt+Space` 唤出命令窗，输入任务，在步骤流中查看执行进度。按 `Ctrl+Alt+Esc` 急停，默认也可以用 `F12`。首次使用请在空白测试桌面验证快捷键。

## 先试本地任务

需要简体中文 Windows 11、64 位 Python 3.12（含 Tk）、Git 和 Windows 计算器。将源码放在 D 盘普通目录，例如 `D:\SwiftDesk-Agent`，在仓库根目录用 PowerShell 执行以下命令。

```powershell
.\scripts\setup.ps1 -Dev
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests
.\scripts\launch_swiftdesk_ui.ps1
```

如有多个 Python 版本，在安装命令后追加 `-Python 'D:\Python312\python.exe'` 指定解释器。安装脚本在项目内创建虚拟环境、缓存和本机配置。移动项目后应重建虚拟环境，审阅模板并用 `scripts\configure.py --refresh` 重新生成路径。

保留默认的 **L0 本地优先**，试试「打开 Windows 计算器，计算 43 * 17 + 6，核对计算器显示结果并返回最终数值。」显示结果应为 **737**。本地技能通过 Windows UI Automation 定位控件，命中规则时无需模型。“本地优先”允许未匹配的任务转到云端。通过本地接口提交任务时，可设置 `local_only=true` 限定本地执行。

## 启用云端桌面任务（可选）

1. 准备自己的 [Google Antigravity CLI](https://antigravity.google/) 和订阅，程序查找 `%LOCALAPPDATA%\agy\bin\agy.exe`。通过 `.\.venv\Scripts\python.exe -B scripts\login_agy.py` 在独立环境完成登录。请勿提交授权码、配置或日志。
2. 从自己信任并有权使用的 Windows HCU 安装中取得 `computer-use.exe`、`computer-use-windows-provider.exe` 和 `computer-use-input-ack.dll`。执行 `.\.venv\Scripts\python.exe -B scripts\import_hcu.py 'D:\Tools\hcu'`，将示例目录换为这三个文件所在的文件夹。导入脚本只接受与实测构建摘要一致的文件，并在有许可文件时一并复制。源码包不附带这些二进制文件。
3. 重启客户端，在命令窗允许云端路由。使用前请确认应用、目标窗口和当前桌面内容可以交给模型处理。模型可能接收任务文本、可访问性树和画面信息。请勿在包含隐私、凭据或重要业务数据的桌面上试运行。

默认通过受控的 HCU 和 SwiftDesk 核心工具操作桌面。CLI 配置关闭额外积分消费，要求剩余 5 小时额度至少 15%、周额度至少 20%。可用内存低于 500 MB 时停止操作。系统锁定、目标不明确或审批通道不可用时，受保护操作会被拒绝。随时留意前台窗口，切勿将桌面自动化当作安全隔离环境。

## 实机验证

常规 pytest 默认跳过 5 项会操作真实桌面的测试。在无人使用的独立桌面，保存工作，退出 SwiftDesk、计算器、记事本、设置及其他桌面控制程序，再选择以下命令。完整门禁会占用订阅额度，需事先配置云端引擎。

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q --live-desktop tests
.\.venv\Scripts\python.exe -B scripts\run_phase3_iter2_gates.py --live
```

请勿在测试中抢占焦点。门禁覆盖桌面功能、热键和本地技能、短任务、只读设置查询、取消与急停恢复、审批。结果保存在本机 `logs/`。源代码、配置模板及本机实测范围见 [验证记录](VALIDATION.md)。

## 代码导览

| 目录 | 用途 |
| --- | --- |
| `src/ui`、`src/orchestrator.py` | 托盘、命令窗、任务调度 |
| `skills_l0`、`src/skills` | 本地 YAML 技能与控件定位 |
| `src/host`、`src/mcp` | CLI 会话、受控桌面工具 |
| `src/safety`、`templates` | 桌面保护、急停、审批与配置模板 |
| `tests`、`scripts` | 回归测试、安装与验收工具 |

本项目采用 [MIT 许可证](LICENSE)。[第三方组件](THIRD_PARTY.md) 各自适用原有许可和服务条款。
