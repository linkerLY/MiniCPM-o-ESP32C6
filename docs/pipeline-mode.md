# 方案 B：本地嘴耳 + 云端大脑（`pipeline` 模式）

在完全不改动 ESP32-C6 固件的前提下，`MiniCPM-o/server/` 新增了与 `minicpm_o`、`mock` 并列可切换的 **`pipeline` 流水线引擎**，实现更低显存占用、更强中文童声识别、家庭成员声纹识别、持久化长期记忆与低成本云端对话。

## 架构与组件

```text
ESP32-C6 (IMA-ADPCM 16kHz)
  └─> FastAPI WebSocket 网关 (:8765/ws)
        ├─ [本地耳朵 / CPU 0 VRAM] sherpa-onnx SenseVoice-Small (INT8 ONNX)
        ├─ [本地声纹 / CPU 0 VRAM] sherpa-onnx CAM++ (家庭固定成员识别)
        ├─ [云端大脑 / OpenAI SSE] DeepSeek V4.1 Flash (Tool Calling: 时间/天气/Bing搜索)
        ├─ [长期记忆 / 本地 JSON]  data/memory.json (家庭事实 + 家人档案 + 自动摘要)
        └─ [本地嘴巴 / GPU ~3-5G]  OpenBMB VoxCPM-0.5B (流式克隆 peppa_boring_toy.wav)
```

## 1. 下载流水线模型

全部模型与缓存均保存在 `MiniCPM-o/models/` 下，不占用 C 盘：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\download-pipeline-models.ps1
```

包含：
- `models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/`（`model.int8.onnx` + `tokens.txt`）
- `models/speaker_id/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`（~28 MB）
- `models/VoxCPM-0.5B/`（OpenBMB 零样本流式克隆 TTS）

## 2. 配置 DeepSeek V4.1 Flash API Key

二选一（推荐方式 A）：

- **方式 A（推荐，已被 `.gitignore` 忽略）**：复制 `server/config.local.yaml.example` 为 `server/config.local.yaml`，填入你的 Key：

  ```yaml
  pipeline:
    llm:
      api_key: "sk-你的DeepSeekKey"
  ```

- **方式 B（环境变量）**：启动前设置 `$env:DEEPSEEK_API_KEY = "sk-..."`。

如需切换为其他 OpenAI 兼容服务商（如阿里百炼 Qwen、火山豆包、智谱），只需在 `config.local.yaml` 中覆盖 `pipeline.llm.base_url`、`model`、`api_key`（以及可选的 `extra_body`，如百炼内置联网 `{"enable_search": true}`）。

## 3. 录入固定家人声纹

每位家人准备 1–3 段 3–10 秒的安静中文语音（任意采样率/格式，如手机录音 `.m4a` / `.wav` / `.mp3`）：

```powershell
# 录入孩子
.\MiniCPM-o\.venv\Scripts\python.exe .\MiniCPM-o\server\tools\enroll_speaker.py add `
  --id kid_1 --name 乐乐 --role 女儿 --age 5岁 --notes 喜欢恐龙和画画 `
  --wavs .\MiniCPM-o\assets\speakers\lele_1.m4a .\MiniCPM-o\assets\speakers\lele_2.m4a

# 录入爸爸/妈妈（也支持 --dir 批量导入整个文件夹，--append 追加样本）
.\MiniCPM-o\.venv\Scripts\python.exe .\MiniCPM-o\server\tools\enroll_speaker.py add `
  --id dad --name 爸爸 --role 爸爸 --dir .\MiniCPM-o\assets\speakers\dad

# 查看已录入列表
.\MiniCPM-o\.venv\Scripts\python.exe .\MiniCPM-o\server\tools\enroll_speaker.py list

# 测试一段语音与各家人的相似度得分（便于微调 config.yaml 的 threshold/margin）
.\MiniCPM-o\.venv\Scripts\python.exe .\MiniCPM-o\server\tools\enroll_speaker.py test --wav check.wav
```

声纹文件保存在 `MiniCPM-o/data/speakers.json`（已被 `.gitignore` 忽略），网关支持**热加载**，录入或删除后无需重启服务即可生效。

## 4. 启动与切换引擎

无需修改 `config.yaml` 即可在三种引擎间切换：

```powershell
# 方案 B（本地 SenseVoice + CAM++ + DeepSeek V4.1 Flash + VoxCPM-0.5B）
.\MiniCPM-o\start-voice-server.bat pipeline

# 原方案 A（端到端 MiniCPM-o 4.5 INT4）
.\MiniCPM-o\start-voice-server.bat minicpm_o

# 零显存联调模式
.\MiniCPM-o\start-voice-server.bat mock
```

也可通过 PowerShell 脚本：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\MiniCPM-o\scripts\run-server.ps1 -Engine pipeline
```

或将 `server/config.yaml` 中 `engine.type` 改为 `"pipeline"` 作为默认模式。

## 5. 状态查询与持久化记忆

网关运行后提供以下只读接口：
- `GET /health`：引擎名、显存占用、活跃设备
- `GET /api/speakers`：当前已录入的家人声纹元数据（不含特征向量）
- `GET /api/memory`：当前长期记忆摘要、家庭共同事实、家人偏好与近期轮次数

长期记忆持久化在 `MiniCPM-o/data/memory.json`（已被 `.gitignore` 忽略），包含：
- `family_facts`：家庭共同事实
- `speaker_profiles`：按 `speaker_id` 分类的姓名、称呼、年龄、长期偏好与事实
- `session_summaries`：超过 `summarize_after_turns` 轮后由后台异步 LLM 压缩的历史摘要
- `recent_turns`：最近原文对话（重启服务后依然保留）

## 6. 本机实测指标（i5-14600KF + RTX 5060 Ti 16 GB）

通过 `verify_pipeline_local.py` 在无云端 API Key 下实测：

| 组件 | 运行设备 | 加载耗时 | 实测指标 | 显存占用 (NVML) |
| --- | --- | --- | --- | --- |
| **SenseVoice-Small INT8 ONNX** | CPU (`sherpa-onnx`) | `0.92–1.06 s` | 4.45 s 音频转写 **`93–99 ms`**；`peppa_boring_toy.wav` 自动转写为“这种无聊的太空玩具只是给小孩子们玩的，他们都。” | `0 GB` |
| **CAM++ 3D-Speaker ONNX** | CPU (`sherpa-onnx`) | `0.36–0.37 s` | 同说话人（佩奇前后半段）余弦 **`0.7040`**；跨角色：`nezha` `0.1208` / `sunwukong` `0.1104` / `haimianbaobao` `0.2549`（默认阈值 `0.52` 区分裕度充足） | `0 GB` |
| **VoxCPM-0.5B（`prompt_cache`, `ts=6`）** | GPU (RTX 5060 Ti) | `~18–30 s`（含 warmup） | 首包 **`TTFA = 0.066 s`**，5.84 s 音频总耗时 `4.64 s`（**`RTF = 0.794`**），原生 `16000 Hz` 输出（零重采样） | **`4.32–4.39 GB`**（比 MiniCPM-o 4.5 省 ~10 GB） |

> 提示：可在 `server/config.yaml` 的 `pipeline.tts.inference_timesteps` 中在 `4`–`10` 之间权衡速度与细节（实测无 `prompt_cache` 时：`ts=4` RTF `0.696`、`ts=6` RTF `0.821`、`ts=8` RTF `0.845`、`ts=10` RTF `0.937`）。启用 `prompt_cache` 后 `ts=6` 的首包降至 `66 ms` 且 RTF `< 0.80`。

复现脚本：

```powershell
.\MiniCPM-o\.venv\Scripts\python.exe .\MiniCPM-o\server\tools\verify_pipeline_local.py
```

输出样本音频位于 `MiniCPM-o/logs/voxcpm_peppa_test.wav`（可双击试听小猪佩奇克隆效果）。
