#pragma once
#include <stddef.h>
#include <stdint.h>
#include <atomic>
#include <driver/i2c_master.h>
#include "../bsp/board_power.h"

// Protocol-v1 frame constants (must match server/app/protocol.py)
constexpr uint16_t kProtoMagic = 0x4D43u;  // "MC"
constexpr uint8_t  kProtoVersion = 1;
constexpr uint8_t  kFlagDownlink = 1u << 0;
constexpr uint8_t  kFlagAdpcm    = 1u << 1;
constexpr uint8_t  kFlagEnd      = 1u << 2;

constexpr uint32_t kAudioRate     = 16000;
constexpr size_t   kFrameSamples  = 320;    // 20 ms @ 16 kHz
constexpr size_t   kAdpcmMaxBytes = 164;    // 4 B hdr + 160 B nibbles
constexpr size_t   kProtoHdrBytes = 16;
constexpr size_t   kRxBufBytes    = 20480;  // ~2.5 s of ADPCM audio

struct DownlinkSlot {
    uint32_t turn_id;
    uint16_t sample_count;
    uint16_t payload_bytes;
    uint8_t  flags;
    uint8_t  payload[kAdpcmMaxBytes];
};

// Audio engine encapsulating ES8311 + I2S TDM + CH0 extraction + IMA-ADPCM +
// DTX energy gate + 200 ms pre-buffer + half-duplex echo guard + local chimes.
class AudioEngine {
public:
    using UplinkFrameCallback = void (*)(const uint8_t* frame_bytes, size_t len, void* user);

    bool init(BoardPower* power, i2c_master_bus_handle_t i2c_bus, int volume = 60, int mic_gain_db = 35);
    void setUplinkCallback(UplinkFrameCallback cb, void* user);

    void setListening(bool enabled);
    bool isSpeaking() const { return speaking_.load() || awaiting_playback_.load(); }
    void clearAwaitingPlayback() { awaiting_playback_.store(false); }
    void beginTurnPlayback(uint32_t turn_id);
    void endTurnPlayback(uint32_t turn_id);
    bool pushDownlinkFrame(const uint8_t* data, size_t len);
    void abortPlayback(uint32_t cancel_turn_id);
    void playChime(uint16_t freq_hz, uint16_t ms);
    void playStartChime();
    void playStopChime();
    void powerDownAudio();
    void powerUpAudio();

    uint32_t freeDownlinkBytes() const;
    uint32_t playedMs() const { return played_ms_.load(); }
    uint32_t capReads() const { return cap_reads_.load(); }
    float lastRms() const { return last_rms_.load(); }
    int32_t lastPeak() const { return last_peak_.load(); }
    float lastThr() const { return last_thr_.load(); }
    bool isListening() const { return listening_.load(); }
    bool popPendingActivity();  // returns true if speech detected since last check
    bool popPlaybackIdleTimeout();  // returns true if playback ended via idle watchdog
    bool popVoiceBargeIn();  // returns true if user spoke while speaker was playing
    void resetCancelledTurn(uint32_t turn_id) { cancelled_up_to_.store(turn_id); }

    void tickCapture();
    void tickPlayback();

private:
    bool openCodec();
    void closeCodec();
    void emitFrame(uint32_t turn_id, uint32_t seq, const int16_t* pcm, size_t n, bool end_flag);
    void emitEndFrame(uint32_t turn_id, uint32_t seq);
    void writeStereoSilence(int blocks);

    BoardPower* power_ = nullptr;
    UplinkFrameCallback uplink_cb_ = nullptr;
    void* uplink_user_ = nullptr;

    void* mic_handle_ = nullptr;
    void* spk_handle_ = nullptr;
    int volume_ = 60;
    int mic_gain_db_ = 35;
    bool codec_ready_ = false;
    bool audio_powered_ = false;

    std::atomic<bool> listening_{false};
    std::atomic<bool> speaking_{false};
    std::atomic<bool> awaiting_playback_{false};
    std::atomic<uint32_t> awaiting_deadline_ms_{0};
    std::atomic<uint32_t> last_play_frame_ms_{0};
    std::atomic<bool> playback_idle_timed_out_{false};
    std::atomic<bool> voice_barge_in_{false};
    struct RefFrame {
        uint32_t ts_ms;
        float rms;
        int32_t peak;
    };
    static constexpr size_t kRefHistFrames = 24;  // 480 ms playback reference history
    RefFrame ref_hist_[kRefHistFrames] = {};
    std::atomic<uint32_t> ref_write_seq_{0};
    std::atomic<uint32_t> last_nonzero_play_ms_{0};
    std::atomic<uint32_t> play_started_ms_{0};
    float echo_gain_ = 0.90f;
    float echo_peak_gain_ = 0.90f;
    uint32_t noise_floor_hold_until_ms_ = 0;
    uint8_t barge_streak_ = 0;
    uint32_t last_play_mic_log_ms_ = 0;
    std::atomic<bool> speech_activity_{false};
    std::atomic<uint32_t> cancelled_up_to_{0};
    std::atomic<uint32_t> active_play_turn_{0};
    std::atomic<bool> play_end_received_{false};
    std::atomic<uint32_t> played_ms_{0};
    std::atomic<uint32_t> cap_reads_{0};
    std::atomic<float> last_rms_{0.0f};
    std::atomic<int32_t> last_peak_{0};
    std::atomic<float> last_thr_{0.0f};
    uint32_t echo_guard_until_ms_ = 0;

    // DTX state & 200 ms (10 frames) circular pre-buffer
    static constexpr size_t kPreFrames = 10;
    int16_t pre_buf_[kPreFrames][kFrameSamples];
    size_t pre_head_ = 0;
    size_t pre_count_ = 0;
    bool in_utterance_ = false;
    uint32_t uplink_turn_id_ = 1;
    uint32_t uplink_seq_ = 0;
    uint32_t silence_frames_ = 0;
    uint8_t voice_hit_streak_ = 0;
    uint32_t last_mic_log_ms_ = 0;
    float noise_floor_ = 40.0f;

    // Downlink ring buffer of ADPCM frames (~2.5 s)
    static constexpr size_t kDownlinkSlots = kRxBufBytes / kAdpcmMaxBytes;
    DownlinkSlot* rx_slots_ = nullptr;
    std::atomic<size_t> rx_head_{0};
    std::atomic<size_t> rx_tail_{0};
    std::atomic<size_t> rx_count_{0};

    // Separate scratch buffers per task (no heap allocations in loop, no cross-task race)
    int16_t cap_stereo_buf_[kFrameSamples * 2];
    int16_t play_stereo_buf_[kFrameSamples * 2];
    int16_t cap_mono_buf_[kFrameSamples];
    int16_t play_mono_buf_[kFrameSamples];
    uint8_t tx_pkt_[kProtoHdrBytes + kAdpcmMaxBytes];
};
