# 滴滴查价子业务交接版

2026-12-23 · 业务名 `ride_quote` · 只预览车费，未授权叫车、下单或支付。

- 规划模块先读 [BUSINESS.md](BUSINESS.md)，了解何时调用、何时追问、何时算成功。
- 测试人员看 [GUI_CASES.md](GUI_CASES.md)，包含 4 个成功样例、2 个边界样例、3 条实机记录和弹窗截图。
- 部署人员看 [RUNTIME.md](RUNTIME.md)，包含模型配置、语音、地点记忆、手机弹窗和设备要求。

## 先运行离线测试

在 Linux 上解压并进入本目录，建议使用 Python 3.11。依赖安装完成后，无需 API 凭证、ADB 或手机。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-gui.txt
python -B acceptance/run_cases.py
```

末尾应显示 `Ran 6 tests` 和 `OK`。如需留存本次结果，可将标准输出重定向至新的 JSONL 文件。

## 使用自己的设备查价

1. 执行 `cp .env.example .env`，在本机填写需求模型、滴滴地图和 GUI 模型配置。不要将填写后的文件发给他人。使用 UI-Venus 时按示例启用对应配置，服务地址填当前实际运行的节点。
2. 执行 `source .env` 和 `unset AUTOGLM_MAIN`。先运行 `python main.py` 检查对话，此时不会操作手机。
3. 确认滴滴可使用、ADB Keyboard 已启用，并用 `adb devices` 查到设备编号。将下方占位符换成该编号，再运行查价命令。

```bash
SERIAL='替换为设备编号'
python main.py --device-id "$SERIAL" --run-gui
```

默认在终端回答。若需在手机上选门和确认价格，按 [弹窗安装说明](RUNTIME.md#在手机上确认地点与报价) 构建、安装打车助手后，在上面的命令末尾加 `--confirm-ui phone`。首次行程确认仍在终端。

原开发机若已配置 `~/.config/ride-clarification/gui-provider`，程序会优先调用本机的 245 集群连接脚本。该脚本和个人配置不随包分发。新机器没有此配置时，直接使用环境变量。包内含模型启动示例，不含模型权重、推理服务或已签名 APK。

## 代码与交接范围

| 入口 | 作用 |
| --- | --- |
| `main.py`、`agent.py`、`state.py` | 接收需求、追问、保存状态并核对整趟行程 |
| `address_service.py`、`memory_service.py` | 查询地图地点、读取常用地点 |
| `gui_controller.py`、`gui_session.py` | 启动执行器、暂停询问、恢复并汇总结果 |
| `gui_executor/` | 读取页面、解析模型动作、检查点击目标和最终报价。保留上游许可与来源 |
| `phone_dialog.py`、`android_dialog/` | 手机弹窗通信、Android 源码和构建脚本 |
| `acceptance/` | 独立测试脚本、模拟控件树、逐轮结果，不参与正常业务运行 |

目前运行入口仍为命令行。交接测试使用模拟规划模块，正式队列适配尚待接入。接入时可将交互模式下 `GUISession.run()` 的 `goal_satisfied` 和 `message` 映射到 `success` 和 `description`，保留 `status` 等字段。遇到 `needs_requirement` 需先回到需求确认。不要用进程退出码判断查价成功。

源码来自本次工作区，含未提交的 GUI 改进。未包含历史运行目录、个人地点数据库、API 密钥或原始手机日志。实际运行会生成本地记录，可能含行程和页面信息，分享前请检查。
