# SwiftDesk Agent · Windows 11 中文桌面助手

用中文打字或按 **F8** 说一句话，SwiftDesk 就能操作 Windows 应用、核对结果，也能帮你整理办公文件。常用指令可以完全在本机运行，无需模型订阅。

[下载 v0.2.0-rc.4 源码包](https://github.com/feiy82431-ctrl/SwiftDesk-Agent/releases/download/v0.2.0-rc.4/SwiftDesk-Agent-v0.2.0-rc.4.zip) · [查看预发布说明](https://github.com/feiy82431-ctrl/SwiftDesk-Agent/releases/tag/v0.2.0-rc.4) · [RC4 网页实测](docs/hybrid_web.md) · [MIT 许可](LICENSE)

## 一句话连做三项网页操作

> 网页助手，测试表单，勾选默认复选框，再选中默认单选框，再下拉选二

按 **Enter**，SwiftDesk 会在独立的无界面 Edge 中打开 [Selenium 练习页](https://www.selenium.dev/selenium/web/web-form.html)。它先检查三个控件，再逐项设置并核对，最后显示实际更改数。整个过程无需模型密钥，也不会提交表单。下图是 RC4 客户端首次启动 Edge 的实测结果，前台窗口信息已隐藏。

![RC4 在 Selenium 练习页完成复选、单选和下拉选择，回读并验证三项结果](docs/screenshots/web.png)

| 想试的功能 | 操作 |
| --- | --- |
| 完全离线 | 点 **网页演示** 填入三个操作，按 **Ctrl+Enter**。在同一页面重复执行，第二次应显示“实际更改 0 项”。 |
| 核对刚才的公开表单 | 留在同一会话，30 秒内输入 `网页助手，测试表单，核对已选`，按 **Enter**。 |
| 直接打开教程 | 输入 `网页助手，打开 Python 教程的数据结构`，按 **Enter**。本地代码点击目录链接并核对标题、正文和网址。 |
| 按问题找章节 | 确认[智谱官方价格](https://docs.bigmodel.cn/cn/guide/start/pricing)后，在 **智谱设置** 输入标准密钥。试试 `网页助手，Python 如何捕获程序报错`。 |

网页助手仅开放 Selenium 练习表单和 Python 中文教程的指定页面。它不会接管个人标签页。智谱轻量仅用于选择教程章节。请只输入公开问题，勿把密钥写入指令栏。详见[混合路由与实测报告](docs/hybrid_web.md)和[自建离线表单](docs/dom_and_free_models.md)。

## 本地办公与桌面操作

以下三张截图来自 RC3，RC4 保留了这些操作。

### 一句话核对一批采购资料

> 办公沙盒「采购」统计文件，再核对PDF页数，再汇总Excel金额

这次演示用的是 5 份样例文件。SwiftDesk 找到一份 3 页的 PDF，读取 Excel 中的 3 笔明细，算出合计 **19.55 元**。下方的执行记录展示了每一步和最后的核对结果。

![SwiftDesk 命令执行窗口中，采购资料完成统计、PDF 核页和 Excel 金额汇总](docs/screenshots/office.png)

### 第一次试用，先让它操作计算器

按 **Ctrl+Alt+Space** 唤出窗口，输入“算一下四十三乘以十七加六”，按 **Ctrl+Enter** 仅在本机执行。SwiftDesk 会启动 Windows 计算器，操作按钮，读回并核对显示的 **737**。即使界面选中了云端模型，本次也不会调用它。

![SwiftDesk 操作 Windows 计算器，经启动、确认窗口、计算及读回四步得到 737](docs/screenshots/calculator.png)

### 从任务历史再次执行

在“任务历史与草稿”里选中同一会话中的记录，点“填入选中指令”，可以先修改再提交。图中还演示了查找明细、生成 Word 汇总和分类归档。归档会保留原件。

![任务历史中有五条已完成的本地任务，选中指令后可填回输入框](docs/screenshots/history.png)

**随时停止**　按 **Ctrl+Alt+Esc** 急停，默认也可按 F12。听写只填入草稿，请核对后提交。普通回车在本地技能未匹配时可能使用已配置的云端模型。首次体验建议使用测试文件和空白测试桌面。

## 快速启动

准备 64 位 Python 3.12（含 Tk）、Git、系统 Edge 和 Windows 计算器。将发行包解压到 D 盘普通目录，在项目根目录用 PowerShell 执行以下命令。

```powershell
.\scripts\setup.ps1 -Dev
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests
.\scripts\launch_swiftdesk_ui.ps1
```

多个 Python 版本并存时可在安装命令后追加 `-Python 'D:\Python312\python.exe'`。安装脚本在项目里创建虚拟环境、缓存目录和本机配置，依赖从 PyPI 安装。移动项目后需重新建立虚拟环境，检查模板后用 `scripts\configure.py --refresh` 更新路径。发行包没有另外打包 Python 或第三方程序。

## 语音输入与快速操作

在「命令执行」页点击 **语音 F8**，或按一下 **F8**，看到「正在听」后说一句话。停顿后会自动填入文字。核对后按回车执行，按 Esc 可取消听写。仍可直接打字。听写使用本机微软简体中文识别器，无需模型订阅。文字提交后，未匹配本地技能的普通任务可能发往云端。

保持「L0 本地优先」开启，试试「打开计算器」「算一下四十三乘以十七加六」「打开记事本输入会议安排」「切换到 Excel」。同一应用有多个窗口时需手动选择。详见[支持范围与响应时间实测](docs/voice_speed.md)。

## 先用本地技能

勾选 **L0 本地优先**，输入下面的指令。

> 打开 Windows 计算器，计算 43 * 17 + 6，核对计算器显示结果并返回最终数值。

按键与结果核对在真实计算器中完成，预期返回 **737**。命中 L0 时无需模型。普通任务未命中可转云端，通过本地接口提交时可传 `local_only=true` 限定本地。办公沙盒指令不会转到云端。

### 仅本地执行与窗口操作

用 **Ctrl+Enter** 或点 **仅本地**，本次只尝试已启用的本地技能。没有匹配时直接提示。普通回车仍遵循原来的模型选择与本地优先设置。F8 听写后请先核对文字。

- 试试“打开计算器并最大化”“把计算器最小化”“切回计算器”“还原计算器”。
- 计算器、记事本、文件资源管理器、Edge、Word 和 Excel 均支持调整唯一匹配窗口。后三种只操作已打开的窗口。单独调整窗口不会启动应用。
- 需要多项只读结果时，可以输入“办公沙盒「采购」统计文件，然后核对PDF页数，再汇总Excel金额”。最多合并四个不同的只读操作，共用一次文件清单。

### 办公沙盒

将测试文件放入 `sandbox_test\office\采购\`。可用下面的指令试运行。

| 指令 | 准备材料与输出 |
| --- | --- |
| 办公沙盒「采购」列出文件 | 列出受支持的顶层文件 |
| 办公沙盒「采购」统计文件 | 统计支持的文件数量、总字节和类型 |
| 办公沙盒「采购」查找文件「明细」 | 按文件名查找，不区分英文大小写 |
| 办公沙盒「采购」查找重复文件 | 逐字节比较内容，仅列出重复组 |
| 办公沙盒「采购」汇总Excel金额 | 只读金额合计，不生成 Word |
| 办公沙盒「采购」创建文件夹「一月」 | 在已有案例下创建一级子目录，已有内容保持不变 |
| 办公沙盒「采购」分类归档并编号副本 | 创建按扩展名分类、带序号的副本，保留原件 |
| 办公沙盒「采购」汇总Excel到Word | 一本单表 xlsx，首行两列为“项目”“金额”。生成并回读“汇总.docx” |
| 办公沙盒「采购」核对PDF页数 | 汇总未加密 PDF 的页数 |
| 办公沙盒「采购」用Edge对比网页 | 准备 2 至 6 个静态 HTML，每个含 main、h1、p。用隔离 Edge 读取各页标题和首段 |
| 办公沙盒「采购」整理办公资料 | 核对 PDF、生成汇总、分类归档并复查输入。中断后可以重交同一指令 |

仅使用可信测试文件。目标冲突或归档清单变化会停止操作。不要在正在处理的目录中改动输入。实测边界和约束见[架构说明](docs/architecture_v02.md)。

## 模型及安全

- 桌面默认 **Helium**。可手选 Hydrogen、Helium、Neon 或自动分层。命中本地技能时优先本地。Muse 和本地视觉模型仅完成离线适配，不能发起推理。详见 [Muse 评估](docs/muse_evaluation.md)。
- **智谱轻量** 为可选功能，使用固定的 `glm-4-flash-250414`。只把指定的中文问题发给智谱，断开、退出或最长 8 小时后结束本地会话。启用后自动切换到自动分层。
- 通用云端桌面操作可选。需要自己的 [Google Antigravity CLI](https://antigravity.google/) 订阅和受支持的 Windows HCU。CLI 预期位于 `%LOCALAPPDATA%\agy\bin\agy.exe`。通过 `.\.venv\Scripts\python.exe -B scripts\login_agy.py` 在项目隔离目录内完成官方登录。
- 从有权使用的 HCU 安装中取得 `computer-use.exe`、`computer-use-windows-provider.exe` 和 `computer-use-input-ack.dll`。运行 `.\.venv\Scripts\python.exe -B scripts\import_hcu.py 'D:\Tools\hcu'`，指定上述文件所在目录。脚本核对已测试构建摘要。重启客户端后再提交云端任务。
- `useG1Credits=false`。Google 逐轮核对五小时剩余至少 15%、周剩余至少 20%。可用物理内存低于 500 MiB 会停止任务。高风险审批、锁屏保护、焦点校验和急停保留。暂停在安全检查点生效，人工接管会取消任务并收起悬浮窗。中止后请核对已发生的操作。
- 只在允许模型处理当前任务及桌面信息的环境中使用。云端可能接收控件树、图像和任务内容。避免处理凭据、私人聊天、支付或重要文件。客户端历史仅持久化元数据，本地 CLI 的会话和日志也需妥善保管，勿公开提交。

## 验收

普通 pytest 默认跳过 5 项独占桌面测试。保存工作，关闭待测应用和其他控制器，确保前台无人操作。下列命令逐条单独运行。后两项需要官方订阅，消耗额度。

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q --live-desktop tests
.\.venv\Scripts\python.exe -B scripts\measure_office.py --rounds 3 --edge --soak-seconds 300
.\.venv\Scripts\python.exe -B scripts\run_phase3_iter2_gates.py --live
.\.venv\Scripts\python.exe -B scripts\measure_models.py --live --settings-pairs
```

- [RC4 网页操作与智谱选章实测](docs/hybrid_web.md)
- [RC3 本机响应与办公实测](docs/local_speed.md)
- [RC2 听写与桌面速度实测](docs/voice_speed.md)
- [RC1 实测记录与未验证项目](VALIDATION.md)
- [候选版本说明](RELEASE_NOTES.md)
- [第三方组件](THIRD_PARTY.md)与 [MIT 许可](LICENSE)

所有源代码和配置模板均在发行包内。真实测试材料、账号和历史日志不随包发布。
