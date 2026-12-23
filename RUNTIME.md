# 打车需求确认 Agent

基于 GLM 的多轮打车需求澄清程序，负责收集、核实并确认出发地、目的地、出发时间和价格要求。确认后生成滴滴报价预览任务，可选调用仓库内的 GUI 执行器执行。

本文保留项目运行与配置细节。交接版目录、离线测试和当前交接范围见 [README.md](README.md)。

本版本包含文本需求确认、常用地点记忆、语音入口及 GUI 报价预览。`gui_executor/` 收录配套修改后的 Open-AutoGLM 主体运行源码，包含 UI-Venus 适配、具体上下车点交互与金额确认。运行文本需求确认或语音预览不需要启动手机。

GUI 执行器的上游来源、修改说明和 Apache-2.0 许可见 `gui_executor/NOTICE`、`gui_executor/UPSTREAM.json` 和 `gui_executor/LICENSE`。仓库不包含模型权重。

## 功能

- 多轮需求理解、地点纠错、候选选择与分页。
- 通过滴滴 LBS 查询地点，区分上车地点与目的地。
- 使用 SQLite 保存常用地点别名，如家、儿子家、女儿家、单位，以及手动添加的其他别名。
- 区分价格偏好与明确预算；车型仅在用户主动提出时记录。
- 需求变更后撤销旧确认，确认完整摘要后进入报价预览。
- `process_turn(text)` 返回结构化结果；新增独立语音入口，支持本地录音、腾讯云 ASR/TTS 和多轮语音交互。

## 文件结构

| 文件 | 用途 |
| --- | --- |
| `main.py` | 命令行入口与参数 |
| `agent.py` | 多轮对话、工具调用及流程推进 |
| `prompt.py` | 模型理解与行动决策提示词 |
| `schema.py` | 对话决策、需求状态与回复结构 |
| `state.py` | 状态更新、证据校验及确认版本管理 |
| `dialogue_policy.py` | 地点检索与行动边界校验 |
| `address_service.py` | 滴滴 LBS 地点查询 |
| `llm_client.py` | GLM 的 OpenAI 兼容接口调用 |
| `memory_service.py` | SQLite 常用地点读写 |
| `memory_cli.py` | 常用地点手动添加、查看与删除 |
| `gui_controller.py` | 生成报价预览任务或调用外部 GUI Agent |
| `gui_session.py` | GUI 暂停、用户回答和同一行程恢复 |
| `phone_dialog.py`、`android_dialog/` | 可选的 Android 确认弹窗、回传通道与离线演示 |
| `terminal_input.py` | 终端中文输入、删除和光标编辑 |
| `gui_executor/` | 配套 GUI 执行器，支持 AutoGLM 和 UI-Venus 动作协议 |
| `requirements-gui.txt` | 可选的 GUI 客户端运行依赖 |
| `voice_server.py` | 单用户语音服务、腾讯云 ASR/TTS 及现有 Agent 的接入 |
| `voice_client.py` | 本地录音、文字显示、语音播放与重试 |
| `requirements-voice.txt` | 可选的完整语音运行依赖 |
| `requirements.txt` | 主体运行依赖 |
| `.env.example` | 环境变量示例，仅含占位值 |
| `.gitignore` | 排除本地配置、个人数据库、测试及缓存 |

## 安装与配置

需要 Python 3.10 或更高版本。

```bash
# 在解压后的交接目录中运行
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env`，填入自己的 GLM 与地图密钥，然后加载环境变量：

```bash
source .env
python main.py
```

程序不会自动读取 `.env`，每次在新终端运行前需加载环境变量。`REQUIREMENT_MODEL` 应设置为账号实际可用的模型；配置示例中的名称沿用原开发版本。

- `REQUIREMENT_API_KEY`：需求理解模型密钥，也兼容 `OPENAI_API_KEY`。
- `REQUIREMENT_MODEL`、`REQUIREMENT_BASE_URL`：模型名称与兼容接口地址。
- `MAP_API_KEY`：滴滴 LBS 密钥；未配置时不能核实新的地图地点。
- `MEMORY_DB_PATH`：可选，覆盖默认地点数据库路径。
- `AGENT_DEBUG=1`：可选，输出调试信息；可能包含地点与对话内容。

命令行支持 `:state` 查看状态、`exit` 退出。默认只打印 GUI 任务，不启动安卓设备。

“我从家出发”“从单位上车”“我要回家”等单一、明确的常用地点请求直接读取当前用户的有效记忆，
不依赖模型返回地点引用。地址缺失时追问对应的起点或终点；地址正在更正时不复用旧记录。
更新后仍需确认行程才进入 GUI。否定、条件、附近范围、具体门及混合修改仍交给模型理解。

多轮需求按字段保留进度：短回答继承当前问题的起点或终点角色，明确的“从/去”优先。
补充家地址、修改预算或时间时，其他字段尚未选择的地点候选继续保留；当前事项解决后恢复未完成的问题。
同一轮中模型漏掉明确且独立的用户要求时，程序会按原话补全，或在一次修复请求后保留可靠部分、仅追问剩余字段。
存在自我纠正、条件或冲突时交给模型理解，不从残缺模型 JSON 猜测地点。
超出已有字段或尚未理解的额外要求保留在 `unhandled_requests`，得到实际答复后才移除；修改其他字段不会清空它们。
`:state` 中的 `pending_by_field`、`saved_place_requests` 可用于检查各字段仍待完成的事项。

城市不再默认锁定西安。不加 `--city` 时，检索城市根据地点表达、模型推断或必要的补充信息确定；
`--city 西安` 仅提供默认检索参考，用户明确提到“上海交大”等其他城市地点时会重新确定检索范围。
“西交创新港”等简称允许模型推断城市和检索名称，再用真实地图候选核实，不要求城市逐字出现在原话中。
检索会复用现有需求模型整理名称、城市并核对真实候选的相关性；大学校园、附属医院和同名公司不会仅凭局部同名直接等同。
起点和终点的城市分别保留，目的地在上海不代表从上海上车。

GUI 城市暂时无法核实时，程序保留需求并询问出发城市，不会直接结束整个文本会话。
可以回答城市名，或在手机上手动选好后说“已选好”；重新确认行程后继续，下一次尝试保留刚选择的手机页面。
城市选择不能替代 GPS 或实际上下车点核验。

```bash
python main.py --help
python main.py --memory-db ./saved_places.sqlite3 --user-id local_user
# 关闭本地地点记忆
python main.py --memory-db ''
```

## 常用地点

默认在代码目录创建 `saved_places.sqlite3`。常用地点经地图解析或用户从候选中选定后保存，后续可通过别名读取。数据库按 `user_id` 隔离记录，不包含真实订单历史，也不会凭空知道任意“上次去过的地方”。

手动管理示例：

```bash
python memory_cli.py --db ./saved_places.sqlite3 --user-id local_user list
python memory_cli.py --db ./saved_places.sqlite3 --user-id local_user add \
  --alias '单位' --name '实际地点名称' --address '实际地址' --kind work
# 添加时需按提示输入 YES
python memory_cli.py --db ./saved_places.sqlite3 --user-id local_user delete --alias '单位'
```

`.gitignore` 已排除 SQLite 文件及其附属文件。上传时保留占位配置 `.env.example`，不要添加自己的 `.env` 或地点数据库。

## GUI 报价预览

### 需求理解与多轮承接

需求模型返回必须明确包含 `dialogue_act`、`operations` 和 `next_action`。外部响应由
`ModelDecision` 检查，空对象、未知字段、多个 JSON 或矛盾决策最多修复一次；
仍失败时保留已有行程并标记未处理表达，不能用旧摘要绕过。程序内部的确定性决策仍可使用默认值。

`answer` 用于回答本轮问题，`question` 用于仍需用户补充的具体问题。模型可以同时提出
多项修改和回答问题；候选选择期间插入价格问题，不会丢失原候选。起点或预算修改不会
清除终点候选；修改候选对应的地点则清除旧候选。部分字段证据不合格时，其他合法字段继续保留。

`context_notes` 最多保存八条本次行程的原话线索、否定信息及处理失败记录，均不视为已核实地址，
不写入地点记忆数据库；地点核实后清理已解决线索，新会话自然清空。最终确认仍受地点核实、
待澄清事项、版本号与用户明确确认约束。

地点追问会提供 `active_place_question`，明确当前补充的是上车地点还是目的地、对应哪个常用地点，
以及已有的待核实线索。正在纠正“家”的上车地址时，“我家在西安交通大学兴庆校区”或
“西交兴庆”会继续核实上车地址；候选列表出现后继续补充地点，也沿用该字段。
模型把回答写到另一个字段、遗漏明确的新地点或继续查询失效旧记忆时，会进入现有的一次修复流程，
不先写入错误的新地点。有效地点线索优先查询地图，旧追问和模型的重复询问不会挡住查询。

修复仍失败或模型暂时不可用时，仅对单一、明确的地址表达或有地点特征的名称，使用用户原话作为
地图关键词恢复处理；不把任意短句当地址，也不凭简称猜测完整 POI。混合表达和不确定内容保留原话、
待处理事项及原行程，阻止直接确认旧摘要。插入预算或时间不会丢掉地址收集；明确改从其他地点出发，
则只更新本次路线，不把新上车点误存为“家”。常用地点写入失败时会提示，但已核实地点仍可用于本次行程。

正在追问城市时，用户补充“西安交通大学”等有地点特征的名称，也能进入同一检索恢复流程；
纯城市回答继续保留原地点。最终地点仍须地图核实，不能由恢复逻辑直接确认或授权 GUI。

设置 `AGENT_DEBUG=1` 可查看原始响应、实际提供的字段、修复原因、提出的修改与实际接受/拒绝结果。
这些调试信息包含对话和地点内容，默认不输出。正常轮次只调用一次需求模型，契约检查失败最多追加一次修复。

GUI 执行器源自 Open-AutoGLM。实际执行需要配套修改版，支持
`--ride-task-file`、`--ride-result-file` 及暂停恢复协议；仅安装上游原版不能保证兼容。
本版本已将这份配套运行源码收录在 `gui_executor/`，控制器默认调用该目录的 `main.py`。
准备 ADB、已连接的安卓设备和 ADB Keyboard，安装可选 GUI 依赖并设置接口：

```bash
pip install -r requirements-gui.txt
export GUI_API_KEY="你的 GUI 模型密钥"
export GUI_BASE_URL="https://open.bigmodel.cn/api/paas/v4"
export GUI_MODEL="autoglm-phone"
python main.py --device-id emulator-5560 --run-gui
```

使用本地部署的兼容模型时，覆盖 GUI 配置即可，需求理解模型的配置独立保留：

```bash
export GUI_API_KEY="EMPTY"
export GUI_BASE_URL="http://127.0.0.1:8000/v1"  # 改成实际可访问的服务地址
export GUI_MODEL="autoglm-phone-9b"
```

只有在继续使用仓库外的兼容修改版时，才设置 `AUTOGLM_MAIN=/absolute/path/to/Open-AutoGLM/main.py`。
该环境变量优先于内置执行器；旧终端若设置过它，新仓库仍会沿用该路径。要改用内置源码可执行 `unset AUTOGLM_MAIN`。

### 在手机上确认地点与报价

初次需求确认仍在终端。加上 `--confirm-ui phone` 后，GUI 执行中遇到具体上车点、下车点或价格问题时，手机会显示原生对话框。默认值是 `terminal`。该选项用于 `main.py --run-gui`，语音服务维持原有行为。

**准备一次**　在运行 Python 和 ADB 服务的同一台机器上构建 APK。已有本机构建的 APK 可以直接安装。构建需要 JDK 17、zip、Android SDK Platform 35 和 Build Tools 35.0.0，设置 `ANDROID_HOME` 指向本机 SDK。

```bash
bash android_dialog/build.sh
adb devices -l
SERIAL='替换为本次 adb devices 列出的设备序列号'
adb -s "$SERIAL" install -r android_dialog/build/ride-dialog-debug.apk
```

**先试弹窗**　解锁手机，打开系统设置等普通页面。下列命令使用虚构数据，不调用模型和地图，不填写行程。每次在手机上回答后再运行下一条。还可试 `confirm` 和 `describe`。

```bash
python phone_dialog.py --device-id "$SERIAL" --demo pickup
python phone_dialog.py --device-id "$SERIAL" --demo destination
python phone_dialog.py --device-id "$SERIAL" --demo quote
```

**接入实际预览**　沿用已有模型配置，在同一终端使用仓库内执行器。

```bash
unset AUTOGLM_MAIN
python main.py --device-id "$SERIAL" --run-gui --confirm-ui phone
```

- 上下车共用地点选择。按实际候选显示名称和必要的地址，点选后再确认。需要补充时可选「其他位置」，输入至少两个字，或返回原选择。没有合适候选时直接手填。滴滴已显示具体位置时，可明确确认该位置。滴滴提出替代点时，每次确认只对当次显示的具体地点有效。
- 位置判断仍由原执行器触发。如果判断需要手填，但同一张名称和地址均匹配的搜索卡片已有多个不同且可定位的位置，优先列出可选项。原有「当前位置」策略保留。
- 报价显示预估总价和适用的费用说明。仅在超过用户明确提出的上限时提醒。接受后复核当前页面，拒绝后结束查询。两种选择都不会下单或支付。若完整行程尚未核实，页面单独提示。
- 弹窗通过 ADB 显式启动，无需悬浮窗权限。仅在受控设备使用调试包。每次提问临时建立 `adb reverse`，校验单次凭据、问题编号、需求版本和前台窗口。用户回答期间暂停 GUI 操作，回到滴滴后重新读页面。每轮最多等 600 秒。缺少 APK 或建立转发失败时可改用终端。已交给手机后超时、断线或无法核实前台则停止，不自动同意或重复提交。
- 没有桌面启动图标。无线调试端口变动后更新 `SERIAL`。若手填时手机仍在用 ADB Keyboard，可点「切换输入法」。调试签名保存在本机 `~/.android/ride-dialog-debug.keystore`，请勿上传。卸载只需 `adb -s "$SERIAL" uninstall org.rideassistant.dialog`。

### 使用 UI-Venus GUI 模型

GUI 执行仍在连接手机的机器上运行；GPU 服务器只负责模型推理。
模型服务启动后，用本次实际可达的节点 IP 设置：

```bash
export GUI_API_KEY="EMPTY"
export GUI_BASE_URL="http://YOUR_GPU_NODE_IP:18075/v1"
export GUI_MODEL="UI-Venus-1.5-30B-A3B"
export GUI_MODEL_PROTOCOL="ui-venus"
export NO_PROXY="${NO_PROXY:+${NO_PROXY},}YOUR_GPU_NODE_IP"
export no_proxy="$NO_PROXY"
python main.py --device-id YOUR_DEVICE_ID --run-gui
```

替换 `YOUR_GPU_NODE_IP` 和 `YOUR_DEVICE_ID`，不要使用历史运行记录中的节点或无线 ADB 端口。
需求模型、地图和语音凭证独立保留，不要把需求模型的真实密钥改成 `EMPTY`。
标准 UI-Venus 名称可自动识别协议；自定义服务别名需显式设置 `GUI_MODEL_PROTOCOL`。
切回 AutoGLM 时同时恢复对应接口、模型和密钥，取消或调整协议覆盖。

UI-Venus 的 `Click`、`Scroll`、`Type` 等动作会转换为原执行器动作，仍受页面核验及下单拦截。
`CallUser` 请求交给已有地点或报价问题处理，不能自行生成选项、金额或用户同意记录。
目前支持有等价执行语义的十种原生函数，暂不执行 `Drag`、`PressEnter`、`PressRecent`。
多轮历史和格式纠正使用模型对应的协议；原 AutoGLM 解析规则保持不变。
详细映射见 `gui_executor/docs/model_response_protocol.md`。

如需自行部署模型，另建模型服务环境并安装 `gui_executor/requirements-model.txt`；
该环境与文本/语音/GUI 客户端分开。V100 的示例启动方式为：

```bash
# 在已分配 GPU 的节点上执行；这版 30B 模型曾用 4 张 V100 32GB 验证。
export UI_VENUS_MODEL_PATH="/absolute/path/to/UI-Venus-1.5-30B-A3B"
export UI_VENUS_PYTHON="/absolute/path/to/model-env/bin/python"
bash gui_executor/scripts/start_ui_venus_v100.sh 18075
```

启动脚本不会下载权重，也不会申请 GPU。集群资源应在实际测试前申请，用完关闭服务并释放本次作业。

交互入口兼容 `ZHIPU_API_KEY`。直接调用旧的 `GUIAgentController.execute()` 时仍须设置该变量；
无需鉴权的本地模型可使用 `EMPTY`。GUI 实际执行使用 Linux 的设备锁机制；语音客户端可以在本地电脑运行。

GUI 进程由当前机器启动，连接配置好的模型接口并控制指定设备。任务目标仅为查看报价。
配套的 Open-AutoGLM 执行端启用页面核验及已知下单按钮拦截，详见下方“GUI 新行程准备与报价核验”；子进程退出码本身不代表报价已正确获取。

### GUI 执行中的具体上下车位置

文本模式 `python main.py --run-gui` 默认启用语义地点判断。需要同时使用本次配套修改过的
Open-AutoGLM 执行端，其中新增 `phone_agent/place_assessor.py`，并扩展 `ride_guard.py`。
不需要重新部署 AutoGLM 模型；普通不带打车任务文件的 Open-AutoGLM 调用不受影响。

当实际搜索结果或已选字段提供地点信息时，语义模型结合原始需求和页面判断是否需要补充位置。
不是按“大学列表”或候选数量决定：只有一个校区结果也可询问哪个门或附近地标；
明确的小店、已落实的具体位置、无关或重复候选不应造成多余提问。起点和终点分别判断。
页面上确有多个相关选项时展示实际选项；没有具体选项时允许用户自己说“西北门”“图书馆旁边”，
不编造可选门名。用户明确说“哪个门都行”或“使用滴滴推荐位置”才接受 App 位置，
“不知道”不作为同意。

暂停保存页面证据和进度。回答后原地点和已完成字段保留，GUI 重新观察页面并搜索、选择用户指定位置，
不能重放旧坐标，也不能把一句“西北门”当成手机已经选中。该线索只用于本次行程，不改写保存的“家”。
最终核验实际已选起终点、时间和报价；门或校区不匹配不能通过。每个字段最多两次新地点问题，
持续无法落实时停止并说明，避免反复问相同问题。

地点判断默认复用 `REQUIREMENT_API_KEY`（或 `OPENAI_API_KEY`）、`REQUIREMENT_BASE_URL`、
`REQUIREMENT_MODEL`。API 返回格式有误最多修复一次，不可用时返回未核实，不默认为无需询问。
如需独立模型，可在启动前设置以下可选变量：

```bash
# 未设置时沿用需求模型；不要把 GUI_BASE_URL 当作此处的默认语义接口
export PLACE_ASSESSOR_BASE_URL="https://你的兼容接口/v1"
export PLACE_ASSESSOR_MODEL="你的语义模型名"
export PLACE_ASSESSOR_API_KEY="你的密钥"
```

原始语义判断与页面上下文保存在本次执行段的 `place_assessments/`，
最终报告的 `place_assessments` 记录两个字段的判断依据。测试包含真实子进程、本地模拟模型 HTTP、
模拟 ADB 的暂停和恢复，不等同于真实滴滴页面或线上语义模型已完成验收。
语音入口仍只生成 GUI 预览任务；本次执行中交互通过文本入口使用。

## 当前限制

本版本仍需开发验证，以下边界需要注意：

- 复杂混合需求、地址问句、候选选择期间插话等表达仍可能触发模型理解或结构化输出失败，应核对最终行程摘要。
- 地图查询名称与滴滴 App 的实际可选地点可能不同；服务覆盖、定位、入口及报价需在执行页面核实。
- GUI 执行器源码已收录，但模型服务、ADB、设备及输入法仍需自行准备；仓库不含模型权重或安卓镜像。
- 最终摘要未附带上车地点的具体地址；该地址仍保存在状态及 GUI 参数中。

真实模型、地图服务、语音接口和安卓设备的端到端流程仍需联调。本版本适合开发验证，不能据此视为已完成真实叫车流程。

## 一问一答语音模式

语音接入只新增两个 Python 文件，现有 Agent、状态、提示词、记忆、地图和文本入口保持不变。服务端通过 `main.build_agent()` 创建一个 Agent，整个行程复用该实例；客户端在实际有麦克风和扬声器的本地电脑运行。

### 1. 服务器安装与配置

在项目的 Python 环境中安装服务器所需依赖：

```bash
pip install -r requirements.txt 'tencentcloud-sdk-python-asr>=3,<4' 'tencentcloud-sdk-python-tts>=3,<4'
source .env
export TENCENTCLOUD_SECRET_ID="你的腾讯云SecretId"
export TENCENTCLOUD_SECRET_KEY="你的腾讯云SecretKey"
# 使用腾讯云临时凭证时，还需设置 TENCENTCLOUD_TOKEN
python voice_server.py --city 西安 --user-id local_user
```

腾讯云账号需开通 ASR 和 TTS，密钥需有对应接口权限。已有 GLM 和地图环境变量沿用文本模式；语音服务仍不会自动加载 `.env`。请将真实密钥保存在被 Git 忽略的本地配置中。

默认读取本项目的 `saved_places.sqlite3`。要继续使用已有“家”等记忆，保持相同的 `--user-id` 和 `--memory-db`。需要关闭记忆时传 `--memory-db ''`。

语音参数可用 `--voice-type 1001 --speed -0.5` 调整；音色 ID 需符合账号开通情况，语速参数范围为 -2 到 6。

### 2. 本地电脑安装与连接

本地电脑只需 `voice_client.py` 和下面的依赖，不需要腾讯云密钥、地点数据库或完整 Agent：

```bash
python -m pip install 'requests>=2.31,<3' 'sounddevice>=0.4,<1'
```

如果服务器与本地电脑是同一台机器，直接启动客户端：

```bash
python voice_client.py --server http://127.0.0.1:8765
```

如果 Agent 在远程服务器上，在本地电脑另开一个终端建立 SSH 隧道，替换成实际服务器：

```bash
ssh -N -L 8765:127.0.0.1:8765 your_user@your_server
```

保持隧道连接，再在本地运行同一个客户端命令。服务器默认仅监听 `127.0.0.1`。使用默认隧道方式不需要额外令牌；若设置了 `VOICE_API_TOKEN`，服务端与客户端应设置相同值。直接对外监听必须配置该令牌，传输加密仍需 HTTPS 代理或 SSH 隧道。

同一台电脑需要完整安装时，也可以运行 `pip install -r requirements-voice.txt`。服务器单独部署时不需要声卡或 PortAudio。

### 3. 录音与多轮交互

客户端操作：

- 按回车开始录音，再按回车停止并发送；等待回复播报完成后再录下一句话。
- `r`：网络异常时用原编号重试；已有回复时重播。TTS 失败只重试合成，不重新调用 Agent。
- `n`：开始新行程，清空本次短期对话，保存的常用地点保留。
- `q`：退出本地客户端。服务端保留当前对话，重新连接可继续；服务端重启则开始新的短期对话。

每轮显示识别文字和 Agent 原始回复，便于发现地名、金额识别错误。默认最多录55秒；达到上限时采集会停止，仍需按回车发送。可用 `--max-seconds` 调整，上限60秒。

```bash
python voice_client.py --list-devices
python voice_client.py --input-device 1 --output-device 3
```

首次使用需允许系统麦克风权限。Linux 本地电脑若提示找不到 PortAudio，按发行版安装系统音频库，例如 Debian/Ubuntu 的 `libportaudio2`。输入设备必须支持16k采样率，或由操作系统提供对应的重采样设备；服务不把错误采样率的录音冒充16k数据。

无麦克风联调时，可发送已有的16 kHz、单声道、16位PCM WAV：

```bash
python voice_client.py --wav ./utterance.wav --no-play
```

`--no-play` 仅关闭本地声音播放，服务端仍会合成语音；`--timeout` 控制等待完整回复的时间，默认600秒。

### 4. 处理边界

- ASR 使用腾讯云 `SentenceRecognition`，音频不超过60秒，且校验上传大小、完整性与格式。空录音、识别失败不会推进 Agent。
- TTS 使用 `TextToVoice`，按标点优先分段，每段不超过120字符和300 UTF-8字节，顺序播放；完整文字始终保留。具体接口限制参见[一句话识别](https://cloud.tencent.com/document/product/1093/35646)和[基础语音合成](https://cloud.tencent.com/document/product/1073/37995)。
- 同一时间只处理一轮。请求带行程编号、请求编号和顺序号，服务缓存最近一轮；重复请求复用结果，过期编号被拒绝。最近一轮之外的录音和回复不持久保存。
- 客户端超时后先按 `r`，不要把同一段话当成新请求再次提交。ASR 明确失败后可以按 `r` 重试，也可以直接重录。Agent 未捕获异常时，该行程要求重新开始，避免重复推进可能已经改变的状态。
- **语音入口只生成 GUI 预览任务并显示在客户端，不启动设备。** 实际设备执行继续使用原有文本入口 `main.py --run-gui`；本次没有增加远程设备桥接或自动下单。
- 当前按单用户、单客户端设计。多个客户端连接的是同一段对话；请不要为不同用户共用这个服务。文本模式与语音模式也不共享短期对话。
- 本服务适用于本地或 SSH 隧道中的开发验证；现有需求理解方面的已知问题仍按上面的“当前限制”处理。

服务接口为 `GET /health`、`POST /turn`、`POST /replay` 和 `POST /reset`。`/turn` 以 `audio/wav` 上传原始 WAV，并携带 `X-Conversation-Id`、`X-Turn-Id`、`X-Turn-Number`；回复包含识别文字、原有 AgentReply 字段和按顺序排列的 Base64 WAV `audio_segments`。客户端已处理这些细节，日常使用无需自行拼接请求。

## GUI 新行程准备与报价核验

文本入口的命令保持为 `python main.py --device-id emulator-5560 --run-gui`。
用户确认需求后，控制器只重启指定手机上的滴滴，不清除应用数据，也不重启模型服务。
未加 `--run-gui` 时仍只预览指令，不重置手机、不创建行程执行目录。

实际执行默认使用仓库内的 `gui_executor/main.py`；也可通过 `AUTOGLM_MAIN` 指定其他兼容副本。参数
`--ride-task-file` 和 `--ride-result-file` 由控制器自动传递，无需手工填写。

- 开始前读取当前滴滴页面。页面可读后允许按本次行程操作，不再强制要求先返回固定的“新行程入口”；本次起终点与报价仍需分别核对。
- 模型返回 `finish` 后，重新采集截图和 Android 页面文字，核对本次起终点（包含需求中的具体地址）、出发时间和可读报价。截图前后的行程、报价必须一致。
- 历史记录、推荐项及搜索结果只作为候选。点击前按当前编辑字段核对该条目的名称和地址，点击后重新检查实际已选地点。搜索框文字及历史卡片中的路线、定位、旧价格不作为完成证据。
- 搜索或历史弹窗未退出时不能报告成功。结束结果还必须包含 `checks.quote_page=true`，证明本次已选路线和当前报价来自实际报价页面；旧格式结果会被拒绝。
- 页面字段缺失、截断、地址或日期不匹配时，不用用户需求补全页面证据；允许模型修正，连续三次结束核验未通过后返回“未核实”。
- 起点是“当前位置”且没有用户明确补充具体要求时，沿用 App 当前上车点，直接填写目的地，不搜索“当前位置”，不主动修改或追问起点。App 必须确认上车点时保留当前选择；这不表示已独立核实真实 GPS。
- 文本交互默认有限比较实际报价；无预算、预算内或超预算，均暂停确认实际金额。底层旧调用方式保留兼容行为。报价核实、是否符合原预算及用户是否接受分别记录，不因此叫车。
- 报价可读但完整路线字段尚不可读时，可单独确认金额。用户接受后若路线证据仍不完整，结果为 `price_confirmed`，不宣称完整行程已核实；只有证据齐全时才为 `verified`。
- 点击前检查当前页面上可识别的下单、支付按钮；仅有模型提示词仍不能替代页面检查。此检查依赖 Android 可见文本，无法对所有自绘控件或未知按钮文案作保证。

每次实际执行创建独立的 `gui_runs/<任务编号>/`，其中保存 `task.json`、
`result.json`、截图、UI XML 和 `events.jsonl`。结果文件必须同时匹配任务编号及需求文件摘要，
避免复用上一轮结果。相同设备的执行有互斥锁，第二个任务不能重置第一个任务正在使用的手机。
任务结束后保留手机页面供查看，下次实际执行时再重置。

可通过 `GUI_RUNS_DIR` 修改记录目录。默认的 `gui_runs/` 已加入 `.gitignore`。
这些记录包含行程信息；保存目录默认仅当前用户可访问。

页面核验目前采用带字段标签、无障碍描述或明确控件 ID 的 Android 页面文字，
不会将模型生成的描述当成读到的实际值。若当前滴滴版本没有暴露这些信息、
详情未展开或截图不可用，会返回“未核实”，不会仅凭界面看起来像报价页就通过。

## GUI 控件树与动作核验

- 每步开始时，程序结合手机截图和 Android 控件树识别当前页面、行程输入框和可选地点。需要用户确认具体位置或金额时，先暂停并收集回答。
- 执行点击前，程序检查目标控件。首页历史推荐能唯一定位到同栏输入框时，程序可把点击转到输入框。包含叫车或支付按钮的快捷卡片也受保护。
- 点击后，程序记录实际动作和页面变化，保留已选地点的进度。结束时再核对路线、时间、报价和用户决定。
- 可按 `action_id` 关联 `events.jsonl` 中的决策与 `action_results.jsonl` 中的点击回执及后续页面证据。点击已发送并不代表行程已经核实。

### 可选的动态经验提醒

每次 GUI 模型决定下一步之前，经验模型可对照本次行程与当前页面，指出一处具体风险。经验库只存通用问题，运行时不自动学习。地点或报价已经触发用户确认时优先暂停，程序已定位用户选定的入口时也跳过提醒。原有行程核验、下单拦截和支付拦截始终生效。

| `GUI_EXPERIENCE_AGENT_MODE` | 行为 |
|---|---|
| `off` | 默认关闭，不读取经验文件，不调用额外模型 |
| `shadow` | 生成和校验提醒，只记录结果，不改变 GUI 请求 |
| `active` | 每步最多追加一条提醒，只对当前模型请求生效 |

在已配置 GUI 的终端中，可以为经验模块使用默认的智谱 GLM-4.5。先确认 `REQUIREMENT_API_KEY` 是用于智谱的有效密钥。也可以单独设置 `GUI_EXPERIENCE_API_KEY`。

```bash
export GUI_EXPERIENCE_BASE_URL="https://open.bigmodel.cn/api/paas/v4"
export GUI_EXPERIENCE_MODEL="glm-4.5"
export GUI_EXPERIENCE_API_KEY="${REQUIREMENT_API_KEY}"
export GUI_EXPERIENCE_AGENT_MODE=active
python main.py --device-id "$ANDROID_SERIAL" --run-gui
```

`ANDROID_SERIAL` 需设为已连接设备的序列号。上述配置不改变 GUI 主模型的地址、凭证或动作协议。GLM-4.5 和 GLM-4.5-Air 只接收文字，包含起终点及地址、已选细节或原始地点表达、编辑方向、输入内容和候选摘要。请先确认可以向所选服务发送这些行程信息。使用支持图片的模型（例如 `glm-4.5v`）时，经验模块还会发送当前截图。两种模式下主 GUI 模型仍会收到截图。

默认模型为 `glm-4.5`。未指定经验接口地址时，GLM-4.5、GLM-4.5-Air、GLM-4.5V 使用智谱官方接口。只有需求模型和经验模型都使用默认智谱地址时，才会在未设置经验密钥时尝试复用 `REQUIREMENT_API_KEY`。自定义接口请同时设置 `GUI_EXPERIENCE_BASE_URL`、`GUI_EXPERIENCE_MODEL` 和 `GUI_EXPERIENCE_API_KEY`。其他模型省略地址时复用 GUI 服务及其凭证。服务需支持 OpenAI 兼容的非流式 JSON 请求，建议先用 `shadow` 验证。

人工维护的 [gui_experiences.json](gui_executor/phone_agent/gui_experiences.json) 在每段 GUI 会话启动时读取一次。每条只存 `id` 和 `problem`，不存固定提醒或真实地点。当前涵盖 E01 历史推荐、E02 相似地点、E03 起终点混淆、E04 遗漏具体位置。新增类型时请同步检查所需的页面证据和校验条件。

1. 只在首页、地点选择页和行程表单有可用证据时评估。程序给当前输入框和候选分配临时编号，将入口归入各自地点，区分历史、推荐、快捷卡片、搜索结果及未知来源。即使只有一个候选，也可以发现与目标不符的院区。
2. 地点选择页有输入框聚焦时，实机额外只读查询一次 `adb shell dumpsys window displays`，超时为 1.5 秒。仅采用与应用和屏幕尺寸匹配的键盘边界，过滤被完全遮挡的名称、地址或入口。无法判断时标为未知。候选摘要最多包含 6 项，不代表完整列表。
3. 经验模型返回风险编号、起点或终点、证据编号和短句。例如目标为南院区、当前列表只显示总院且键盘挡住部分结果时，可提醒“目标是「南院区」，目前可见「总院」，先收起键盘核对其余结果”。没有明确风险时不追加提醒。
4. 程序核对证据编号、编辑方向、引用的名称和数字，拒绝执行指令和异常格式。通过后仅在 `active` 模式追加到本步请求，不写入后续对话，不生成点击。它不能证明模型判断正确，原有动作拦截和最终行程核验继续生效。

同一执行段连续出现相同摘要时跳过重复模型请求。经验模型接口超时配置为 5 秒，不自动重试。接口错误、校验失败或未配置凭证时，GUI 继续走原有流程。

可查看本次 GUI 行程目录下的 `experience.jsonl`。其中记录步骤、模式、输入类型、页面、风险编号、方向、证据数、是否追加提醒及耗时。`match` 表示提醒通过校验，`injected` 为真表示交给本步 GUI 请求，`none` 表示未采用提醒，`unchanged` 和 `no_applicable_risk` 表示本地跳过，异常只记录类型。该文件不保存原始截图、地址、模型回复或密钥。原有 GUI 运行目录仍含截图及行程信息，请勿公开。关闭提醒可执行 `export GUI_EXPERIENCE_AGENT_MODE=off` 后重新运行。

## GUI 执行中交互：入口选择与价格协商（初版）

继续使用 `python main.py --device-id emulator-5560 --run-gui`。需求确认后，
程序按执行段启动 GUI，必要时结束当前子进程并等待回答；同一行程恢复时重新读取页面，
不再次重启 App。新行程仍按原流程重置页面。设备锁在整个会话中保留，包括等待用户期间。

### 入口或上车点（旧任务兼容）

以下说明未启用语义地点判断的兼容路径；默认文本执行采用前文的“GUI 执行中的具体上下车位置”。

页面包含至少两个可确认属于同一目标地点的入口、且用户尚未指定时，程序主动暂停，列出
当前可读的名称与地址。可以回答“第一个”“第二个”“南门”“我在南门”；
复杂表达交给已有需求模型理解。选定入口后，程序展示具体名称、地址，要求说“确认”，
随后重新定位、点击并检查实际已选字段。原 POI 和本次入口分别保存，不修改常用地点记忆。

初版支持有名称、地址及可识别列表行的页面：完整地点名后带入口名，或聚焦输入框明确显示
原地点、候选显示具体入口。不能确认所属地点、地址缺失、候选不可读时，不编造选项。
用户已指定的正确入口不重复询问；用户说“都不是”时回到对应地点澄清。

### 默认低价比较与统一金额确认

文本执行默认启用 `quote_confirmation_required=true`，不需要用户先说“最便宜”或先提供预算。
分别核对路线、具体上下车位置、时间及页面实际可选服务和金额。路线字段暂时不可读、但报价页及金额可核实时，允许先询问实际金额，并明确保留路线尚未核实的状态。识别到更多车型入口或可滚动的服务列表时，
有限展开检查，默认最多三次比较操作；无关点击不算比较。没有新报价或达到上限时结束检查，
只承诺当前实际读到的范围，不承诺整个平台最低价。先前较低报价离开页面后，必须返回并重新读取才能推荐。

不自动购买会员、采用未授权拼车或其他额外购买条件价格。若读到更低的拼车报价，会展示条件差异；
用户明确说“接受拼车”时先交回需求 Agent 修改并确认要求，再按新要求查价。会员或优惠适用条件无法核实时不作为可用低价。
区间报价完整展示，预算按上限比较；区间重叠时说明按较低预估上限保守推荐，并展示其他已读区间，不宣称确定最便宜。

```text
Agent：当前查看到的较低方案是快车，预估60元，您接受这份预估方案吗？
用户：60元也行
Agent：已记录您的决定，重新核对当前页面后继续查看报价。
Agent：本次预估方案已核实，报价预览完成，尚未叫车。
```

- 无预算、预算内或超预算，都进行一次实际金额确认；明确接受不再追问一次“请说确认”。
- “60元也行”或“这个价格可以”：接受当前方案，记录原话和报价，不覆盖原预算，也不写入长期记忆。
- “最多65元”：修改本次上限，不等于接受当前报价。没有单独的预算修改二次确认，重新核对后询问实际方案。
- “不接受”“结束查询”：结束，结果为 `quote_declined`，不恢复 GUI、不继续点击。
- “预算不变”：坚持上限并结束，不解释成继续找；“太贵了”只做简短澄清，不作为同意。
- “改去钟楼”或“接受拼车”：将本轮原话交回需求 Agent，保留有效需求并作废旧报价，确认新要求后重新执行。
- 用户接受后，同路线、时间、服务和条件且价格未上涨时完成；价格上涨或条件变化时再次询问。
- “不打了”、输入结束、Ctrl+C 或超时：取消并释放设备锁。

接受超预算报价记录为本次例外：`within_budget=false` 仍保持为否，`quote_accepted=true` 表示用户明确接受。
当前仅完成报价预览，不叫车、不支付。旧任务未启用新标记时仍兼容原 `budget` 问答，普通入口不再走反复查价流程。

`needs_user_input` 表示正常暂停（GUI 子进程退出码3），不是成功或故障。
每段的 `task.json`、`result.json`、截图、UI XML 保存在独立目录；
`dialogue.jsonl` 保存回答和确认，`session_outcome.json` 区分 `quote_verified`
、`within_budget`、`quote_accepted` 与 `goal_satisfied`。恢复必须匹配会话、设备、相邻执行段、问题编号、需求版本和暂停文件摘要，
只允许应用本次已授权的地点、预算或报价接受决定。`quote_comparison` 保存已读报价和页面证据；
`quote_acceptance` 绑定暂停问题、需求版本、路线、服务、接受金额及用户原话。

每段默认最多40步、900秒，整个会话最多8段，单个问题默认等待600秒。
`GUI_SEGMENT_TIMEOUT` 可调整每段超时（最大7200秒）。超时会终止子进程后再释放设备锁。
交互模式保留原任务及最近少量操作历史，近期助手回复保留 `<think>` 和 `<answer>` 格式，
旧思考按字符预算截短。每轮完整原始回复另存本段目录的 `model_responses/`，
包含正常回复及可捕获的截断、解析和断流错误。没有思考文字时明确提示，动作被拒绝时显示原因。
历史字符预算不等于多模态 token 计数，仍需满足模型上下文容量限制；不保证模型每轮都生成思考文字。

配置沿用 `GUI_BASE_URL`、`GUI_MODEL` 和 `ZHIPU_API_KEY`；交互模式也接受更通用的
`GUI_API_KEY`（本地无鉴权服务可设为 `EMPTY`）。模型节点和端口必须使用当前实际分配值。

本功能先接通文本入口。语音服务仍只生成预览任务，不会自动启动本次交互执行。
需要同时更新需求代码和配套执行器。本仓库已经一并收录；使用外部 `AUTOGLM_MAIN` 路径时仍需自行同步那个副本。
