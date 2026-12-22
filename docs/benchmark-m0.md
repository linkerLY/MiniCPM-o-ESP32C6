# MiniCPM-o 4.5 M0 基准测试报告

- 测试时间：2026-12-21 22:05:16
- 模型路径：`D:\WorkSpace\WS_ESP32_ePaer154\MiniCPM-o\models\MiniCPM-o-4_5`
- 量化方式：`bitsandbytes` NF4 4-bit（`init_vision=False, init_audio=True, init_tts=True`）
- 免量化模块：`['vpm', 'apm', 'resampler', 'audio_projection_layer', 'audio_avg_pooler', 'tts', 'lm_head']`
- GPU：`NVIDIA GeForce RTX 5060 Ti`（CC `(12, 0)`）
- PyTorch：`2.8.0+cu128`

## 加载与显存

- 加载耗时：**22.0 s**
- 静态显存（PyTorch 分配）：**10.14 GB**
- 静态显存（NVML 整卡）：**13.36 GB**
- 会话重置后显存（PyTorch 分配 / NVML）：**12.06 GB / 13.80 GB**

## 3 轮半双工实时语音测试

| 轮次 | Prefill (s) | TTFA (s) | 总耗时 (s) | 输出时长 (s) | RMS | Peak | Torch 峰值 (GB) | NVML 整卡 (GB) | 回复文本 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0.79 | 2.34 | 14.72 | 13.28 | 0.0693 | 0.6937 | 13.92 | 15.77 | 这本《今天心理学》是我在国内买的，然后后来我才发现其实它是没有版权的。所以你看到这个书的封面和它内容其实是不匹配的。所以 |
| 2 | 0.84 | 1.18 | 11.28 | 12.16 | 0.0713 | 0.7984 | 15.53 | 15.81 | 这本《今天心理学》是我在国内买的，然后后来我才发现其实它是没有版权的。所以你看到这个书的封面和它内容其实是不匹配的。所以 |
| 3 | 0.81 | 2.36 | 15.09 | 15.76 | 0.0754 | 0.7569 | 15.53 | 15.83 | 这本《今天心理学》是我在国内买的，然后后来我才发现其实它是没有版权的。所以你看到这个书的封面和它内容其实是不匹配的。所以 |

首轮输出音频：`D:\WorkSpace\WS_ESP32_ePaer154\MiniCPM-o\logs\m0_output.wav`（24 kHz PCM16）

## 端到端网关联调（参考音色裁剪至 ≤ 6s + WebSocket + IMA-ADPCM + 24k→16k 重采样）

- 启动后 `/health` 整卡显存（NVML）：**12.46 GB**（16 GB 显卡余量 ~3.5 GB）
- 首轮对话后 `/health` 整卡显存（NVML）：**13.98 GB**（较未裁剪 16.84s 参考音色的 15.83 GB 降低 **1.85 GB**）
- 端到端首音延迟（`device_sim.py` 发完 `nezha.wav` 477 帧至收到首帧回复）：**2146.5 ms**
- 回复音频：`184320` 样本（**11.52 s**，16 kHz PCM16，`rms=0.1145`，`peak=0.9200`）
- 回复文件：`D:\WorkSpace\WS_ESP32_ePaer154\MiniCPM-o\logs\e2e_sim_reply.wav`
- `stepaudio2` 注意事项：当前上游 `enable_float16=True` 存在 `Float vs Half` dtype 冲突，保持默认 `model.init_tts()` 即可稳定运行。
