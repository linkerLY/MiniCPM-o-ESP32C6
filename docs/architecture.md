# 系统架构与模块设计

本文档说明 `MiniCPM-o 4.5` 局域网实时语音陪聊机器人的端云协同架构、线程与内存归属、音色克隆策略以及显存/稳定性保障机制。

## 1. 端到端数据流

```mermaid
sequenceDiagram
    participant U as 小朋友 / 家长
    participant C6 as ESP32-C6 终端
    participant GW as PC FastAPI 网关
    participant ASR as CPU faster-whisper-tiny
    participant WEB as 时间 / 天气 / Bing CN
    participant LLM as MiniCPM-o 4.5 (NF4)

    C6->>GW: WS 连接 + session.hello + chat.start
    GW-->>C6: session.ready + state.update("listening")
    U->>C6: 说话（超过 DTX 门限持续 60ms）
    C6->>GW: 200ms 预缓冲 + 实时 IMA-ADPCM 帧 (20ms/帧)
    Note over C6: 静音满 1.0s 后发 FLAG_END
    GW->>GW: 二次噪声门限检查 (<0.35s 或 rms<160 跳过)
    GW-->>C6: state.update("thinking") + audio.start
    GW->>ASR: 转写当前语音 (CPU INT8, 0 VRAM)
    alt 命中时间 / 天气 / 搜索意图
        GW->>WEB: 查询实时时间 / Open-Meteo / Bing CN
        WEB-->>GW: 精简中文参考摘要
    end
    GW->>LLM: streaming_prefill(音频 [+ extra_context]) -> streaming_generate
    LLM-->>GW: 首帧 24kHz PCM 音频
    GW-->>C6: state.update("speaking") + 16kHz ADPCM 音频流
    Note over C6: 4 帧缓冲后开 PA，实时回传 playback.credit
    alt 正常播完
        LLM-->>GW: 完成 -> audio.end + state.update("listening")
        GW->>GW: 若轮次>=4 或显存>=14.2GB，执行无回填软重置
    else 按 BOOT 或触发语音打断
        C6->>C6: <2ms 闭音关 PA + 清空缓冲
        C6->>GW: barge_in(turn_id)
        GW->>LLM:置位 cancel_event + 标记 _dirty
        GW-->>C6: state.update("listening")
    end
```

## 2. PC 网关模块划分 (`server/`)

| 文件 | 职责 |
| --- | --- |
| `app/main.py` | FastAPI 应用工厂、`lifespan` 生命周期管理、Token 鉴权、`GET /health` 状态接口，以及同时写入 `stdout` 和 `logs/chat_live.log` 的 UTF-8 `chat_live` 日志器。 |
| `app/session.py` | `DeviceSession` 单设备状态机：音频帧解包解码、静音/低音量二次过滤、信用窗口流控（`timeout=0.15 s`）、`asyncio.timeout(45.0)` 单轮保护、首帧音频到达后才切换 `SPEAKING`、`history_summaries` 去重/禁回填软重置。 |
| `app/protocol.py` | 严格校验 `magic=0x4D43`、`version=1` 与载荷长度的 16 字节小端帧头打包/解包实现。 |
| `app/audio_codec.py` | 与固件位级一致的自适应 `IMA-ADPCM` 编解码（每帧独立块头，丢帧不漂移）和 `24 kHz → 16 kHz` 重采样。 |
| `app/web_tools.py` | 零显存联网辅助：`CpuAsr`（`faster-whisper-tiny` INT8，独立单线程执行器）、本地中文日期/时间、关键词意图分类、常见城市提取、Open-Meteo 天气查询（15 min 内存缓存）、纯正则 `cn.bing.com` 摘要解析（无 `bs4` 依赖）。 |
| `app/engines/base.py` | `OmniEngine` 抽象基类（`load` / `reset_session` / `generate_reply(..., extra_context="")` / `vram_used_gb` / `close`）。 |
| `app/engines/mock_engine.py` | 零显存回环/提示音引擎，用于 `pytest` 协议单测与 `-Mock` 联调。 |
| `app/engines/minicpm_o.py` | `MiniCPM-o 4.5` NF4 4-bit 封装：单线程推理执行器、`_dirty` 脏会话自动重置、分阶段耗时日志、25 s 分块超时、`repetition_penalty=1.15` 防死循环、仅向 `init_token2wav_cache()` 传入参考音色。 |

## 3. 音色克隆与防复读设计

早期版本将参考音频同时传入 `streaming_prefill` 系统消息（`["模仿输入音频中的声音特征。", ref_audio]`），当环境底噪触发短轮次时，LLM 会直接复读参考音频台词；且软重置后把 `history_summaries` 原文拼回系统提示词，会导致模型连续重播前几轮回复。

`v1.0.0` 采用以下隔离策略：
1. **声线与语义分离**：参考音色 WAV（推荐 `4–6 s` 单句无拼接干净中文）**仅**传入 `model.init_token2wav_cache(prompt_speech_16k=...)`，LLM 系统消息只包含纯文本人设与当天日期。
2. **禁止原文回填**：KV Cache 软重置时传 `summary=""`，彻底杜绝重播历史回复。
3. **双端噪声门限**：端侧连续 60 ms（`rms >= floor*2.8+90` 或 `peak >= 950`）才上传；服务端二次过滤 `< 0.35 s`、`rms < 160` 及 `rms < 260 && len(asr) < 2` 的输入。

## 4. 显存生命周期控制（16 GB WDDM 显卡）

在 Windows 11 桌面占用约 `2.2–3.0 GB` 显存的前提下，`MiniCPM-o 4.5` NF4 4-bit + FP32 TTS 静态占用约 `13.1–13.4 GB` NVML 显存：

- `llm_int8_skip_modules` 保留 `vpm` / `apm` / `resampler` / `audio_projection_layer` / `audio_avg_pooler` / `tts` / `lm_head` 为非量化，规避 `stepaudio2` 在 `enable_float16=True` 下的 `Float vs Half` 类型冲突。
- 关闭视觉模块（`init_vision=False`），并将参考音色裁剪至 `≤ 4.5 s`。
- `reset_every_turns: 4` 与 `vram_reset_threshold_gb: 14.2` 双触发软重置，并执行 `gc.collect()` + `torch.cuda.empty_cache()`。
- 任一轮被取消、超时或异常时立即置位 `_dirty = True`，下一轮推理前自动调用 `_reset_session_locked()` 恢复干净状态。

## 5. ESP32-C6 固件任务与内存模型 (`firmware/c6_minicpm_voice/`)

ESP32-C6 **无 PSRAM**，因此固件严格避免 `loop()` 内动态堆分配，并遵循**单线程所有权**：

| FreeRTOS 任务 / 上下文 | 优先级 / 栈 | 职责与资源所有权 |
| --- | --- | --- |
| `loop()`（`ChatApp`） | 默认 | **唯一拥有 `WsClient`**：按键防抖、从 `uplink_queue_`（深度 24）取出 ADPCM 帧发送、接收 WS 文本/二进制帧、定期发 `playback.credit`（200 ms）和 `ping`（15 s）、5 分钟空闲自动关机（使用有符号差值防止 `uint32_t` 下溢）。 |
| `c6_cap`（`AudioEngine::tickCapture`） | Prio 4 / `6144 B` | 独立拥有 `cap_stereo_buf_` / `cap_mono_buf_` / `pre_buf_`；提取 `CH0` 执行 DTX + 200 ms 预缓冲 + ADPCM 编码并投递至 `uplink_queue_`；播放期间持续采样执行双讲/停顿打断检测。 |
| `c6_play`（`AudioEngine::tickPlayback`） | Prio 4 / `6144 B` | 独立拥有 `play_stereo_buf_` / `play_mono_buf_`；从下行环形缓冲（`rx_slots_`，`20480 B` ≈ 2.5 s）出队解码并写入 I2S；维护 `play_rms_env_` 峰值保持包络与 **3.5 s 播放空闲看门狗**。 |
| `epd_ui`（`EpaperUi`） | Prio 1 / `4096 B` | 消费长度 1 的覆盖队列（`xQueueOverwrite`），仅调用 `EPD_DisplayPart()` 局部刷新底部状态文字与右上角电量，不阻塞音频与网络。 |

- **线程安全打断**：`abortPlayback()` 不跨任务触碰 `play_stereo_buf_` 或 `spk_handle_`，仅原子清队列、置位 `cancelled_up_to_`、通过带互斥锁的 `BoardPower::setPaEnabled(false)` 即时关断功放。
- **零 BLE**：固件绝不初始化 `BLEDevice`，规避 Arduino-ESP32 `3.3.0` BLE 反初始化断言崩溃。

## 6. `v2.0.0` 架构演进

1. **方案 B 模块化流水线引擎（`server/app/engines/pipeline/`）**：
   - 在不改动 `OmniEngine` 核心协议契约的前提下，新增 `asr.py`（SenseVoice INT8 ONNX / `faster-whisper` 回退）、`speaker_id.py`（CAM++ 家庭声纹识别与热加载）、`llm.py`（OpenAI SSE + Tool Calling）、`memory.py`（本地原子 JSON 长期记忆 + 异步 LLM 压缩）、`tts.py`（VoxCPM-0.5B `prompt_cache` 流式克隆）、`text_splitter.py`（口语清洗与首句激进切分）和 `engine.py`（并发两级流水线编排与纯标点过滤）。
   - `main.py` 支持深度合并 `config.local.yaml`，并新增只读接口 `GET /api/speakers` 与 `GET /api/memory`。
   - `pipeline` 模式下关闭每 4 轮自动清记忆逻辑，改为 `PersistentMemoryStore` 维护长期家庭事实与摘要。
2. **ESP32-C6 参考帧耦合回声消除（`audio_engine.{h,cpp}`）**：
   - `c6_play` 将每帧扬声器 `play_rms` / `play_peak` 与时间戳写入 24 帧（480 ms）环形参考缓冲 `ref_hist_`；`c6_cap` 在播放态扫描最近 `380 ms` 耦合窗口动态估计 `echo_gain_` / `echo_peak_gain_`，结合 `1.5 s` 开播校准期、提高后的双讲/停顿残差门限、保护窗内主动读取排空 I2S RX DMA 及 `900 ms` 本底噪声冻结，彻底抑制外放自打断。
3. **小猪佩奇 1-bit 墨水屏头像（`src/ui/peppa_avatar.h`）**：
   - 由 `scripts/gen_peppa_bitmap.py` 4× 超采样生成 `160 × 148`（`2,960 B`）点阵并避让右上角电量区域，替代原像素笑脸；局部刷新机制保持不变。
