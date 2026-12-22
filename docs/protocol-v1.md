# C6 ↔ PC 局域网实时语音协议 v1 (`protocol-v1`)

> 适用范围：`ESP32-C6-ePaper-1.54` 终端 ↔ 本地 PC `MiniCPM-o 4.5` 语音网关。  
> 传输层：局域网明文 WebSocket（免 TLS 开销，节省 C6 堆内存与功耗），配合预共享 Device Token 鉴权。

## 1. 连接端点

```text
ws://<PC_LAN_IP>:8765/ws?device_id=<device_id>&token=<device_token>
```

- 默认端口：`8765`
- 鉴权失败：服务端返回 HTTP `401` 或关闭 WS（code `4001`）。
- 同一时刻允许单设备会话独占；新连接带相同 `device_id` 重连时，服务端自动清理旧会话。

## 2. 音频规格

| 参数 | 上行（C6 → PC） | 下行（PC → C6） |
| --- | --- | --- |
| 采样率 | `16000 Hz` | `16000 Hz`（PC 端将 MiniCPM-o 的 24 kHz 抗混叠重采样为 16 kHz） |
| 位深 / 声道 | `PCM16LE` 单声道（取 ES8311 I2S `CH0`） | `PCM16LE` 单声道（C6 端复制到双时隙播放） |
| 默认编码 | `IMA-ADPCM`（4:1 压缩，每 20 ms 帧 = 320 样本） | `IMA-ADPCM`（4:1 压缩，每 20 ms 帧 = 320 样本） |
| 调试编码 | `PCM16LE` 裸流（640 字节/帧） | `PCM16LE` 裸流（640 字节/帧） |
| 帧长 | `20 ms`（`320` 样本） | `20 ms`（`320` 样本） |
| ADPCM 单帧载荷 | `4 B` 状态头 + `160 B` nibble 数据 = **`164 B`**（`8.2 KB/s`） | **`164 B`**（`8.2 KB/s`） |

### IMA-ADPCM 块格式（C6 与 PC 位级一致）

每个二进制音频帧若 `flags & 0x02 != 0`（`IMA-ADPCM`），载荷格式为：

```text
offset 0..1 : int16_le predictor   (首个样本的预测值)
offset 2    : uint8    step_index  (0..88)
offset 3    : uint8    reserved    (固定 0)
offset 4..  : uint8[]  packed nibbles（每字节低 4 位为前一样本，高 4 位为后一样本）
```

使用标准 IMA/DVI `index_table[16]` 与 `step_table[89]`，解码端每帧独立重置为块头状态，**单帧丢失不会累积漂移**。

## 3. 二进制音频帧头（16 字节，小端）

| 偏移 | 字段 | 类型 | 说明 |
| --- | --- | --- | --- |
| `0..1` | `magic` | `uint16` | 固定 `0x4D43`（ASCII `"MC"`，小端字节序 `0x43, 0x4D`） |
| `2` | `version` | `uint8` | 协议版本，固定 `1` |
| `3` | `flags` | `uint8` | `bit0`: `0`=上行, `1`=下行<br>`bit1`: `0`=PCM16, `1`=IMA-ADPCM<br>`bit2`: `1`=本轮语音/流结束 (`END`)<br>`bit3..7`: 保留 `0` |
| `4..7` | `turn_id` | `uint32` | 对话轮次 ID（单调递增，用于丢弃已打断/过期帧） |
| `8..11` | `seq` | `uint32` | 本轮帧序号（从 `0` 开始） |
| `12..13` | `sample_count` | `uint16` | 本帧解码后的 PCM 样本数（通常 `320`；若 `END` 空帧可为 `0`） |
| `14..15` | `payload_bytes` | `uint16` | 紧随其后的载荷字节数 |

总帧字节数 = `16 + payload_bytes`。解析器必须严格校验 `magic`、`version` 与总长度。

## 4. JSON 控制消息（Text Frame）

### 4.1 上行（C6 → PC）

```json
{"type":"session.hello","device_id":"c6-01","sample_rate":16000,"codec":"adpcm","rx_buf_bytes":20480}
{"type":"chat.start"}
{"type":"chat.stop"}
{"type":"barge_in","turn_id":12}
{"type":"playback.credit","turn_id":12,"free_bytes":16384,"played_ms":480}
{"type":"ping","ts":123456}
```

### 4.2 下行（PC → C6）

```json
{"type":"session.ready","session_id":"s-001","server_time":1797858000}
{"type":"state.update","state":"listening","text_short":"Listening"}
{"type":"audio.start","turn_id":12,"codec":"adpcm","sample_rate":16000}
{"type":"audio.end","turn_id":12,"total_samples":96000}
{"type":"error","code":"ENGINE_BUSY","message":"Model resetting"}
{"type":"pong","ts":123456}
```

`state.update.state` 枚举：`idle` | `listening` | `thinking` | `speaking` | `error`。

## 5. 关键交互与流控规则

1. **一键开/关聊天**：
   - 终端发送 `chat.start` → 服务端切换会话为活跃监听态，回 `state.update("listening")`。
   - 终端发送 `chat.stop` → 服务端立刻取消当前推理、清空下行队列，回 `state.update("idle")`。
2. **静音停发（DTX）与轮次结束**：
   - C6 安静时不发音频帧（让 Wi-Fi 进入 Modem-Sleep）。
   - 检测到开口时，连同 200 ms 预缓冲帧一起流式上传；持续静音达挂起门限（默认 `1.0 s`）后，发送一帧带 `FLAG_END` 的尾帧触发模型回复。
3. **信用窗口流控（Credit Flow Control）**：
   - C6 在 `session.hello` 通告 `rx_buf_bytes`（默认 `20480 B` ≈ 2.5 s ADPCM）。
   - 服务端追踪 `in_flight_bytes = sent_bytes - reported_freed_bytes`（或在收到 `playback.credit` 时更新可用窗口），防止推理速度远快于播放速度撑爆 C6 内存。
4. **瞬时打断（Barge-In）**：
   - 播报中按 `BOOT`，C6 立即静音、清空本地缓冲、关功放 `EXIO3`，发送 `barge_in(turn_id)`。
   - 服务端收到后立刻取消该 `turn_id` 的推理任务并停止下发后续音频；C6 端丢弃所有 `turn_id <= cancelled_turn_id` 的迟到二进制帧。
