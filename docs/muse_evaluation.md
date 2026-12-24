# Muse 与本地视觉模型接入评估

本轮保留 Google 和 L0 为实际执行路径。Muse 与本地推理后端均处于离线状态。没有申请 API 密钥、绑定支付方式、启用试用、传输任务或下载权重。下表区分产品说明、适配器测试和设备实测。

## 费用和授权

| 问题 | 结论与证据 |
| --- | --- |
| 免费个人版是否可用 | [Meta 帮助中心](https://www.meta.com/help/subscriptions/1021145227643680/)说明个人助手有免费限额。没有核实这些限额可以授权 Muse Code、CI 或 Model API 使用。 |
| CLI 怎么计费 | [身份与账单](https://dev.meta.ai/docs/muse-code/auth)列出按量和订阅两种方式。CLI 会优先使用环境中的 API 密钥，其次为已存储的密钥，再使用浏览器登录。浏览器登录本身无法保证零额外费用。 |
| 订阅能否复用 | [Muse Code 订阅](https://dev.meta.ai/docs/muse-code/subscriptions)有独立的五小时和周限额，可通过 `muse usage` 查询。自动关联的凭据只可用于该 CLI，额外 API 密钥按量收费。未确认本机有对应权益。 |
| 开发者免费额度 | [官方定价](https://dev.meta.ai/docs/pricing-rate-limits)按输入、缓存和输出等计价。未找到所有账户都可获得且不会转入付费的开发者额度。促销、地区、账户专属试用均未核实。 |
| 数据和分发 | 订阅的 Contributor 模式默认可能开启，涉及训练数据使用。离线预览明确要求关掉该模式。根据 [服务条款第 2、3 节](https://dev.meta.ai/legal/terms-of-service)，可在满足条款前提下开发集成，不能把 Meta 可下载组件并入产品，也不能移用订阅凭据。压缩包只含本项目原创适配代码。接通前须核对账户设置、地区和适用条款。 |

## 版本与能力核实

[Windows 安装器](https://dev.meta.ai/install.ps1)引用的官方稳定通道本次返回 1.5.5-R11585.1，与[发行记录](https://dev.meta.ai/docs/muse-code/changelog)中的 1.5.5 一致。仅读取公开版本清单。当前 PATH 未找到 muse，未运行安装器。没有验证账户可选模型列表。

| 候选 | 官方资料可确认的范围 | SwiftDesk 验证 |
| --- | --- | --- |
| [Muse Ember 1.1](https://dev.meta.ai/docs/muse-ember) | `muse-ember-1.1`，亦列出 1.0，支持图像、文本、音视频、PDF 和工具任务 | 受限参数与拒绝执行逻辑通过离线测试。高频执行、中文、截图定位、控件树及连续纠错性能未验证 |
| [Muse Spark 1.3](https://dev.meta.ai/docs/muse-spark) | `muse-spark-1.3`，亦列出 1.2 和 1.1，面向多步工具调用 | 复杂任务候选。CLI 文档仍列 1.2 为默认值，不能从 API 版本推断账户实际可用版本 |
| [Muse Wonder](https://dev.meta.ai/docs/muse-wonder) | `muse-wonder-1.0`，官方[桌面操作示例](https://dev.meta.ai/docs/computer-use)面向 Responses API，由应用负责执行、截图和安全 | 没有将其专用 computer 工具能力外推至 Ember 或 Spark |
| [Muse Glimmer 1.5](https://dev.meta.ai/docs/muse-glimmer) | 30B 稠密多模态，支持 INT4 和 NVFP4，权重采用 Apache 2.0 | 现有显存不够，未下载 |
| [Muse Spark Open](https://dev.meta.ai/docs/muse-spark-open) | 开放权重的独立模型。官方列举 NVFP4 权重约 537 GB | 排除本机部署 |

## 工具链和接入决策

[Muse Code](https://dev.meta.ai/docs/muse-code)支持原生 Windows，初次初始化沙盒可能需要 UAC。Windows 暂无会话间消息功能。[非交互执行和扩展](https://dev.meta.ai/docs/muse-code/extending)支持 `muse exec --json`、MCP stdio、工具集选择、钩子和 `--session-id`。exec 每次执行后退出，恢复会话指延续上下文，不能据此推断与 agy 相同的常驻 stdin 模式。JSONL 是事件流，逐 token 响应尚未实测。

离线适配器为 3 个型号生成[受限命令参数](https://dev.meta.ai/docs/muse-code/configuration)，检查会话标识、工具名和用量事件标记。[权限选项](https://dev.meta.ai/docs/muse-code/permissions)选择 untrusted、关闭自动判审、限制网络。没有运行 CLI，预览的工具清单尚未加载为实际授权。不能用退出码或模型自述代替 UIA 验证。若账户具备可证明的零超额订阅，还须先验证以下条件。

1. 独立 D 盘配置、官方身份与用量检查。拒绝按量密钥、未知计费和不明确的训练设置。
2. 验证 CLI 沙盒允许受控 MCP 启动且不能调用未授权工具。保留现有 HCU 代理、审批、锁屏和急停机制。遇到必须人工批准的操作就停止。
3. 在空白测试工作区验证实际 JSONL 事件、取消和费用字段。先做离线回放，再按与 Google 相同的任务、初始环境、验证器和轮次对照。清理表达不确定的副作用前禁止换供应商重试。

## 本机资源

本次 `nvidia-smi` 读到 RTX 5060 Laptop GPU 总显存 8151 MiB、可用 5738 MiB。同一时段 Windows 报告物理内存约 15.61 GiB、可用约 2.50 GiB。资源会波动。检测到 Ollama 命令，未发现运行中的推理进程，没有启动服务或访问项目外的模型库。

30B 参数按理想 4 位存放，单权重下界为 15 GB，约 13.97 GiB。还需量化元数据、运行缓冲、视觉编码器和 KV 缓存。根据本机余量不宜尝试全显存或 CPU 卸载。后续可先比较 [Qwen3-VL-2B-Instruct](https://huggingface.co/Qwen/Qwen3-VL-2B-Instruct) 与 [SmolVLM2-500M](https://huggingface.co/HuggingFaceTB/SmolVLM2-500M-Video-Instruct)，只测试裁剪图分类和只读校验。两张模型卡均标注 Apache 2.0。按名义参数量推算的 4 位权重下界约为 1 GB 和 0.25 GB，不能代表实际下载、运行峰值或速度。本轮推理速度、耗电与任务准确度均未验证。
