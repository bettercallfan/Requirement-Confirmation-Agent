# 打车需求确认 Agent

基于 GLM 的多轮打车需求澄清程序，负责收集、核实并确认出发地、目的地、出发时间和价格要求。确认后生成滴滴报价预览任务，可选调用外部 Open-AutoGLM 执行。

当前为实验版本。本仓库只包含主体运行代码、运行依赖与配置示例，不包含测试代码、历史版本、个人地点数据库或真实密钥。

## 功能

- 多轮需求理解、地点纠错、候选选择与分页。
- 通过滴滴 LBS 查询地点，区分上车地点与目的地。
- 使用 SQLite 保存常用地点别名，如家、儿子家、女儿家、单位，以及手动添加的其他别名。
- 区分价格偏好与明确预算；车型仅在用户主动提出时记录。
- 需求变更后撤销旧确认，确认完整摘要后进入报价预览。
- `process_turn(text)` 返回结构化结果，可作为后续 ASR/TTS 的接入点；当前不包含语音实现。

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
| `requirements.txt` | 主体运行依赖 |
| `.env.example` | 环境变量示例，仅含占位值 |
| `.gitignore` | 排除本地配置、个人数据库、测试及缓存 |

## 安装与配置

需要 Python 3.10 或更高版本。

```bash
cd ride_clarification_agent_github
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env`，填入自己的 GLM 与地图密钥，然后加载环境变量：

```bash
source .env
python main.py --city 西安
```

程序不会自动读取 `.env`，每次在新终端运行前需加载环境变量。`REQUIREMENT_MODEL` 应设置为账号实际可用的模型；配置示例中的名称沿用原开发版本。

- `REQUIREMENT_API_KEY`：需求理解模型密钥，也兼容 `OPENAI_API_KEY`。
- `REQUIREMENT_MODEL`、`REQUIREMENT_BASE_URL`：模型名称与兼容接口地址。
- `MAP_API_KEY`：滴滴 LBS 密钥；未配置时不能核实新的地图地点。
- `MEMORY_DB_PATH`：可选，覆盖默认地点数据库路径。
- `AGENT_DEBUG=1`：可选，输出调试信息；可能包含地点与对话内容。

命令行支持 `:state` 查看状态、`exit` 退出。默认只打印 GUI 任务，不启动安卓设备。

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

Open-AutoGLM 为外部依赖，本仓库不包含其源码。需要另外准备 Open-AutoGLM、ADB 与安卓设备，并设置：

```bash
export ZHIPU_API_KEY="你的 GUI 模型密钥"
export AUTOGLM_MAIN="/absolute/path/to/Open-AutoGLM/main.py"
python main.py --city 西安 --device-id emulator-5560 --run-gui
```

GUI 进程由当前机器启动，不能直接跨机器控制。任务目标仅为查看报价；目前禁止下单、支付的约束仍依赖提示词，未提供操作层拦截。子进程退出码也不代表报价已正确获取。

## 当前限制

本次整理保留现有业务逻辑，尚有以下已知问题需要继续完善：

- 选择地点或核实地址时，未给出新值的时间修改可能丢失；同时修改预算与时间也可能漏掉时间澄清。
- 部分地址查询问句，例如“你记得我家在哪吗”，可能被误判为修改地址，使保存的地址失效。
- 选择地点或同时修改起点时，价格问题可能被候选列表或新摘要覆盖。
- 最终摘要未附带上车地点的具体地址；该地址仍保存在状态及 GUI 参数中。

真实模型、地图服务、语音接口和安卓设备的端到端流程仍需联调。本版本适合开发验证，不能据此视为已完成真实叫车流程。
