# 硬件引脚与踩坑排查手册

本文记录 **Waveshare ESP32-C6-ePaper-1.54** 与 **Windows PC (RTX 5060 Ti 16 GB)** 联调过程中实测确认的硬件特性、根因与解决方案，方便复现与排障。

## 1. 板级引脚与电源域

### I2C 总线（`I2C_NUM_0`，`100 kHz`）
- `SDA = GPIO18`，`SCL = GPIO8`
- 总线设备：`TCA9554` (`0x20`)、`ES8311` (`0x18`)、`PCF85063 RTC` (`0x51`)、`SHTC3` (`0x70`)

### TCA9554 电源控制位
| 引脚 | 宏定义 | 功能 | 运行期策略 |
| --- | --- | --- | --- |
| `EXIO0` | `EXIO_EPD_PWR` | 墨水屏 `EPD3V3` DC-DC | 唤醒期间常开（支持快速局部刷新），关机时关闭 |
| `EXIO1` | `EXIO_AUDIO_PWR` | `AudioVCC`（ES8311 + MIC） | **运行时与软关机均保持常开**（仅电池断电由 `EXIO5=0` 统一切断） |
| `EXIO3` | `EXIO_PA_CTRL` | NS4150B 喇叭功放使能 | 仅在播放音频/提示音时打开，播完立即关闭省电 |
| `EXIO4` | `EXIO_LED_G` | 绿色状态灯 | 默认关闭 |
| `EXIO5` | `EXIO_VBAT_HOLD` | Q4 电池主电源锁存 | 启动拉高；长按 PWR ≥ 3 s 或 5 min 空闲拉低断电 |

### 音频与按键
- **I2S TDM**（`16 kHz / 16-bit / 2 slot`）：`MCLK=19`、`BCLK=21`、`WS=22`、`DIN=20`、`DOUT=23`
- **按键**：`PWR = GPIO2`（低有效）、`BOOT = GPIO9`（低有效）
- **电池采样**：`GPIO0`（分压 × 2，`analogReadMilliVolts(0) * 2`）

## 2. 已验证的硬件与工程踩坑清单

### ① USB 供电下软重启后 I2C 报 `ESP_ERR_INVALID_STATE`（`sda=0 scl=0`）
- **现象**：启动时 `[PWR] TCA9554 attempt failed: out=ESP_ERR_INVALID_STATE dir=ESP_ERR_INVALID_STATE sda=0 scl=0`。
- **根因**：此前 `powerOffHardware()` 在拉低 `EXIO5` 前先拉低了 `EXIO1`（`AudioVCC=0`）。在 USB 持续供电时，`VBUS` 仍为 `VSYS`/`VCC3V3` 供电，ESP32-C6 软复位不会复位 `TCA9554`，导致断电的 `ES8311` ESD 二极管持续把共享 I2C 总线钳位在低电平。
- **修复**：`powerOffHardware()` **不再拉低 `EXIO1`**（电池场景 `EXIO5=0` 会切断所有供电轨）；移除初始化前多余的 Arduino `pinMode` bit-bang `recoverI2cBus()`，与官方 `12_MicSpeakerTest` 保持一致。若设备已被旧固件锁存在 `EXIO1=0`，需**彻底断电拔插一次 USB（若接电池需断电 3 秒）**冷复位。

### ② 麦克风仅 `CH0` 有信号，且开播易爆音
- **现象**：若取立体声平均或只读 `CH1`，采集信号全为 0；功放开/关瞬间有噼啪声。
- **修复**：录音仅抽取 `cap_stereo_buf_[i * 2]`（`CH0`）；播放将单声道复制到双槽位；`PA_CTRL=1` 后延迟 `45 ms` 等 NS4150B 退出关断态，关闭前先写 2–3 帧静音再延迟 `35–50 ms`。

### ③ 墨水屏每次切换状态都全屏黑白闪烁
- **根因**：每次刷新后关闭 `EXIO0` 再重新 `EPD_Init(); EPD_Display();` 全刷。
- **修复**：唤醒期保持 `EXIO0=1`，启动时绘制一次笑脸底图并执行 `EPD_DisplayPartBaseImage(); EPD_Init_Partial();`，后续仅擦写底部状态条（`y=162..194`）和右上角电量条（`x=148..199, y=4..18`）后调用 `EPD_DisplayPart()`。

### ④ 收到 `audio.start` 后立刻触发关机
- **根因**：`ChatApp::loop()` 在 `ws_.poll()` 前快照了 `now = millis()`，而 `onWsText` 回调更新了 `last_activity_ms_ = millis()`（可能等于 `now + 1`），无符号 `uint32_t` 减法 `now - last_activity_ms_` 下溢为 `0xFFFFFFFF >= 300000` 触发 `shutdownNow()`。
- **修复**：在空闲超时检查处重新取 `idle_now = millis()` 并使用**有符号差值** `static_cast<int32_t>(idle_now - last_activity_ms_) >= static_cast<int32_t>(kIdlePowerOffMs)`。

### ⑤ 播放期间 `vol=92` 导致语音打断特性变化
- **实测数据**：`[MIC-PLAY] rms=14897.0 peak=32768 echo=24358.8 play=6782.1 quiet=0 streak=0`。
- **说明**：板载喇叭紧邻 MEMS 麦克风，在 `vol=92` + `gain=38dB` 下外放声会把麦克风打到满幅。通过**慢衰减峰值保持包络** + **开播前 1 s `echo_rms_peak_` 校准** 已消除自身外放误打断；因无硬件 AEC 芯片，播音正酣时建议在**句间停顿处插话**或**短按 `BOOT` 键**瞬时打断。

### ⑥ ESP32-C6 USB-CDC 串口日志不刷新
- **现象**：用 PowerShell 打开 `COM7` 若设 `DtrEnable=$false`，HWCDC TX FIFO 写满后不再输出新日志。
- **修复**：统一使用 `$sp.DtrEnable = $true; $sp.RtsEnable = $false`。

### ⑦ PC 端 `stepaudio2`、`torch` 与 PowerShell 5.1 编码问题
- **`torch` 兼容**：RTX 5060 Ti (`sm_120`) 需 `torch==2.8.0+cu128`（满足 MiniCPM-o 4.5 `<=2.8.0` 约束），`librosa==0.9.0` 需 `setuptools<81`。
- **`stepaudio2` dtype**：`model.init_tts(enable_float16=True)` 会触发 `Float and Half` 冲突，保持默认 `model.init_tts()`（FP32）。
- **PowerShell 5.1 脚本中文编码**：未带 UTF-8 BOM 的 `.ps1` 内含中文字符串易报解析错误；因此 `open-log-window.ps1` 保持纯 ASCII，并在终端启动时执行 `chcp 65001` 与 `[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()`。

## 3. 快速排障检查表

| 现象 | 检查命令 / 位置 | 常见原因 |
| --- | --- | --- |
| 设备一直 `NO SERVER` / `RECONNECT` | `Invoke-RestMethod http://127.0.0.1:8765/health` | 网关未启动、PC 防火墙未放行 8765、`wifi_secrets.h` 中 IP 或 Token 不一致 |
| 网关卡在 `SPEAKING` 不返回 | 查看 `logs/chat_live.log` 与 `nvidia-smi` | 显存逼近 16 GB WDDM 上限；调低 `vram_reset_threshold_gb`（如 `14.0`）或重启网关 |
| 麦克风无响应或频繁误触发 | 串口发送 `I` 观察 `cap_reads`、`rms`、`thr` | 确认 `cap_reads` 持续增长；调整 `audio_engine.cpp` 中 `start_thresh` 与 `session.py` 噪声过滤门限 |
| 联网查询未触发 | 查 `logs/chat_live.log` 是否有 `[联网]` 行 | 确认 `config.yaml` 中 `web_search.enabled: true` 且 `models/faster-whisper-tiny` 存在；检查网络是否可直连 `api.open-meteo.com` 与 `cn.bing.com` |
