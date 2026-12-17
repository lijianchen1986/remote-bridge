# 远桥 · Remote Bridge

运行在 Windows 电脑上的持续命令行服务。手机浏览器通过公网 HTTPS 和 WSS 连接电脑上的长期 PowerShell：

- **交互终端**：xterm.js 完整渲染 PowerShell、Codex、Vim 等全屏交互程序；默认使用终端下方的网页原生输入框编辑，发送时以终端粘贴加回车送入当前程序。右下方浮动胶囊在“网页输入”和“终端按键”两种模式间切换。

## 部署概览

- 默认监听：`127.0.0.1:8000`，不直接监听局域网或公网。
- 公网入口：由用户自行选择的支持 HTTPS、WebSocket 的反向隧道服务提供，例如 Cpolar 或 Cloudflare Tunnel；不要把本机端口直接映射到公网。
- Windows 登录自启动：可通过 `scripts/install-autostart.ps1` 安装计划任务。
- 首次使用先运行 `uv run remote-console set-credentials` 创建所有者账户。
- 登录方式：用户名和密码，没有 TOTP、动态验证码、二维码绑定或登录设备列表。

如果忘记密码或想换成自己更容易输入的密码，在电脑项目目录停止服务后执行：

```powershell
.\scripts\stop.ps1
uv run remote-console set-credentials
.\scripts\start.ps1
```

命令会隐藏输入密码并要求确认。用户名可省略以保留当前用户名，或通过 `--username` 修改。密码至少 12 个字符。

## 登录与长期会话

- 登录接口只验证用户名和 Argon2id 密码哈希，保留失败限流。
- 成功后在 SQLite 创建随机会话，只保存令牌 SHA-256 摘要。
- 浏览器 Cookie 为 `HttpOnly`、`SameSite=Lax`，HTTPS 代理下为 `Secure`，持久时间 400 天。
- 每次已认证的普通 API 使用都会重新签发同一持久 Cookie，实现滚动续期。
- 服务端会话不因闲置、关闭浏览器、WSS 断开、Cpolar 隧道重连、Python 服务重启或 Windows 重启而过期。
- 用户记录包含 `credential_version`，会话记录绑定登录时的版本。每次请求都要求版本一致。
- 在网页“账户与密码”里修改用户名或密码，或在本机执行 `set-credentials`，版本都会递增并撤销全部旧会话。包括当前设备在内的所有旧 Cookie 立即失效，必须使用新凭据重新登录。
- 当前网页保留普通“退出登录”，只撤销当前会话；不提供查看或撤销其他设备的功能。手机丢失时直接改密码即可。

浏览器 Cookie 属于具体域名。隧道地址保持不变时可以持续免登录；若隧道服务分配了全新的域名，浏览器会把它视为另一个网站，需要再次输入用户名和密码。把令牌放入 URL 或跨域共享存储不安全，因此不采用。

## 已实现

- Python 3.13、FastAPI、Uvicorn，由 `uv` 管理虚拟环境、依赖和锁文件。
- Vue 3、TypeScript、Vite 手机页面，构建结果位于 `src/remote_console/static`。
- `pywinpty` 调用 Windows ConPTY，每个对话保持一个长期运行的 PowerShell。
- 新建交互终端的工作目录通过手机端 Windows 文件夹选择器设置：打开时自动定位服务端默认目录，可列出磁盘、返回上一级、进入子文件夹并选择当前文件夹；目录浏览接口要求登录。
- 终端是绑定工作目录的长期条目，PowerShell 是可替换的运行进程：手动停止、Shell 执行 `exit` 或服务异常后，界面保留最后一次终端画面供只读查看，右上角方形停止按钮变为绿色三角启动按钮；点击后在相同目录创建全新的 PowerShell。最后画面只缓存在当前服务内存中，服务端重启后不保留；只有删除终端才移除条目。
- 新建会话统一保存为 `terminal`。交互终端通过二进制 WSS 传输原始 ConPTY 字节，并由 xterm.js 负责显示。
- `@xterm/xterm` 与 FitAddon 渲染交互终端；连接、断线重连和窗口尺寸变化都会同步 PTY 的列数、行数。
- 轻点终端会聚焦输入并唤起手机输入法；在终端上滑动只滚动历史，拖动识别后会立即释放输入焦点，避免键盘遮挡画面。
- 键盘收起时应用壳占满 `100dvh`；键盘弹出时只把外壳高度缩短为键盘上方可见高度，不使用 iOS 各版本不一致的 `visualViewport.offsetTop` 来移动整个页面。标题栏始终固定在顶部，PTY 行列数在键盘动画稳定后只调整一次，Codex 输入行和网页输入框会保留在键盘上方。
- 网页输入框由浏览器原生管理光标、长按选择和删除；`Enter` 发送、`Shift+Enter` 插入换行、发送按钮统一提交。若当前程序已启用括号粘贴，则整段文本作为一个粘贴边界发送后再回车；未启用括号粘贴时，多行会合并为一行，避免被误当成多条命令。
- 键盘打开时输入区不再叠加 Home 指示条安全区；键盘关闭时安全区也会扣除多余留白，避免安装成独立应用后出现高空白带。
- 离开手机应用或切到浏览器时会清空未提交的输入法组合并释放 xterm 输入焦点；同时过滤 xterm 的终端焦点上报序列 `CSI I` / `CSI O`，不让焦点切换被当成命令字符送入 PowerShell/Codex，避免乱码和提示音。
- 刷新或重连时，服务端重放的原始历史画面会在 xterm 中解析，但解析期间禁用所有终端自动应答和输入事件；服务端发送 `replay_complete` 且队列清空后才恢复真实输入，避免重放里的终端查询被回答成乱码命令。
- iOS 主屏幕独立应用从后台恢复时，不信任可能仍显示为 OPEN 的旧 WebSocket：离开超过短暂阈值后强制创建新连接并重新订阅；实时连接带应用层心跳，45 秒没有收到任何响应会自动替换僵死连接。
- 语音输入参考 Canopy Studio 接入豆包流式语音识别模型 2.0：浏览器采集麦克风并降采样为 16kHz 单声道 PCM，经认证后的本机 WSS 转发给字节；API Key 只保存在电脑端，不进入浏览器。
- 微信式按住说话：按住录音、左滑取消、右滑转文字、中间松手识别后直接提交；转文字结果追加到网页输入框并聚焦编辑。离开应用、锁屏或取消录音时不会发送。
- 交互终端环境中强制设置 `TERM=xterm-256color`、`COLORTERM=truecolor` 并移除继承的 `NO_COLOR`，不受启动服务时父进程 `TERM=dumb` 影响。
- 后端为每个活动终端保留有上限的原始输出快照；浏览器锁屏或 WSS 断线后可以重建当前终端画面。
- 同一对话的后续消息直接送入同一个进程，可进入 Python 等交互式程序并继续回答。
- 事件分为 `user_message`、`output_append`、`output_replace`、`prompt`、`state` 和 `closed`。
- `output_replace` 支持无换行提示和临时行更新；服务端整理控制序列并过滤终端回显。
- PowerShell 提示符携带经过编码的 `$PWD`；网页不显示完整终端提示符，但在每次提示符返回时更新顶部“当前目录”。因此 `cd ..` 或切换盘符即使没有标准输出，也会显示“已送达”并更新实时目录。
- SQLite 保存账户、持久登录和对话元数据；每个对话一个追加写入的 JSONL 文件。
- 事件使用单调序号；断线期间命令继续，重连按最后序号补发并去重。
- 关闭网页、锁屏、退出登录、WSS 断线或域名变化都不会关闭对话。
- “中断程序”发送 `Ctrl+C`，保留对话；“关闭对话”结束整个进程树，之后不能输入。
- 服务端停止或重启后原进程不能恢复，历史保留并标记“服务端中断”。
- 输出上限、输入长度限制、慢客户端重新同步、移动端安全区、自动重连、历史分页和已关闭记录删除。

首版不包含语音消息保存与回放、文件上传下载或多人账户。图形桌面程序和 UAC 提权仍不属于支持范围。交互终端中的屏幕内容保存在活动会话的有界内存中；服务端重启会结束原进程，只保留会话关闭状态。

## 在手机运行 Codex

1. 刷新网页并新建会话；新建窗口不再提供会话类型选择，统一创建交互终端。
2. 点击终端下方的网页输入框，输入并发送：

   ```powershell
   codex --no-daemon --yolo
   ```

3. Codex 的全屏界面由 xterm.js 直接显示；日常文字和粘贴使用网页输入框，审批菜单等需要逐键操作时点击浮动胶囊切换到“终端按键”模式。
4. 需要中断时使用网页顶部“中断程序”，它会向当前终端发送 `Ctrl+C`。
5. 离开页面或锁屏不会结束会话。重新进入同一会话时会先恢复服务端保留的终端输出，再继续实时传输。

旧式“文字对话”的界面选项和历史记录已删除，不需要兼容旧会话。

默认不需要点击黑色终端打字：在终端上点击或滑动只用于选择、滚动历史，不会弹出 xterm 的原始键盘。右下角浮动胶囊显示“终端按键”时，点击后隐藏网页输入并显示 `Esc / Tab / ⌫ / Enter / 方向键`；胶囊随后显示“网页输入”，再次点击恢复输入框和语音入口。切换模式保留草稿，进入终端模式不会自动弹键盘，只有点击黑色终端区域才会让 xterm 直接接管输入。

## 语音输入

- 文字输入框左侧的微信风格圆形声波按钮进入语音模式，原位置变为键盘图标，可随时返回文字编辑。
- 按住“按住说话”开始采集，左右滑动超过阈值后显示取消、转文字或松开发送状态。
- 左滑取消：立即丢弃本次录音，不向终端发送任何数据，保留原草稿并留在语音模式。
- 右滑转文字：等待最终识别结果，将文字追加到原草稿，返回文字输入框并聚焦。
- 中间松手：等待最终识别结果，将“原草稿 + 识别文字”作为一行直接提交当前终端并回车；发送后留在语音模式。
- 已有草稿不会被覆盖；中文直接连接，英文单词之间自动补空格。终端断开时识别结果会回填输入框而不是丢失。
- 录音最长 60 秒；无音、超时、权限拒绝和连接中断都有明确提示，不保存音频文件或日志。

本机复用了 Canopy Studio 已配置的豆包 API Key，并保存到 `data/console.sqlite3` 的 `app_settings` 表中；可通过本机命令替换：

```powershell
uv run remote-console set-speech-key
# 或从 Canopy Studio 的本机配置导入
uv run remote-console set-speech-key --from-env-file "$env:LOCALAPPDATA\Canopy Studio\config\canopy-studio.env"
```

默认地址为 `wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream`，资源为 `volc.seedasr.sauc.duration`，可在启动环境中用 `RC_DOUBAO_ASR_WS_URL`、`RC_DOUBAO_RESOURCE_ID` 和 `RC_SPEECH_MAX_SECONDS` 调整。

## 添加到手机主屏幕

- 手机侧栏底部账户行的最右侧提供“添加到手机屏幕”图标按钮；已经以独立应用方式打开时按钮自动隐藏。
- Android 的 Chrome/Edge 触发 `beforeinstallprompt` 后，点击按钮会调用系统安装提示。
- iPhone/iPad 不允许网页直接触发安装；点击按钮会打开 Safari 分享菜单的图文步骤：分享 → 添加到主屏幕 → 添加。
- `manifest.webmanifest` 配置独立窗口、名称“远桥”、主题色和 192/512/maskable 图标；iOS 使用独立主屏幕图标。
- Service Worker 只缓存页面外壳、脚本、样式、图标和清单。`/api/`、`/ws/`、登录 Cookie、命令和终端输出永不进入缓存。
- 离线时已安装的应用可以打开外壳，并明确显示“电脑暂时离线”。
- 安装后仍依赖同一 HTTPS 域名。Cpolar 更换全新域名时，旧桌面图标指向旧地址，需要删除后从新地址重新添加；登录也需在新域名重新输入。

## 日常操作

从项目根目录执行：

```powershell
.\scripts\start.ps1     # 启动；已运行时只报告 PID
.\scripts\status.ps1    # 查看 PID 和健康状态
.\scripts\stop.ps1      # 停止
```

`start.ps1` 会先执行 `uv sync`，然后启动 `.venv` 中的服务，日志写入 `data/logs`。服务不使用 pip、系统 Python 包或 `python -m venv`。

自启动任务已经安装。需要重新安装或移除时：

```powershell
.\scripts\install-autostart.ps1
.\scripts\uninstall-autostart.ps1
```

计划任务在 Windows 用户登录后启动；电脑尚未登录桌面时不会运行该任务。Cpolar 是独立服务。

## 账户恢复

手机丢失时不需要撤销设备列表。在电脑本机停止服务并运行：

```powershell
.\scripts\stop.ps1
uv run remote-console set-credentials
.\scripts\start.ps1
```

输入新密码后，凭证版本递增，所有手机和浏览器中的旧 Cookie 都会失效。即使旧设备仍保持 WSS，也会在数秒内因会话校验失败而断开。之后只在当前新设备登录。

也可以从任意已经登录的浏览器打开侧栏“账户与密码”，输入当前密码后修改用户名、密码，或两者一起修改。网页修改同样会使全部旧登录失效。

## 数据与恢复

```text
data/
  console.sqlite3                账户、登录会话、对话元数据
  conversations/<uuid>.jsonl     每个对话的显示事件
  logs/server.stdout.log
  logs/server.stderr.log
  remote-console.pid
```

事件示例：

```json
{"seq":3,"type":"output_append","ts":"2026-12-17T12:00:00.000+00:00","data":{"text":"42\n"}}
```

写入按对话串行执行，每项后刷新到磁盘。异常退出留下的不完整尾行会在恢复时截断。删除已关闭对话时，对应 SQLite 行和 JSONL 文件一起删除。

旧版数据库会在启动时原地迁移：添加凭证版本、撤销旧浏览器会话、删除 `totp_secret` 和 `last_totp_counter` 列，并通过 checkpoint 与 VACUUM 清理残留页。旧用户名和密码哈希保持有效，所以当前账户可以继续用原密码登录。

不要在输入框发送密码、私钥或访问令牌：输入和输出都属于 JSONL 对话记录。

## 开发与测试

```powershell
uv sync

Set-Location frontend
npm install
npm run build
Set-Location ..

$env:PYTHONUTF8 = "1"
uv run pytest -q
```

测试覆盖真实 Windows ConPTY、持久状态、无输出 `cd` 后的提示符/目录事件、终端原始字节流与尺寸调整、断线补发、滚动 Cookie、服务重启保留登录、修改凭据使全部旧会话失效、旧数据库迁移、TOTP 字段清除和旧会话撤销。

公网协议测试与真实 Edge 手机视口测试需要提供测试账户密码，不再读取任何凭据文件：

```powershell
$env:RC_TEST_USERNAME = "owner"
$env:RC_TEST_PASSWORD = "你的测试账户密码"
$env:RC_TEST_BASE_URL = "https://your-tunnel.example"

uv run python scripts/e2e_cpolar.py --base-url $env:RC_TEST_BASE_URL
node frontend/scripts/ui_smoke.mjs $env:RC_TEST_BASE_URL
node frontend/scripts/persistence_smoke.mjs $env:RC_TEST_BASE_URL
node frontend/scripts/terminal_smoke.mjs $env:RC_TEST_BASE_URL
node frontend/scripts/codex_smoke.mjs $env:RC_TEST_BASE_URL
node frontend/scripts/pwa_smoke.mjs $env:RC_TEST_BASE_URL
node frontend/scripts/voice_smoke.mjs $env:RC_TEST_BASE_URL
```

交互测试会创建并清理测试会话，最后退出测试用登录会话。`persistence_smoke.mjs` 用真实 Edge 持久配置登录，完全关闭浏览器进程再重新启动，确认无需再次登录。`terminal_smoke.mjs` 在手机视口验证 xterm、网页原生输入与删除、原始键盘切换、整屏光标定位、`Ctrl+C` 和刷新回放；`codex_smoke.mjs` 会实际启动 `codex --no-daemon --yolo`，确认 TUI 画面正常且没有 `TERM=dumb` 警告，然后中断退出。`pwa_smoke.mjs` 验证清单、图标尺寸、Service Worker、安卓安装事件、离线外壳和 iPhone 操作指引。`voice_smoke.mjs` 使用 Edge 模拟麦克风播放 `artifacts/voice-test.wav`（“请帮我查看当前目录”），真实调用豆包接口并验证左滑取消、右滑回填和中间直接发送。截图输出到 `artifacts/`。

常用配置环境变量：`RC_DATA_DIR`、`RC_DEFAULT_CWD`、`RC_MAX_CONVERSATIONS`、`RC_MAX_INPUT_CHARS`、`RC_MAX_OUTPUT_BYTES`、`RC_COOKIE_MAX_AGE_SECONDS`、`RC_COOKIE_SECURE`、`RC_ALLOWED_ORIGINS`。

## 安全边界

- 公网只暴露经过认证的网页网关；服务只监听回环地址。OpenSSH 未启用，也没有把 SSH 端口交给 Cpolar。
- 密码使用 Argon2id。登录与修改凭据有失败限流；POST/DELETE 要求 `X-RC-CSRF`，WSS 校验 `Origin`。
- 会话令牌不写入 URL。撤销或修改凭据后，即使原 Cookie 被复制也不能再通过数据库版本校验。
- Cpolar 临时域名不是秘密。当前方案已取消二次验证，长期 Cookie 的安全依赖强密码、手机锁屏、HTTPS 和及时改密；手机丢失后应立即在电脑上运行 `set-credentials`。
- Cpolar 在公网入口终止 TLS，服务商一侧理论上可接触解密流量。若要求入口也不可见，需要自控入口或额外加密层。
- 命令以运行 Python 服务的 Windows 账户权限执行。需要更低权限时可改用专用 Windows 账户运行计划任务，并确认它能访问工作目录和工具。

## 代码结构

```text
src/remote_console/
  main.py         登录、持久 Cookie、凭据修改、WSS 和静态文件
  manager.py      对话生命周期、事件编号、缓存与重连
  normalizer.py   ConPTY 文本整理与回显过滤
  terminal.py     Windows ConPTY 适配与进程树终止
  storage.py      JSONL 追加、恢复与分页
  db.py           SQLite 元数据、凭证版本与旧库迁移
  security.py     密码、令牌与限流
  cli.py          服务启动与本机凭据设置
frontend/         Vue 3 手机页面与 Edge 界面测试
tests/            后端、迁移与真实 ConPTY 自动测试
scripts/           启停、状态、自启动与 Cpolar 端到端测试
```
