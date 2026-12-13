---
title: Google Colab 集成 Ming-3.0-tts 配置与使用指南
layer: 05-guides
status: implemented
last_verified: 2026-12-13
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

脚本会自动使用项目 `.venv` 安装以下 4 个纯 Python 依赖并完成连通性体检：
- `google-auth`
- `google-auth-oauthlib`
- `websocket-client`
- `keyring`

### 方法 B：手动安装与体检

```powershell
uv pip install --python .\.venv\Scripts\python.exe google-auth google-auth-oauthlib websocket-client keyring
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

---

## 三、GPU 规格与 Ming 3.0 权重说明

### 1. GPU 算力规格（默认匹配 RTX 3080 相当算力）

在 **「GPU 算力规格」** 选择 **「自动选择」** 时，程序按以下优先级挑选当前账号可用、且最接近本地 RTX 3080（20GB）推理性能与性价比的 GPU：

| 优先级 | GPU 型号 | 显存 | 适用权重 | 说明 |
| --- | --- | --- | --- | --- |
| 1（默认） | **L4** | 24GB | `0.5b` / `tiny` | 最接近 RTX 3080 20GB 推理能力与性价比，24GB 显存可跑 tiny |
| 2 | G4 / A10G | 24GB | `0.5b` / `tiny` | 中高端推理卡 |
| 3 | V100 / T4 | 16GB | `0.5b` | 16GB 显存，适合 `0.5b`（T4 消耗速率最低 ~1.1 CU/h） |
| 4 | A100 / H100 | 40–80GB | `0.5b` / `tiny` | 极快但计算单元消耗高，建议仅在长视频急需时手动选用 |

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
  1. 本地引擎启动后优先处理不含数字符号的普通句；
  2. 同时在后台并发拉起 `1–4` 个 Colab GPU 实例并安装 `pynini==2.1.6`；
  3. Colab 实例就绪后优先抢占含数字符号的句子，做完后再协助分担普通句；
  4. 若普通句已全部做完而 Colab 仍在启动/处理中，本地会等待 Colab 完成数字符号句；**只有当所有 Colab 实例均启动失败或彻底不可用时，才自动回退由本地兜底并记录警告日志**。

---

## 五、实例生命周期与自动释放（防止白白消耗计算单元）

1. **跨视频复用**：整批队列处理多个视频期间，Colab 实例保持预热常驻，不会每个视频结束后重新部署（避免反复等待 1–3 分钟装环境和下权重）。
2. **队列完成后空闲自动释放**：整批队列或重配任务结束后开始倒计时（默认 **5 分钟**，可在 GUI 设置 `0–120` 分钟，设为 `0` 表示结束后立刻释放）。主界面右下角状态栏实时显示倒计时。
3. **手动与兜底释放**：
   - 在 **「Colab 算力…」** 界面可随时点击 **「立即释放全部实例」** 或 **「清理远端残留实例」**；
   - 关闭 VideoLingo 主窗口时会自动释放全部由本应用拉起的 Colab 实例；
   - 长视频运行超过 1 小时时，客户端会在 Proxy Token 到期前自动续期，避免 401/404 断连。

---

## 六、常见报错排查

| 现象 | 原因 | 解决方法 |
| --- | --- | --- |
| 查询余额提示 `401` / 刷新失败 | 授权过期或未勾完整权限 | 点「退出登录」后重新点「登录 Google 账号…」并完整同意授权 |
| 分配实例返回 `HTTP 412` | 当前账号同时打开的 Colab 运行时达到上限 | 减少并发实例数，或点击「清理远端残留实例」关闭网页端未释放的笔记本 |
| 分配实例返回 `HTTP 502/503` | 该型号 GPU 暂时资源紧张，或新账号未在网页接受条款 | 在浏览器打开 `https://colab.research.google.com/` 登录一次同意条款，或改选 `T4` / `L4` |
| 连接超时 / 无法登录 | 网络无法直连 Google | 在「代理」填写本地代理地址（如 `http://127.0.0.1:7890`） |
