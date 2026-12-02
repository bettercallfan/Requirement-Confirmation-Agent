# 本地 AutoGLM 回复解析与失败处理

## V100 / vLLM 0.12 的模型输出异常

GLM 使用 GPT-J 风格的 MRoPE。当前环境的 CUDA MRoPE 路径忽略
`is_neox_style=False`，会把位置编码按错误方式旋转，推理仍能返回但内容异常。
同组张量实测最大误差约 5.99；禁用该算子的 CUDA 实现后，与原生实现误差为 0。
上游记录：[vLLM issue #49290](https://github.com/vllm-project/vllm/issues/49290)。

在现有启动命令末尾添加：

```bash
--compilation-config '{"custom_ops":["all","-rotary_embedding"]}'
```

保留 FP16、文本 TRITON_ATTN、视觉 TORCH_SDPA。
不要用 `--chat-template-content-format openai` 替代当前的 `string`；原始模板的
system 分支按字符串处理，该改动会把 system 消息渲染成列表的文字表示。
对照测试中，单纯去掉图片后的换行也没有解决输出异常。

`gui_executor/scripts/start_autoglm_v100.sh` 集中了此环境的启动参数。
在已分配的 GPU 节点、激活兼容的模型环境后，从仓库根目录运行：

```bash
export AUTOGLM_MODEL_PATH="/absolute/path/to/AutoGLM-Phone-9B"
bash gui_executor/scripts/start_autoglm_v100.sh 8000
```

集群重新分配节点后，运行需求 Agent 的机器上，`GUI_BASE_URL` 必须指向实际模型节点和端口。

## 客户端协议与失败处理

本地 vLLM 的 AutoGLM 调用默认携带 `skip_special_tokens=false`，保留
`<think>` / `</think>` / `<answer>` 边界。只解析思考结束后的最终动作，
思考中的 `finish(...)` 和动作示例不会被执行。`</answer>` 被服务端当作
EOS 消耗而未返回是正常情况。

云端接口若明确拒绝 `skip_special_tokens` 参数，可给 Open-AutoGLM 的
`main.py` 添加 `--no-preserve-special-tokens`；通过 Python 调用时设置
`ModelConfig(preserve_special_tokens=False)`。本地 vLLM 应保留默认值。
没有标签的旧接口仍可返回单条完整动作；含多个动作的歧义回复会报错。

`do(...)` 和 `finish(...)` 必须是完整的单个调用，参数仅接受字面量。
缺少应用名或非法坐标等动作格式问题不会直接执行；完整回复的格式失败可纠正一次，规则见下文。
截断回复、连接中断等情况仍按原有错误路径停止执行。
解析错误和动作执行错误不会再被转换成 `finish`。

首轮只有 `finish(message="完成")` 等空泛完成语时，不执行手机动作，
并报告尚未核实；首轮返回包含具体观察结果的结束报告仍可接受。
合法 `finish` 表示模型结束执行，不能据此认定打车报价已验证。

Android/HarmonyOS 的 `PhoneAgent.run()` 在模型、设备、动作失败或达到步数上限时
抛出 `AgentRunError`，`step()` 返回 `success=False, finished=True`。
命令行单任务调用失败退出码为 1；正常结束为 0。调用方仍须检查实际页面及日志。
思考内容在完整回复接收、边界确认后统一打印。

## 思考显示和原始回复记录（2026-10-27）

本轮返回的思考文本完整打印，不受历史裁剪影响；若没有可展示的思考文本，明确显示
“本轮模型未返回可展示的思考文本，已收到回复，继续检查动作”。这是一条程序提示，
不会写成模型思考，也不能据此保证模型每轮都会生成 `<think>` 内容。
被页面检查拒绝或要求重试时，终端会打印检查状态和具体原因，而非只留下性能指标。

带打车任务的 `PhoneAgent` 自动把响应保存到本次执行目录的
`model_responses/response_序号_随机编号.json`。内容包含 `raw_content`、
独立 `reasoning_content`、解析出的 `thinking`/`action`、`finish_reason`、阶段和异常类型。
`reasoning_content` 和字符串形式的 `reasoning` 字段均支持。日志里的动作是模型提议，
是否执行以页面检查记录和实际动作结果为准。

正常响应、长度截断、解析失败，以及可捕获的断流/请求失败都会写记录。失败时保留已收到的部分，
不把错误响应当成完成。强杀进程可能来不及保存最后一轮。响应日志不保存请求消息、截图、
API 密钥或异常原文；目录默认0700，文件0600。写日志失败会明确提示。

交互模式的近期助手历史恢复 `<think>...</think><answer>...</answer>` 格式。
保留原任务及最近最多六条后续消息；最近两条助手思考默认各保留至多1000字符，
更早思考至多160字符，历史文字总预算默认2400字符。超额先缩短较早思考，再整条移除旧消息；
不截断或改写动作，当前截图和核验反馈保留。完整原文始终以响应日志为准。
这些是历史字符预算，不是精确多模态 token 计数，不能保证任意任务均适配8192上下文。

## 无标签、同一行最终动作兼容（2026-10-27）

兼容真实返回格式：`让我点击关闭按钮（X）。do(action="Tap", element=[499,714])`。
没有思考/答案标签时，在引号和反引号之外查找动作；只有一个候选，且从该位置到回复末尾
能通过原有严格字面量动作校验，才分离前面的解释与最终动作。说明和动作之间不再强制换行。

不采用“取最后一个 do”或执行字符串的方式。多个候选、引号/代码块内的动作、明确的示例或否定表达、
对象方法、未闭合调用、额外尾随文字/注释、非法参数仍拒绝。带显式 `<think>`/`<answer>` 标签的
边界规则保留，思考中的示例不会覆盖最终答案。动作解析后仍经过页面检查，不能据此跳过地点、
预算、完成核验或下单按钮拦截。没有改变模型部署参数和输出长度上限。

开发环境的离线回归不操作手机、不申请 GPU；本发布快照按主体源码范围不包含测试目录。
开发检验覆盖真实异常回复的解析回放、分片标签、OpenAI SDK 的本地 HTTP 流式交互、
动作参数校验、模型截断、设备及执行异常、首轮空泛完成、步数上限和 CLI 失败退出码。

## 完整回复的格式纠正（2026-11-06）

仅在响应以 `finish_reason=stop` 完整结束、但既有解析器或字面量动作校验失败时，
`ModelClient.request()` 追加一次格式纠正请求。复用原任务、截图、请求参数，要求重新判断当前下一步，
只返回一条合法动作；不截取坏回复末尾的 `do(...)`，也不放宽引号、示例、多动作或参数校验。

失败回复仅保留在原始日志，不加入下一次请求或调用方的长期对话历史。纠正提示只存在于本次重答请求，
不修改调用方的消息列表。成功后只有修复回复交给执行端；仍经过原有页面核验和下单拦截。
第二次格式仍错时明确报错，不会继续第三次格式重答，也不会把错误转换为成功。

两次响应分别保存；新增 `format_attempt=1/2`，`request_number` 按实际模型调用递增。
首轮失败日志路径在重答前打印，最终成功或失败日志仍沿用原有终端提示。网络异常、断流、
长度截断或缺少正常结束标记不会触发此格式补救；SDK 原有网络重试设置未修改。

## UI-Venus 手机动作协议（2026-11-13）

`ModelConfig(protocol="auto")` 默认识别名称中的 `UI-Venus`、`ui_venus`、`uivenus`，
其余名称继续使用原 AutoGLM 协议。自定义服务别名可以通过
`--model-protocol ui-venus` / `PHONE_AGENT_MODEL_PROTOCOL=ui-venus` 显式指定。
需求确认项目可设置 `GUI_MODEL_PROTOCOL=ui-venus`，由控制器传给子进程；
未设置时不改变原控制器命令，标准 UI-Venus 模型名称自动识别。

新增 `phone_agent/model/ui_venus.py` 负责原生提示词、字面量动作解析和历史转换。
原有 `parse_action()` 不放宽。模型请求使用原生 `<think>/<action>/<conclusion>` 形式，
默认 AutoGLM 系统提示词被替换为普通助手提示，任务放入原生手机提示词；
调用方自定义系统约束保留。内部历史仍保存规范 do/finish，发给 UI-Venus 的副本再转回原生函数，
当前截图、原任务和程序页面反馈保留，不修改调用方消息。

| UI-Venus 原生动作 | 执行器内部动作 |
| --- | --- |
| `Click(box=...)` | `do(action="Tap", element=...)` |
| `LongPress(box=...)` | `do(action="Long Press", element=...)` |
| `Scroll(start=..., end=...)` | `do(action="Swipe", start=..., end=...)` |
| `Type(content=...)` | `do(action="Type", text=...)` |
| `Launch(app=...)` | `do(action="Launch", app=...)` |
| `PressBack()` / `PressHome()` / `Wait()` | `Back` / `Home` / `Wait` |
| `Finished(content=...)` | `finish(message=...)`，仍需页面核验 |
| `CallUser(content=...)` | `Take_over`，打车任务转交受控交互流程 |

原生坐标值限定 0～999；官方手机策略和当前执行器均按 `/1000` 换算像素，
坐标直接保留，不能根据“最大值999”再次缩放。历史中旧坐标1000会限制到原生最大值999。
模型协议版本、原始回复和转换后的动作均记录在响应日志中。

UI-Venus 请求设置 `skip_special_tokens=true`，避免 Qwen 终止标记进入函数解析；
普通文本形式的思考和动作标签仍保留。AutoGLM 的原有特殊标记设置不变。
只接收一个完整函数，AST + literal_eval 读取参数；拒绝代码表达式、属性调用、重复参数、
越界/非有限坐标、多条动作和伪字典。完整但非法的回复最多进行一次原生协议修复请求；
不直接截取坏回复末尾的动作，截断/网络失败不因此获得额外格式重试。

打车任务中的 CallUser 不进入子进程的终端接管输入，也不变成“完成”。
程序重新读取页面，通过现有地点判断或报价核验生成 GUIQuestion，继续原有暂停/回答/恢复。
模型自由文本不能生成入口选项、价格、用户接受凭证；页面证据不足时返回未核实并停止。
普通无 ride_guard 的 PhoneAgent 中，CallUser 沿用已有人工接管回调。

当前只开放上表有等价执行语义的十种原生函数。
`Drag`（需要长按拖动）、`PressEnter`、`PressRecent` 未适配，收到时拒绝并提示规范重答；
不会偷偷映射为普通滑动或可能触发提交的按键。原生提示词不列出这些动作。

V100 部署脚本为 `scripts/start_ui_venus_v100.sh`，需在 GPU 分配内运行。
它不覆盖全局注意力后端，不套用 AutoGLM 的 GPT-J MRoPE 参数；
对 NFS 权重使用 eager 读取。使用 `UI_VENUS_PYTHON` 指向与 vLLM 兼容的环境。
运行测试结束后应退出服务并释放对应 Slurm 作业；不要取消同一用户的其他作业。
