---
title: Google Colab 集成 Ming-3.0-tts 配置与使用指南
layer: 05-guides
status: implemented
last_verified: 2026-12-18
---

# Google Colab 集成 Ming-3.0-tts 配置与使用指南

本文档说明如何在 Windows 环境下配置并使用 Google Colab 计算单元运行 **Ming-3.0-tts**，实现：
- **本地 + Colab 混合负载均衡**（按完成速度动态领取任务，绝不重复分配）；
- **仅 Colab 模式**（配音全程在云端跑，释放本地显卡做其他事）；
- **含数字 / 百分比 / 货币 / 单位符号的句子优先派往远程 Linux**（自动安装 `pynini` FST 文本正则化，解决 Windows 下 `pynini` 缺失导致的数字读法不准问题）；
- **多实例并发**（1–4 个 Colab GPU 实例并行）与 **整批队列完成后空闲自动释放**。

---

## 一、Windows 本地依赖安装（无需 WSL2 / 无需 Docker）

本集成采用纯 Python 直连 Google Colab 后端 API + Jupyter Kernel WebSocket，**不需要安装 WSL2，也不需要单独配置 GCP 项目**。

### 方法 A：一键脚本（推荐）

双击项目根目录的 `SetupColab.bat`，或在终端执行：

```powershell
.\SetupColab.bat
```

脚本会自动使用项目 `.venv` 安装以下 5 个纯 Python 依赖并完成连通性体检：
- `google-auth>=2.29.0`
- `google-auth-oauthlib>=1.2.0`
- `websocket-client>=1.7.0`
- `keyring>=25.0.0`
- `requests>=2.31.0`（通常已随主依赖安装）

### 方法 B：手动安装与体检

```powershell
uv pip install --python .\.venv\Scripts\python.exe google-auth google-auth-oauthlib websocket-client keyring requests
.\.venv\Scripts\python.exe scripts\setup_colab.py --check
```

---

## 二、登录 Google 账号与代理配置

1. 打开主界面工具栏 **「Colab 算力…」**，或 **「设置…」→「Colab 算力（TTS）」**。
2. 如需代理访问 Google 服务，在 **「代理」** 输入框填写（例如 `http://127.0.0.1:7890`），留空则跟随系统/环境变量（`HTTP_PROXY` / `HTTPS_PROXY`）。
3. 点击 **「登录 Google 账号…」**：
   - 点击 **「打开浏览器授权」**，使用已开通 Colab Pro / Pro+ 或拥有计算单元余额的 Google 账号同意授权；
   - 复制页面显示的授权码（Authorization Code），粘贴回输入框并点 **「完成登录」**；
   - 令牌保存在 Windows 凭据管理器（`keyring`），无需每次重复登录。
4. 登录后点击 **「刷新余额与算力规格」**，即可看到：
   - 订阅等级（Free / Pro / Pro+）
   - **可用算力单元余额（CCU）** 与当前消耗速率（CU/h）
   - 账号当前有权分配的 GPU 规格列表（如 `T4` / `L4` / `A100` / `H100`）。

> 可选：如本机已配置 `gcloud auth application-default login`（需带 `--scopes=openid,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/colaboratory`），可将认证方式切为 **「gcloud ADC 凭证」**。

### 代理规则注意事项（Clash / Mihomo / v2rayN 必看）

如果你使用的是**规则模式（Rule）**代理工具，请务必注意以下三点，否则可能出现「能登录、能看到余额甚至能分配出实例，但连上 GPU 时失败」的现象：

1. **必须把 `colab.dev` 加入代理规则（最常见坑点）**：
   - 登录和申请实例走的是 `colab.research.google.com` 与 `*.googleapis.com`；
   - **真正分配出来的 GPU 运行时和 Jupyter WebSocket 走的是动态域名 `*.prod.r.colab.dev`**（例如 `8080-gpu-l4-s-...prod.r.colab.dev`）。
   - 很多自带规则集默认只代理 `google.com` / `googleapis.com` 而漏掉 `colab.dev`，会导致分配成功但连 `/api/kernels` 时直连超时或报 `SSLEOFError` / `UNEXPECTED_EOF_WHILE_READING`。
   - **Clash / Mihomo 配置示例**（将 `PROXY` 替换为你的代理策略组名称）：
     ```yaml
     rules:
       - DOMAIN-SUFFIX,colab.dev,PROXY
       - DOMAIN-SUFFIX,colab.research.google.com,PROXY
       - DOMAIN-SUFFIX,googleapis.com,PROXY
       - DOMAIN-SUFFIX,googleusercontent.com,PROXY
     ```
   - **v2rayN / Xray 路由示例**：在代理域名列表中补充 `domain:colab.dev`（以及 `domain:colab.research.google.com`、`domain:googleapis.com`）。
   - 若不想改规则文件，临时切换到**全局（Global）模式**也可解决。

2. **代理读取优先级与 WebSocket 要求**：
   - 优先级：**界面「代理」输入框（推荐，格式 `http://127.0.0.1:7890` 或 `socks5://127.0.0.1:7890`）** ＞ **环境变量（`HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`）** ＞ **Windows 系统代理**。
   - 控制台 REST API（HTTPS）与 Kernel 代码执行（`wss://` 长连接 WebSocket）均会沿用上述代理；请勿使用会劫持或拦截 `wss://` TLS 握手的节点/透明中间件。

3. **出口节点地区与 HTTP 503 库存**：
   - Colab 会按你的代理出口 IP 就近路由机房（例如分配到 `asia-southeast1`）；当某个地区当前 `L4` 算力池临时饱和返回 `HTTP 503` 时，**切换到其他地区节点**（如日本 / 美国西海岸 / 新加坡）往往可以立刻分到。
   - 在「GPU 算力规格」选 **「自动选择」** 时，若首选 GPU（如 `L4`）连续 `502/503/504`，程序会自动降级尝试下一档可用 GPU（如 `G4` / `A10G` / `T4`）。

---

## 三、GPU 规格与 Ming 3.0 权重说明

### 1. GPU 算力规格（默认优先 T4）

在 **「GPU 算力规格」** 选择 **「自动选择」** 时，程序按以下优先级挑选当前账号可用、性价比最高的 GPU（`0.5b` 默认优先 T4，`tiny` 需 24GB+ 显存优先 L4）：

| 优先级 | GPU 型号 | 显存 | 适用权重 | 说明 |
| --- | --- | --- | --- | --- |
| 1（默认） | **T4** | 16GB | `0.5b` | 入门省算力，消耗速率最低（~1.32 CU/h），适合 `0.5b` |
| 2 | **L4** | 24GB | `0.5b` / `tiny` | 24GB 显存支持 `0.5b` / `tiny`（~2.73 CU/h，固定 High-RAM） |
| 3 | G4 / A10G | 24GB | `0.5b` / `tiny` | 中高端推理卡（G4 固定 High-RAM） |
| 4 | V100 | 16GB | `0.5b` | 16GB 显存，适合 `0.5b` |
| 5 | A100 / H100 | 40–80GB | `0.5b` / `tiny` | 极快但计算单元消耗高，建议仅在长视频急需时手动选用 |

### 2. Ming 3.0 权重选择

- 默认 **「跟随本地设置」**（自动识别 `dubbing.model` 目录/名称是 `0.5b` 还是 `tiny`）；
- 也可手动指定 `Ming-3.0-tts-0.5b` 或 `Ming-3.0-tts-tiny`；
- **注意**：在「本地 + Colab 负载均衡」混合模式下，强烈建议保持与本地权重一致，否则同一视频的不同句子可能出现轻微音色质感差异（界面会弹出橙色提醒）。

---

## 四、音色自动同步与数字符号优先调度

### 1. 音色与参数完全一致

- 远端 Colab 实例使用与本地相同的合成参数（固定随机种子 `1895`，`max_length=24`，标准响度 `-16 LUFS` 与时间适配）。
- **内置音色（32 款）**：直接在 Colab 走 `IP` 模式合成；即使本地外置盘未挂载，`仅 Colab` 模式也可直接使用内置音色。
- **本地特有音色 / Studio 上传音色 / 从视频自动截取的音色**：Colab 运行时会自动通过内容 SHA-256 校验去重，将参考音频和参考文本上传到远端并同步注册到 Colab 的 `studio/data/uploads/index.json`，确保音色与本地一致。

### 2. 动态负载均衡与数字符号优先远程

- **防重复分配**：所有待合成句子进入中心任务队列；每个本地/Colab worker 按自身完成速度动态领取 `PENDING` 句子，领取即原子锁定为 `IN_FLIGHT`。只有当某台算力节点报错时，该句才会被安全重派给其他健康节点（优先避开失败过的节点），绝不重复合成。
- **数字符号优先 Linux**：包含数字（`0-9` / `０-９`）、百分比/千分比（`%` / `％` / `‰`）、货币（`$` / `€` / `£` / `¥` / `￥`）、温度及数学符号（`℃` / `℉` / `±` / `×` / `÷` 等）的句子会标记为远程优先。
- **混合模式（`hybrid`）执行策略**：
  1. 本地引擎就绪后**立即**优先处理不含数字符号的普通句（不等 Colab 部署完成）；
  2. 同时在后台并发拉起 `1–4` 个 Colab GPU 实例并安装 `pynini`；
  3. Colab 实例就绪后优先抢占含数字符号的句子，做完后再协助分担普通句；本地与 Colab 每完成一句都会实时输出进度、耗时拆分（Colab 会显示 `耗时 Xs（推理 Ys / 传输 Zs）`）与剩余句数；
  4. 若普通句已全部做完而 Colab 仍在启动/处理中，本地会等待 Colab 完成数字符号句；**只有当所有 Colab 实例均启动失败、连续合成报错熔断或彻底不可用时，才自动回退由本地兜底并记录警告日志**。

### 3. 推理与传输加速（v4.3.37）

- **定向复数/STFT 兼容层 + TF32**：针对 Colab PyTorch 2.10+ 的 `bcomplex32` 缺失算子问题，改用只包装复数/FFT/STFT 与复数二元运算的定向兼容层（替代拦截全量算子的 `TorchFunctionMode`，消除逐算子 Python 调度拖慢），并开启 CUDA TF32 与 `torch.no_grad()` 推理。
- **长连接与会话复用**：Jupyter Kernel `wss://` 执行通道采用按实例复用的长连接（收到首帧前若断流会自动重连一次）；HTTP 控制面与文件下载复用线程级 Keep-Alive `requests.Session`，并对返回 `403/404` 的 `/files/` 端点自动记忆跳过，直连 `/api/contents/`。
- **无损 FLAC 传输与捎带清理**：远端合成结果以无损压缩 `.flac`（`PCM_16`）落盘回传并在本地解码为 WAV（传输体积较未压缩 WAV 缩小约 3–4 倍），旧临时文件随下一句 `synthesize_job` 的 `cleanup_rel_wavs` 捎带删除，免去每句第二次 WebSocket 清理握手。
- **逐句耗时拆分日志**：日志实时输出 `耗时 Xs（推理 Ys / 传输 Zs）`，直观区分远端 GPU 计算与跨境网络传输耗时。

### 4. 暂停后继续自动恢复 Colab 实例与 Token 刷新重试（v4.3.39）

- **暂停 → 继续自动拉起/补齐实例**：若配音启动阶段因网络/代理异常导致 Colab 启动失败（转由本地兜底），或运行中途个别实例断连失效，用户修复代理/网络后点击 **「暂停」→「继续」**，`_synthesize_distributed()` 会通过 `TaskRunner.current_resume_count()` 感知恢复并重新读取最新 Colab 配置（`dubbing.execution_mode`、`instance_count`、`accelerator`、`shape`、`model_variant`、`proxy`）：
  - 当无在线实例或在线实例数低于设置值时，自动调用 `pool.acquire_workers()` 重新拉起或补齐缺失实例；若配置签名已变更则按新设置重建；
  - 已存活且健康的热实例通过 `active_remote_slots` 原地保留，不会重复启动 worker 线程；
  - 若在暂停期间将执行模式改回「仅本地」，继续后不会再拉起 Colab 实例。
- **同编号替换实例调度复位**：新实例就绪后，调度器 `TTSScheduler` 会清除该 `slot_id` 在 `PENDING` 任务上的历史失败标记（`clear_worker_failures()`）并复位含数字回退/等待标记，使剩余含数字符号句重新优先派往 Linux `pynini`。
- **OAuth Token 刷新瞬时网络重试**：`ColabAuthManager._refresh_creds()` 对 `TransportError`、`SSLError`（如代理断流触发的 `SSLZeroReturnError`）、`ConnectionError`、`Timeout` 最多重试 3 次（退避 `1.0s`、`2.5s`，每次重建并关闭会话）；凭证彻底失效（如 `RefreshError`）仍立即报错提示重新登录。
- **失败槽位清理**：`ColabRuntimePool.acquire_workers()` 在实例启动失败或取消释放后会立即将其从内部 `_slots` 列表移除，防止残留 `released` 记录污染状态监控与后续恢复。
- **远端活跃实例自动发现与接管（v4.3.40）**：
  - `colab_api.py` 新增 `find_reusable_runtimes()`、`runtime_from_assignment()` 与 `list_kernels()`，可在应用重启后或本机未持有历史状态时探测当前 Google 账号下远端仍在运行的 GPU 实例；遇新分配请求返回 `HTTP 412`（实例数达上限）时也会兜底尝试接管已有活跃实例。
  - `ColabWorkerSlot.start()` 会在接管 VM 时优先复用已有活跃内核，且 `COLAB_MING_RUNTIME_PY` 通过 `globals().get("_STATE")` 保留已加载权重状态，避免重复装包或重复下载模型；`app/colab_settings.py` 状态表直接显示未纳管的远端活跃实例。
- **Proxy Token 续期平滑换线与瞬时断链重连（v4.3.47）**：
  - `ColabClient` 按实例加锁串行刷新 Proxy Token；仅当 Token/URL 实际变更时以 `close_kernel_channel(runtime, force=False)` 延迟淘汰在途 WebSocket（标记 `retire_after_use` 待当前 `execute_code()` 结束后关闭），避免后台 `colab-keepalive` 跨线程关闭正在 `ws.recv()` 的句柄触发 Windows `WinError 10038`；同时在 `ch.lock` 内统一管理长连接、将 `settimeout()` 纳入预帧重连并在握手 `401` 时自动刷新 Token 一次；`ColabWorkerSlot.synthesize()` 对传输层 `ColabWsDisconnectedError` 在未释放/未取消时自动重连同一活跃 Kernel 重试本句一次。

---

## 五、实例生命周期与自动释放（防止白白消耗计算单元）

1. **跨视频复用**：整批队列处理多个视频期间，Colab 实例保持预热常驻，不会每个视频结束后重新部署（避免反复等待 1–3 分钟装环境和下权重）。
2. **队列完成后空闲自动释放**：整批队列或重配任务结束后开始倒计时（默认 **5 分钟**，可在 GUI 设置 `0–120` 分钟，设为 `0` 表示结束后立刻释放）。主界面右下角状态栏实时显示倒计时。
3. **手动与兜底释放**：
   - 在 **「Colab 算力…」** 界面可随时点击 **「立即释放全部实例」** 或 **「清理远端残留实例」**；
   - 关闭 VideoLingo 主窗口时会自动释放全部由本应用拉起的 Colab 实例；
   - 长视频运行超过 1 小时时，客户端会在 Proxy Token 到期前自动续期，避免 401/404 断连；
   - **远端实时对账与 UI 自动同步（v4.3.45）**：`ColabRuntimePool.fetch_account_info()` 每次刷新都会拉取实时 `/tun/m/assignments`，自动剔除远端已消失的失效本地 `slot`、取消过期空闲计时器，并以实时列表数量覆盖滞后的 `/tun/m/ccu-info` `assignmentsCount`（归零时消耗速率同步置 `0`）；切入设置页「Colab 算力（TTS）」或打开独立弹窗时自动触发 `refresh_on_show()`，且释放/清理/2 秒轮询均会同步刷新上方账号状态栏。

---

## 六、常见报错排查

| 现象 | 原因 | 解决方法 |
| --- | --- | --- |
| 查询余额提示 `401` / 刷新失败 | 授权过期或未勾完整权限 | 点「退出登录」后重新点「登录 Google 账号…」并完整同意授权 |
| 分配实例返回 `HTTP 412` | 当前账号同时打开的 Colab 运行时达到上限 | 减少并发实例数，或点击「清理远端残留实例」关闭网页端未释放的笔记本 |
| 分配实例返回 `HTTP 502/503` | 该型号 GPU 暂时资源紧张，或新账号未在网页接受条款 | 在浏览器打开 `https://colab.research.google.com/` 登录一次同意条款，或改选 `T4` / `L4` |
| 实例已分配但连接 `*.prod.r.colab.dev` 报 `SSLEOFError` / `UNEXPECTED_EOF_WHILE_READING` | Clash/v2rayN 规则模式走了 `colab.research.google.com` 代理但把 `colab.dev` 放行直连，或当前代理节点断流 TLS | 在代理软件规则中添加 `DOMAIN-SUFFIX,colab.dev` 走代理，或更换节点并在设置中显式填写代理地址 |
| 运行中途因网络/代理波动导致 Colab 掉线或初始拉起失败 | 远端实例断开或刷新 Token 时遭遇 TLS/连接错误，已转由本地处理 | 恢复网络或切换代理节点后，点击主界面 **「暂停」→「继续」** 即可按当前设置自动重新拉起/补齐 Colab 实例，无需重跑整条视频 |
| 连接超时 / 无法登录 | 网络无法直连 Google | 在「代理」填写本地代理地址（如 `http://127.0.0.1:7890`） |
