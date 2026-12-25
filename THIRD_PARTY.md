# 第三方组件与发布边界

SwiftDesk Agent 的 MIT 许可适用于本仓库原创代码。依赖按各自条款提供。本次发行仅提供源码、配置模板、安装脚本和汇总资料，不再分发下列软件的安装包、权重、二进制程序或凭据。

## 可选服务与公开网页

- [智谱开放平台](https://docs.bigmodel.cn/)选章功能由用户自行启用，适用平台服务条款和当时的价格。基准脚本可单独测试智谱或 [Groq](https://console.groq.com/docs/overview)。未捆绑任何服务密钥、SDK、模型或使用额度。
- 网页助手按请求访问 [Python 中文教程](https://docs.python.org/zh-cn/3/tutorial/index.html)和 [Selenium 练习表单](https://www.selenium.dev/selenium/web/web-form.html)。发行包未附带第三方网站的 HTML 快照。

## 外部运行时

- [Microsoft Hybrid Computer Use](https://github.com/microsoft/Hybrid-Computer-Use) 由使用者自行安装。本仓库实现受控的 [MCP 集成](https://github.com/microsoft/Hybrid-Computer-Use/blob/main/docs/MCP.md)。导入工具比对已测试构建的 SHA-256，摘要不能证明文件来源或签名。请保留组件自带的 LICENSE 与 THIRD_PARTY_NOTICES。
- [Google Antigravity](https://antigravity.google/) 的 CLI、账号和订阅由使用者自行准备，遵循官方服务和数据处理条款。
- [Microsoft Edge](https://www.microsoft.com/edge) 使用本机已安装的浏览器。测试创建独立临时配置，不分发浏览器。
- Muse 适配器处于离线状态，未包含 Meta CLI、SDK 或权重。启用前需核对[服务条款](https://dev.meta.ai/legal/terms-of-service)和[接入说明](docs/muse_evaluation.md)。
- CUA Driver 兼容配置仅供独立实验。本包不分发驱动或外部技能库，自动云端执行只使用受控 HCU。

## Python 依赖

安装清单见 [requirements.txt](requirements.txt) 和 [requirements-dev.txt](requirements-dev.txt)。新增直接和间接依赖的声明许可证来自本次安装包的 METADATA。以后若分发轮子或二进制，还需检查其中捆绑的库和相应通知要求。

| 依赖 | 声明许可 |
| --- | --- |
| [openpyxl](https://pypi.org/project/openpyxl/)、[et-xmlfile](https://pypi.org/project/et-xmlfile/)、[python-docx](https://pypi.org/project/python-docx/) | MIT |
| [pypdf](https://pypi.org/project/pypdf/)、[lxml](https://pypi.org/project/lxml/) | BSD-3-Clause |
| [defusedxml](https://pypi.org/project/defusedxml/) | PSFL |
| [playwright](https://pypi.org/project/playwright/) | Apache-2.0 |
| [greenlet](https://pypi.org/project/greenlet/) | MIT AND PSF-2.0 |
| [typing_extensions](https://pypi.org/project/typing-extensions/) | PSF-2.0 |

原有依赖包括 [comtypes](https://pypi.org/project/comtypes/)、[mss](https://pypi.org/project/mss/)、[Pillow](https://pypi.org/project/pillow/)、[psutil](https://pypi.org/project/psutil/)、[PyYAML](https://pypi.org/project/PyYAML/)、[uiautomation](https://pypi.org/project/uiautomation/) 和 [pytest](https://pypi.org/project/pytest/)。请以各版本的许可证文件为准。
