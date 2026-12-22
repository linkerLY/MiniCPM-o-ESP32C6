# MiniCPM-o 4.5 局域网实时语音陪聊机器人 (`v1.0.0`)

基于 **Waveshare ESP32-C6-ePaper-1.54** 开发板与本地 Windows PC（**RTX 5060 Ti 16 GB**）构建的零 API 费用、端到端实时流式 AI 语音陪聊机器人。所有代码、配置模板、脚本文档及本地运行时目录均收拢在 `MiniCPM-o/` 下，**本仓库仅提交源码与技术文档，不包含模型权重、音频文件与本地密钥**。

## 核心特性

- **端到端语音大模型（纯语音 INT4）**：PC 端部署 `MiniCPM-o 4.5`（NF4 4-bit 量化，`init_vision=False`），端到端理解语音并流式合成回复（首字音频延迟约 `1.2–2.3 s`）。
- **零显存联网扩展**：推理前通过本地 CPU INT8 **`faster-whisper-tiny`**（`0 VRAM`、`~0.27 s`）做意图路由，按需注入 **实时时间/日期**、**Open-Meteo 实时天气** 与 **必应国内版（`cn.bing.com`）精简百科摘要**；断网或普通闲聊零额外延迟。
- **零样本音色克隆**：仅将 4–6 秒干净参考音色传入 `init_token2wav_cache()` 控制 TTS 声线，**不喂入 LLM 系统提示词**，彻底避免模型复读参考音频台词。
- **低功耗 ESP32-C6 固件**：
  - 一键 `PWR` 开关聊天、长按 ≥ 3 s 硬件关机（`EXIO5=0`）、5 分钟无活动自动断电；
  - 静音停发（DTX）+ 200 ms 预缓冲 + `IMA-ADPCM`（4:1 压缩，`8.2 KB/s`）局域网明文 WebSocket；
  - **墨水屏局部刷新**（笑脸底图仅启动绘一次，仅局部更新 `LISTENING` / `THINKING` / `SPEAKING` 状态文字与电量）；
  - **双通道打断**：播放期间 `BOOT` 键 `< 150 ms` 瞬时闭音 + 句间停顿/强声双讲检测（含开播前 1 s 回声峰值自适应校准，防止外放误触发）。
- **终端实时中文交互日志**：PC 网关直接向 `stdout` 及 `logs/chat_live.log` 输出 UTF-8 格式的 `[用户]`、`[联网]`、`[回复]`、`[状态]`、`[跳过]`、`[错误]`。

## 系统架构概览

```mermaid
flowchart LR
    subgraph C6["ESP32-C6-ePaper-1.54 (无 PSRAM)"]
        MIC["ES8311 MIC (CH0)\n16kHz + DTX + 预缓冲"]
        SPK["NS4150B 功放\nvol=92, 45ms 稳态"]
        EPD["1.54寸 墨水屏\n局部刷新状态文字"]
        ENC["IMA-ADPCM\n20ms / 164B 帧"]
    end

    subgraph PC["Windows PC (RTX 5060 Ti 16GB)"]
        GW["FastAPI WebSocket 网关\n(:8765/ws, 信用窗口流控)"]
        ASR["faster-whisper-tiny\n(CPU INT8, 0 VRAM)"]
        WEB["WebContextHelper\n时间 / 天气 / Bing CN"]
        LLM["MiniCPM-o 4.5 (NF4 4-bit)\nToken2Wav 零样本音色"]
    end

    MIC --> ENC -->|"WS 二进制帧 (16B头+ADPCM)"| GW
    GW -->|"下行 ADPCM (24k->16k)"| ENC --> SPK
    GW <-->|"JSON 状态/控制/打断"| EPD
    GW --> ASR --> WEB --> LLM
    GW --> LLM
```

详细模块与线程设计请见 [docs/architecture.md](docs/architecture.md)，二进制帧与 JSON 协议请见 [docs/protocol-v1.md](docs/protocol-v1.md)。

## 硬件与运行环境要求

| 类别 | 实测配置 | 说明 |
| --- | --- | --- |
| 终端硬件 | Waveshare **ESP32-C6-ePaper-1.54** | ESP32-C6 QFN40, 160 MHz, 16 MB Flash, 无 PSRAM, Wi-Fi 6 |
| PC GPU | **NVIDIA GeForce RTX 5060 Ti 16 GB** | Blackwell (`sm_120`)，需 PyTorch `cu128`（模型常驻约 `13.1–14.8 GB` NVML 整卡显存） |
| PC 平台 | Windows 11 + PowerShell 5.1+ | Python `3.12.10` 独立 `.venv` |
| 固件工具链 | `arduino-cli` + Arduino-ESP32 Core `3.3.0` | 分区方案 `huge_app`，`CDCOnBoot=cdc` |

## 外部大容量资源与下载链接

本仓库**不包含**任何模型权重与参考音频，请按以下官方/镜像链接自行下载到 `MiniCPM-o/` 对应目录（全部下载脚本均支持自动直连）：

| 资源 | 体积 | 存放路径 | 官方 / 镜像链接 |
| --- | --- | --- | --- |
| **MiniCPM-o 4.5**（主模型） | ~18.6 GB | `models/MiniCPM-o-4_5/` | ModelScope: [OpenBMB/MiniCPM-o-4_5](https://www.modelscope.cn/models/OpenBMB/MiniCPM-o-4_5)<br>HuggingFace: [openbmb/MiniCPM-o-4_5](https://huggingface.co/openbmb/MiniCPM-o-4_5)<br>HF-Mirror: [hf-mirror.com/openbmb/MiniCPM-o-4_5](https://hf-mirror.com/openbmb/MiniCPM-o-4_5) |
| **faster-whisper-tiny**（CPU 意图识别 ASR） | ~75 MB | `models/faster-whisper-tiny/` | ModelScope: [Systran/faster-whisper-tiny](https://www.modelscope.cn/models/Systran/faster-whisper-tiny)<br>HF-Mirror: [hf-mirror.com/Systran/faster-whisper-tiny](https://hf-mirror.com/Systran/faster-whisper-tiny) |
| **PyTorch `2.8.0+cu128`** | ~3 GB | `.venv/` | [download.pytorch.org/whl/cu128](https://download.pytorch.org/whl/cu128)（由 `setup-pc-env.ps1` 安装） |
| **参考音色 WAV**（可选） | < 1 MB | `assets/ref_audio/*.wav` | 自行准备 `4–6 s`、`16 kHz` 单声道 PCM16 干净人声（无 BGM）；也可使用主模型自带 `models/MiniCPM-o-4_5/assets/*.wav`（如 `nezha.wav`、`haimianbaobao.wav`、`paimon__system_ref_audio.wav`） |

> 提示：若使用动画/影视角色干声作为音色参考，请仅限个人本地学习测试，勿提交版权音频到公开仓库。

## 目录结构

```text
MiniCPM-o/
├── .gitignore
├── README.md
├── start-voice-server.bat             # 一键启动批处理（当前窗口显示实时日志，关窗即停释放显存）
├── docs/
│   ├── architecture.md                # 端云协同架构、线程模型与显存/音色设计
│   ├── protocol-v1.md                 # C6 ↔ PC WebSocket + IMA-ADPCM 协议规范
│   ├── benchmark-m0.md                # RTX 5060 Ti 16G 显存/首字延迟实测报告
│   └── hardware-and-troubleshooting.md # 硬件引脚、TCA9554/ES8311 踩坑与排查手册
├── assets/
│   └── ref_audio/.gitkeep             # 参考音色目录（*.wav 已忽略）
├── server/
│   ├── config.yaml                    # 模型、音色、回复长度、联网城市与显存阈值配置
│   ├── requirements.txt               # Python 依赖清单（固定版本约束）
│   ├── app/
│   │   ├── main.py                    # FastAPI 入口、鉴权与 UTF-8 实时日志器
│   │   ├── session.py                 # 单设备会话、噪声门限、流控与防复读软重置
│   │   ├── protocol.py                # 16 字节二进制帧打包/解包
│   │   ├── audio_codec.py             # 自适应 IMA-ADPCM 编解码与 24k→16k 重采样
│   │   ├── web_tools.py               # CPU ASR、实时时钟、Open-Meteo 天气与必应搜索
│   │   └── engines/                   # OmniEngine 抽象、MockEngine 与 MiniCpmOEngine
│   ├── tools/                         # M0 基准测试与 PC 端协议模拟器
│   └── tests/                         # 单元与实网冒烟测试（11 项）
├── firmware/c6_minicpm_voice/
│   ├── c6_minicpm_voice.ino           # Arduino 入口
│   ├── epaper_config.h                # 板级引脚定义
│   ├── port_display.{h,cpp}           # 墨水屏底层 SPI 驱动（来自官方 BSP）
│   ├── wifi_secrets.h.example         # 本地 Wi-Fi / 网关 IP / Token 模板
│   └── src/
│       ├── bsp/board_power.{h,cpp}    # TCA9554 电源管理与防 I2C 锁存关机
│       ├── audio/{ima_adpcm,audio_engine}.{h,cpp} # ES8311、DTX、局部打断与看门狗
│       ├── net/ws_client.{h,cpp}      # 轻量级 RFC 6455 明文 WebSocket 客户端
│       ├── ui/epaper_ui.{h,cpp}       # 笑脸底图 + 局部刷新状态文字任务
│       ├── app/chat_app.{h,cpp}       # 一键开关聊天、按键防抖、重连与自动关机
│       ├── codec_board/               # 官方 BSP 音频板级配置
│       └── esp_codec_dev/             # 官方 ES8311 Codec 驱动
└── scripts/
    ├── setup-pc-env.ps1               # 创建 .venv 并安装 cu128 PyTorch 与依赖
    ├── download-model.ps1             # 自动测速选择最优源下载 MiniCPM-o 4.5
    ├── open-firewall.ps1              # 仅放行 Private 网络 8765 端口
    ├── run-server.ps1                 # 启动网关并在当前终端输出 UTF-8 中文日志
    ├── open-log-window.ps1            # 独立终端实时 tail logs/chat_live.log
    └── build-firmware.ps1             # 调用 arduino-cli 编译/烧录/串口监视
```

## 从零复现步骤

### 1. 创建 PC 虚拟环境

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\setup-pc-env.ps1
```

### 2. 下载模型权重

```powershell
# 下载 MiniCPM-o 4.5（自动测速 ModelScope / HuggingFace / HF-Mirror）
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\download-model.ps1

# 下载 CPU 意图识别小模型 faster-whisper-tiny（~75 MB）
.\MiniCPM-o\.venv\Scripts\python.exe -c "from modelscope import snapshot_download; snapshot_download('Systran/faster-whisper-tiny', local_dir='MiniCPM-o/models/faster-whisper-tiny')"
```

### 3. 配置参考音色与参数（`server/config.yaml`）

编辑 [server/config.yaml](server/config.yaml)：

| 配置项 | 当前默认值 | 说明 |
| --- | --- | --- |
| `server.device_token` | `change-me-c6-home` | 务必改为自定义口令，并与固件 `wifi_secrets.h` 保持一致 |
| `engine.ref_audio_path` | `../assets/ref_audio/peppa_boring_toy.wav` | 4–6 s 单句干净中文 WAV（可改用模型自带 `nezha.wav` 等） |
| `engine.max_new_tokens` | `180` | 单轮生成长度上限（中等回复约 12–20 秒） |
| `engine.max_reply_seconds` | `25.0` | 单轮下发音频硬上限（秒） |
| `engine.reset_every_turns` / `vram_reset_threshold_gb` | `4` / `14.2` | 周期/显存触发 KV Cache 软重置（不回填历史原文，防复读） |
| `web_search.enabled` | `true` | 开启 CPU ASR + 实时时间/天气/必应国内版搜索 |
| `web_search.default_city` / `default_lat` / `default_lon` | `北京` / `39.9042` / `116.4074` | 天气查询默认城市与坐标 |

### 4. 运行自动化测试

```powershell
# 运行全部 11 项单元测试与实网冒烟测试（无需 GPU 显存）
.\MiniCPM-o\.venv\Scripts\python.exe -m pytest .\MiniCPM-o\server\tests -v -s
```

### 5. 放行防火墙并启动网关

```powershell
# 按需以管理员运行一次（仅放行 Private 专用网络 TCP 8765）
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\open-firewall.ps1
```

**推荐方式（双击即用，关窗即停释放显存）**：
直接双击根目录下的 [start-voice-server.bat](start-voice-server.bat)——当前窗口会直接滚动显示 UTF-8 中文实时交互日志，**关闭该窗口或按 `Ctrl+C` 即自动停止服务并释放全部 GPU 显存**。

```powershell
# 也可在命令行启动（加 mock 可零显存联调）
.\MiniCPM-o\start-voice-server.bat
.\MiniCPM-o\start-voice-server.bat mock

# 或使用 PowerShell 启动脚本
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\run-server.ps1
```

### 6. 配置并烧录 ESP32-C6 固件

1. 复制 `firmware/c6_minicpm_voice/wifi_secrets.h.example` 为 `wifi_secrets.h`（已被 `.gitignore` 忽略），填入：
   - `WIFI_SSID` / `WIFI_PASS`
   - `SERVER_HOST`（PC 局域网 IPv4，如 `192.168.31.10`）
   - `SERVER_PORT`（默认 `8765`）
   - `DEVICE_ID`（如 `c6-01`）
   - `DEVICE_TOKEN`（与 `server/config.yaml` 一致）
2. 确认串口号（如 `COM7`）后编译并烧录：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\build-firmware.ps1 -Action Build
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\build-firmware.ps1 -Action Upload -Port COM7
```

3. 串口调试指令（波特率 `115200`）：输入 `I` 打印模式、Wi-Fi/WS、麦克风 `rms`/`peak`/`thr`、剩余堆内存；输入 `C` 触发测试提示音。

## 按键与交互说明

| 按键 / 事件 | 当前状态 | 动作 |
| --- | --- | --- |
| **`PWR`（GPIO2）** | 关机 / 待机 | 短按：开机并进入持续实时聊天 |
| **`PWR`（GPIO2）** | 聊天中 | 短按：断流、关功放，进入低功耗待机 |
| **`PWR`（GPIO2）** | 任意状态 | 长按 ≥ 3 s：刷 `BYE ZZ` 并 `EXIO5=0` 硬件断电 |
| **`BOOT`（GPIO9）** | 播报中 | 短按：`< 150 ms` 瞬时打断、关功放、切回 `LISTENING` |
| **`BOOT`（GPIO9）** | 待机 | 短按：开启聊天 |
| **语音打断** | 播报中 | 句间真实停顿 ≥ 240 ms 或强近场人声持续 100–120 ms 自动触发打断 |
| **空闲超时 5 分钟** | 无活动 | 自动拉低 `EXIO5=0` 硬件断电（电池供电 uA 级） |

## 实测指标（`v1.0.0`）

- **固件体积**：Flash `1,121,697 B`（35%），静态 RAM `54,892 B`（16%），运行时空闲堆约 `239 KB`。
- **端到端性能**：模型加载 `~22 s`，首字音频延迟 **`1.2–2.3 s`**，连续 15+ 轮对话无卡死。
- **显存水位**：静态 `~13.1–13.4 GB`，单轮推理 `~14.3–15.0 GB`（NVML 整卡，RTX 5060 Ti 16 GB），停止服务后回落至桌面 `~2.2 GB`。
- **CPU 联网组件**：`faster-whisper-tiny` INT8 转写 `~0.27 s`，**`0 VRAM`**。

## 相关文档

- [系统架构与模块设计](docs/architecture.md)
- [局域网实时语音协议 v1](docs/protocol-v1.md)
- [M0 基准测试与显存报告](docs/benchmark-m0.md)
- [硬件引脚与踩坑排查手册](docs/hardware-and-troubleshooting.md)
