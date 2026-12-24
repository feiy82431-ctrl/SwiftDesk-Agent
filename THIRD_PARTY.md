# 第三方组件

SwiftDesk Agent 的 MIT 许可适用于本仓库的原创代码。以下组件需另外安装，原作者保留各自的版权。

- [Microsoft Hybrid Computer Use](https://github.com/microsoft/Hybrid-Computer-Use) 提供 Windows 桌面控制能力，参见 [MCP 文档](https://github.com/microsoft/Hybrid-Computer-Use/blob/main/docs/MCP.md)。本项目只提供集成代码。导入脚本的 SHA-256 值来自在开发机上测试的 Windows 构建，用于识别相同文件，不能证明来源或签名。请保留组件自带的 LICENSE 和 THIRD_PARTY_NOTICES。
- [Google Antigravity](https://antigravity.google/) 的 CLI、账号和订阅由使用者自行准备。请参阅其服务条款及数据使用说明。
- Python 依赖见 [运行清单](requirements.txt) 和 [开发清单](requirements-dev.txt)。包括 [comtypes](https://pypi.org/project/comtypes/)、[mss](https://pypi.org/project/mss/)、[Pillow](https://pypi.org/project/pillow/)、[psutil](https://pypi.org/project/psutil/)、[PyYAML](https://pypi.org/project/PyYAML/)、[uiautomation](https://pypi.org/project/uiautomation/) 和 [pytest](https://pypi.org/project/pytest/)。请查看所安装版本的许可文件。
- 源码中的 CUA Driver 兼容配置用于单独的实验环境。仓库不分发该驱动、外部技能库、模型、浏览器、日志或任何账号数据。实机验收使用 HCU，未验证其他驱动在当前版本上的表现。
