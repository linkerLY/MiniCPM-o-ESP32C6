# 更新日志（Changelog）

本项目遵循语义化版本号（`MAJOR.MINOR.PATCH`）。

## [v2.1.0] - 2026-12-22

### 变更与精简
- **默认切换至方案 B（`pipeline` 模式）**：[server/config.yaml](server/config.yaml) 中 `engine.type` 默认值改为 `"pipeline"`，开箱即用本地 SenseVoice ASR + CAM++ 声纹 + DeepSeek V4.1 Flash + VoxCPM-0.5B。
- **启动器更新**：[start-voice-server.bat](start-voice-server.bat) 无参数双击启动的窗口标题与模式标签更新为 `v2.1.0` `PIPELINE MODE`。
- **测试套件兼容精简环境**：[server/tests/test_web_tools.py](server/tests/test_web_tools.py) 在未保留老方案 A 的 `faster-whisper-tiny` / `nezha.wav` 或未安装 `faster-whisper` 时自动 `pytest.skip`，确保纯净方案 B 环境测试全绿（`16 passed, 1 skipped`）。

> 本次配套完成本地旧方案 A 模型权重、pip 缓存与专用依赖包清理（释放约 `22.79 GB`），`MiniCPM-o/` 运行体积降至 **`9.47 GB`**。

---

## [v2.0.0] - 2026-12-22

### 新增
- **方案 B：本地嘴耳 + 云端大脑流水线引擎（`pipeline` 模式）**，与 `minicpm_o`、`mock` 并列一键切换（`start-voice-server.bat pipeline` / `run-server.ps1 -Engine pipeline`）：
  - **本地 ASR（0 VRAM）**：`sherpa-onnx` + `SenseVoice-Small INT8 ONNX`（i5-14600KF 上 4.45 s 音频转写 **`93–99 ms`**），含纯标点非语音过滤（避免 `"。"` 等误触发 LLM）及 `faster-whisper` 备选回退。
  - **固定家人声纹识别（0 VRAM）**：`sherpa-onnx` + `3D-Speaker CAM++ ONNX`（同说话人余弦 `0.7040` vs 跨角色 `0.1104–0.2549`），支持余弦阈值 + Top-2 间隔防误判、`data/speakers.json` 热加载，并新增命令行工具 `server/tools/enroll_speaker.py`（`add` / `list` / `test` / `remove`）。
  - **云端大脑**：基于 `httpx` 的 OpenAI 兼容 SSE 流式客户端，预配置 **DeepSeek V4.1 Flash**（`https://api.deepseek.com/v1` / `deepseek-flash`），支持通过 `server/config.local.yaml`（已忽略）或环境变量 `DEEPSEEK_API_KEY` 配置密钥；内置 Tool Calling 联网（实时时钟 / Open-Meteo 天气 / Bing 国内版搜索）及 `extra_body` 透传。
  - **本地持久化长期记忆**：`data/memory.json` 原子保存家庭共同事实、按 `speaker_id` 分类的家人档案与长期偏好、往期摘要及近期原文轮次；超限后后台异步调用 LLM 压缩摘要与提取事实。`pipeline` 模式下禁用原每 4 轮自动清记忆逻辑。
  - **本地流式克隆 TTS**：OpenBMB **`VoxCPM-0.5B`**，采用 `build_prompt_cache()` + `generate_with_prompt_cache_streaming()`（默认 `inference_timesteps: 6`、`load_denoiser: false`），原生 `16000 Hz` 输出（零重采样），RTX 5060 Ti 16 GB 实测首包 **`TTFA = 0.066 s`**、**`RTF = 0.794`**、显存 **`4.32–4.39 GB`**（比 MiniCPM-o 4.5 节省约 10 GB）。参考音频 `ref_text` 留空时启动阶段自动用 SenseVoice 转写一次。
  - **口语清洗与首句激进分句**：`text_splitter.py` 自动剔除 Markdown / URL / 括号动作 / Emoji，首句达最小字数遇逗号即送 TTS 压低首字延迟，支持瞬时打断。
- **网关增强**：
  - `server/app/main.py` 支持深度合并 `config.local.yaml` 覆盖密钥与本地参数，新增只读接口 `GET /api/speakers` 与 `GET /api/memory`。
  - `server/app/engines/base.py` / `session.py` 新增引擎能力标记（`handles_asr_and_web` / `auto_reset_enabled` / `preferred_max_reply_seconds`），支持 `[用户] [说话人(置信度)]` 实时日志与动态超时。
- **墨水屏小猪佩奇 1-bit 头像**：
  - 新增 `scripts/gen_peppa_bitmap.py`（4× 超采样生成）与 `firmware/c6_minicpm_voice/src/ui/peppa_avatar.h`（`160 × 148`，`2,960 B`），将原像素笑脸替换为小猪佩奇头像，保留底部状态文字与右上角电量局部刷新。
- **脚本、测试与文档**：
  - 新增 `scripts/download-pipeline-models.ps1`、`server/tools/verify_pipeline_local.py`、`server/config.local.yaml.example`、`docs/pipeline-mode.md` 与 `server/tests/test_pipeline.py`（全套测试由 11 项扩展至 **17 项全绿**）。
  - 更新 `.gitignore`，忽略 `server/config.local.yaml`、`data/`、`assets/speakers/`。

### 优化与修复
- **ESP32-C6 回声消除与防误打断重构**（解决设备被自身外放声音打断）：
  - 用 **24 帧（480 ms）带时间戳播放参考环** `ref_hist_` 替代原单标量包络，扫描最近 `380 ms` 声学耦合窗口动态估计 `echo_gain_` / `echo_peak_gain_`（限制在 `[0.55, 3.2]`）。
  - 开播前 **1.5 s 校准期**完全屏蔽语音打断；之后提高双讲残差触发门限：句间停顿打断（`pause_barge`）需 `ref < 150` 且静音 `≥ 480 ms`、连续 `9 帧`（180 ms）；强声打断（`loud_barge`）需显著超出预测回声、连续 `11 帧`（220 ms）。
  - 在 `awaiting_playback_` 与尾音保护窗（正常结束 `600 ms`、打断 `300 ms`）持续读取并丢弃残留 I2S RX DMA 回声帧；本底噪声冻结至播毕后 `900 ms`。
  - 扩展 `[MIC-PLAY]` 与 `[BARGE]` 串口诊断输出（`rms/peak/ref/pred/gain/quiet_ms/streak`）。
- **依赖兼容性**：保持原 `.venv` 中的 `torch==2.8.0+cu128`、`transformers==4.51.0`、`numpy==2.2.6` 完全不变（`voxcpm` 通过 `--no-deps` 安装轻量依赖，确保 `MiniCPM-o 4.5` 与 `pipeline` 共存）。

---

## [v1.0.0]

- 首次发布 **MiniCPM-o 4.5 局域网实时语音陪聊机器人**。
- 完成 ESP32-C6-ePaper-1.54 固件（ES8311 MIC CH0、IMA-ADPCM 4:1、DTX + 200 ms 预缓冲、笑脸底图 + 局部刷新状态文字、PWR 一键开关聊天 / 长按关机 / 5 分钟自动断电、BOOT 按键打断）。
- 完成 FastAPI WebSocket 网关（信用窗口流控、NF4 4-bit 推理、仅向 `init_token2wav_cache()` 传入参考音色防复读、CPU `faster-whisper-tiny` 意图路由 + 时间 / Open-Meteo 天气 / Bing 国内版搜索、UTF-8 中文实时日志与 11 项自动化测试）。
