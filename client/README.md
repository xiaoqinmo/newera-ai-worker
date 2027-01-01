# 新启年 AI 本地电脑客户端 v2

## 2.2.6 更新

- 本地电脑补齐 `preview` 预览链接工具：主站新增本地预览中继 `local_previews.py`（复用香港 `preview.newera2625.top` 域名与端口映射），本地电脑也能用 `preview(action=create, local_port=..., protocol=tcp, mode=domain)` 生成 HTTPS 预览链接（1 小时有效）；要求见开头说明（本地仅支持 HTTP/TCP、单次响应上限 8MB、不支持 WebSocket 长连接）。
- 修复 `/api/local/runtime/tool` 调用本地 `preview` 时被云电脑分配逻辑改绑到云端工具机的问题：`tools.py` 里设备分配覆盖 `worker_id` 时保留 `win-loc-*` 本地设备。
- 不再由系统自动启动 8090 静态预览服务：云端 Linux 工具机 `worker/agent.py` 移除 `preview_server_loop` / `preview_tunnel_loop` 的自动启动；本地客户端本来就不自动启动。静态/动态服务改由 AI 自己用 `terminal_exec` 启动（静态可用 8090，动态用 8100+），相关系统提示词、`terminal_exec` 描述同步更新，并去掉对 8090 的拦截。
- 本地引擎 `local_agent.py` 把 `preview` 加入主站桥接工具，并在系统提示中指导 AI：先起本机 HTTP 服务，再调 `preview` 返回公网 HTTPS 预览链接，不要用 `127.0.0.1`、不要改走 `cdn_deploy`。
- 本地 worker `local_worker.py` 新增 `/local_preview_proxy`，供主站预览中继转发 HTTP 请求到本机 127.0.0.1:<port>。
- 本地电脑的预览链接和云电脑一样走香港映射；`port_maps.py` 删除/到期清理对本地设备改调 `local_previews.stop()`，不再分发到工具机。

## 2.2.5 更新

- 修复本地任务“没做完却显示‘已经处理完成。’”：本地引擎原来在模型只回思考（无正文、无工具调用）时直接兜底“已经处理完成。”。
- 主站 `/api/local/runtime/llm` 增加返回 `finish_reason`，并在 `length` 或空回复时打印 `[local-llm]` 日志；`local_agent.py` 对 `length` 截断自动继续（最多 3 次），对空回复重试一次，仍为空则如实回复“模型这次没有返回有效内容…任务还没有完成”。

## 2.2.4 更新

- 本地引擎补齐工具：`browser_verify`、`browser_swipe`、`desktop_key`、`view_image`、`list_uploads`、`read_upload`、`view_upload_image`、`extract_upload`、`ask_user`、`design_guide`、`create_docx`、`create_pptx`、`create_xlsx`（内置 python-docx/python-pptx/XlsxWriter/lxml），并按用户要求**不加** `read_all_files`、`publish_file`。
- 主站桥接工具（本地引擎调用主站，定义从主站拉取）：`web_search`、`sso_info`、`dns_*`、`cdn_*`（`cdn_deploy` 需要用户确认面板点允许）、`mail_*`、`api_*`、`seven_*`、`mozhu_*`；`cdn_pull`、`mozhu_upload_image` 仅云端。
- 主站新增接口：`GET /api/local/runtime/tool_defs`、`POST /api/local/runtime/tool`、`GET /api/local/runtime/answer`；`/api/local/runtime/event` 会登记本地设备的 `ask_user` / `question` 为待回答问题，任务结束清理。
- 文件交付：`upload_file` 仍上传云端（附本机路径）；Windows 客户端里点卡片“打开所在文件夹”直接在本机资源管理器打开文件所在目录，本机没有该文件时自动回退云端下载；网页端照常云端下载（`app.js` + `MainForm.cs` WebMessageReceived）。

## 这一版是什么

- 客户端主界面直接内嵌新版网页版 `/chat` 聊天界面：`index.html`、`app.js`、样式、图标、xterm 等全部从安装目录 `ui\` 本地读取（经 WebView2 `WebResourceRequested` 拦截 `/chat` 与 `/static/*`），启动不等待远程页面；API、SSE、WebSocket、SSO 仍直连 `https://ai.newera2625.top`，所以网页版和客户端的登录态、会话、消息记录是同一份。
- 登录：首次启动进入聊天界面后自动跳转新启年 SSO；登录完成回到 `/chat` 后，客户端自动申请设备码、用当前登录态完成绑定，把本机加入账号的「本地电脑」列表；也可以继续用旧的已绑定令牌直接上线。
- 环境选择沿用网页版界面：新建任务时可选云电脑或本地电脑。选本地电脑的消息由客户端本机内置引擎直接执行，模型请求走主站模型网关，工具调用不再经主站逐个转发。
- 本地 Agent：`worker\local_worker.py` 新增 `/agent/run`、`/agent/stop`，`worker\local_agent.py` 在客户端进程内跑模型→工具循环；事件通过 `/api/local/runtime/event` 同步回主站，所以网页端也能实时看到思考、工具卡片、截图与最终回复。
- 本机工具：`terminal_exec`（默认 PowerShell，可切 Git Bash/cmd）、`write_file/read_file/edit_file/list_files/search_files/delete_file`、`desktop_launch/desktop_screenshot/desktop_click/desktop_double_click/desktop_type/desktop_key_combo/desktop_scroll/desktop_drag/desktop_windows/desktop_focus`、`wait`、`upload_file`。
- 项目目录：`C:\NewEraAI\projects\<对话ID>`，每个对话独立目录；附件在 `C:\NewEraAI\attach`；临时产物在 `C:\NewEraAI\build`、截图在 `C:\NewEraAI\shot`。提示词按本地 Windows 改写，明确不是云电脑、不出现 `C:\workspace\neswork` 云端路径。
- 托盘与自启：安装器按选项创建桌面/开始菜单快捷方式、写入 `HKCU\...\Run` 并带 `--minimized` 开机最小化到托盘；关闭主窗口默认隐藏到托盘。
- 安装器：安装前尝试结束旧版 `NewEraAI.exe` 进程树；沿用之前的自定义安装界面（选路径、选项、进度、完成启动）。

## 主站服务端改动（已部署到线上）

- `agents_sdk_engine.py`：`run_work_agent` 识别 `win-loc-*` 设备后转入本地直跑分支，不再走云端工作区与工具转发。
- `local_runtime_server.py`：监听客户端回传事件、转给原有 `emit`/LiveRecorder，结束后保存助手消息并 `done`；取消时通知客户端 `/agent/stop`。
- `app.py`：新增设备令牌鉴权接口
  - `POST /api/local/runtime/llm`：代理模型推理（返回 content / reasoning / tool_calls）；
  - `POST /api/local/runtime/event`：客户端事件回传；
  - `POST /api/local/runtime/shot`：截图入库并返回 `/shots/...`；
  - `POST /api/local/runtime/deliver`：交付文件登记为对话上传并返回下载地址。
- `agent_engine.py`：本地任务的上传附件提示改为本地 `C:\NewEraAI\attach` 与当前对话目录，不再写云端路径。

## 构建方式（本机 Linux 交叉编译，无需 Windows 编译机）

```bash
export DOTNET_ROOT="$HOME/.dotnet" PATH="$HOME/.dotnet:$PATH"
dotnet publish client/src/NewEraAI/NewEraAI.csproj -c Release -r win-x64 --self-contained true -o client/build/v2_local
# 把 NewEraAI.exe 放进 client/build/payload/app，并重新打 payload.zip（包含 app、ui、worker、python、git）
dotnet publish client/src/NewEraSetup/NewEraSetup.csproj -c Release -r win-x64 --self-contained true -o client/build/setup_out
```

## 验证情况

- 已实测：线上 `/api/local/runtime/llm` 代理返回正常；事件接口鉴权与路由正常；本地 Agent 循环用模拟模型跑通 write_file → edit_file → 最终回复与事件序列，项目目录隔离正确；Windows 编译机上已验证新版 worker 的 `/health`、PowerShell 与 Git Bash 终端及 `C:\NewEraAI\projects\...` 目录。
- 未在真机完整走完：最终 GUI 的 WebView2 本地资源拦截、SSO 登录后自动绑定、本地任务端到端（含壁纸/记事本）与安装器界面回归。最终打包已按你的要求改为在本机 Linux 完成，未再连接 Windows 编译环境。建议安装后先确认登录后设备是否上线，再新建本地任务发一句“在桌面上放一个蓝色壁纸”验证。
