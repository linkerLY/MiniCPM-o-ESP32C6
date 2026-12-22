#include "audio_engine.h"
#include "ima_adpcm.h"
#include <Arduino.h>
#include <math.h>
#include <string.h>
#include "../codec_board/codec_board.h"
#include "../codec_board/codec_init.h"
#include "../esp_codec_dev/include/esp_codec_dev.h"

namespace {
inline void put16le(uint8_t* p, uint16_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFF);
    p[1] = static_cast<uint8_t>((v >> 8) & 0xFF);
}
inline void put32le(uint8_t* p, uint32_t v) {
    p[0] = static_cast<uint8_t>(v & 0xFF);
    p[1] = static_cast<uint8_t>((v >> 8) & 0xFF);
    p[2] = static_cast<uint8_t>((v >> 16) & 0xFF);
    p[3] = static_cast<uint8_t>((v >> 24) & 0xFF);
}
inline uint16_t get16le(const uint8_t* p) {
    return static_cast<uint16_t>(p[0]) | (static_cast<uint16_t>(p[1]) << 8);
}
inline uint32_t get32le(const uint8_t* p) {
    return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
           (static_cast<uint32_t>(p[2]) << 16) | (static_cast<uint32_t>(p[3]) << 24);
}
}  // namespace

bool AudioEngine::init(BoardPower* power, i2c_master_bus_handle_t i2c_bus, int volume, int mic_gain_db) {
    (void)i2c_bus;
    power_ = power;
    volume_ = volume;
    mic_gain_db_ = mic_gain_db;
    if (!power_) return false;

    rx_slots_ = static_cast<DownlinkSlot*>(heap_caps_malloc(sizeof(DownlinkSlot) * kDownlinkSlots, MALLOC_CAP_DEFAULT));
    if (!rx_slots_) {
        Serial.println("[AUDIO] Failed to allocate downlink ring buffer");
        return false;
    }

    power_->setPaEnabled(false);
    power_->setAudioPower(true);
    delay(40);
    audio_powered_ = true;

    set_codec_board_type("C6_ePaper_1_54");
    codec_init_cfg_t cfg = {};
    cfg.in_mode = CODEC_I2S_MODE_TDM;
    cfg.out_mode = CODEC_I2S_MODE_TDM;
    if (init_codec(&cfg) != 0) {
        Serial.println("[AUDIO] init_codec failed");
        return false;
    }
    mic_handle_ = get_record_handle();
    spk_handle_ = get_playback_handle();
    if (!openCodec()) return false;

    codec_ready_ = true;
    Serial.printf("[AUDIO] ES8311 init OK (vol=%d gain=%ddB)\n", volume_, mic_gain_db_);
    return true;
}

bool AudioEngine::openCodec() {
    if (!mic_handle_ || !spk_handle_) return false;
    auto mic = static_cast<esp_codec_dev_handle_t>(mic_handle_);
    auto spk = static_cast<esp_codec_dev_handle_t>(spk_handle_);
    esp_codec_dev_sample_info_t fs = {};
    fs.sample_rate = kAudioRate;
    fs.channel = 2;
    fs.bits_per_sample = 16;
    if (esp_codec_dev_open(spk, &fs) != ESP_OK) return false;
    if (esp_codec_dev_open(mic, &fs) != ESP_OK) return false;
    esp_codec_dev_set_out_vol(spk, volume_);
    esp_codec_dev_set_in_gain(mic, mic_gain_db_);
    esp_codec_dev_set_out_mute(spk, false);
    return true;
}

void AudioEngine::closeCodec() {
    if (!mic_handle_ || !spk_handle_) return;
    esp_codec_dev_close(static_cast<esp_codec_dev_handle_t>(spk_handle_));
    esp_codec_dev_close(static_cast<esp_codec_dev_handle_t>(mic_handle_));
}

void AudioEngine::powerDownAudio() {
    listening_.store(false);
    speaking_.store(false);
    awaiting_playback_.store(false);
    rx_head_.store(0);
    rx_tail_.store(0);
    rx_count_.store(0);
    in_utterance_ = false;
    pre_count_ = 0;
    voice_hit_streak_ = 0;
    // Keep EXIO1 (AudioVCC) ON during standby so ES8311 never clamps the shared I2C bus.
    // Disable the external speaker amp (EXIO3), which dominates idle audio power.
    if (power_) {
        power_->setPaEnabled(false);
    }
}

void AudioEngine::powerUpAudio() {
    if (power_) {
        power_->setAudioPower(true);
    }
    audio_powered_ = true;
}

void AudioEngine::setUplinkCallback(UplinkFrameCallback cb, void* user) {
    uplink_cb_ = cb;
    uplink_user_ = user;
}

void AudioEngine::setListening(bool enabled) {
    listening_.store(enabled);
    if (!enabled) {
        awaiting_playback_.store(false);
        in_utterance_ = false;
        pre_count_ = 0;
        silence_frames_ = 0;
    }
}

void AudioEngine::beginTurnPlayback(uint32_t turn_id) {
    active_play_turn_.store(turn_id);
    play_end_received_.store(false);
    played_ms_.store(0);
    awaiting_playback_.store(true);
    awaiting_deadline_ms_.store(millis() + 12000);
}

void AudioEngine::endTurnPlayback(uint32_t turn_id) {
    if (turn_id == active_play_turn_.load()) {
        play_end_received_.store(true);
        if (!speaking_.load() && rx_count_.load() == 0) {
            awaiting_playback_.store(false);
        }
    }
}

bool AudioEngine::pushDownlinkFrame(const uint8_t* data, size_t len) {
    if (!rx_slots_ || !data || len < kProtoHdrBytes) return false;
    uint16_t magic = get16le(data);
    uint8_t ver = data[2];
    uint8_t flags = data[3];
    uint32_t turn_id = get32le(data + 4);
    uint16_t sample_count = get16le(data + 12);
    uint16_t payload_bytes = get16le(data + 14);
    if (magic != kProtoMagic || ver != kProtoVersion) return false;
    if (len != kProtoHdrBytes + payload_bytes || payload_bytes > kAdpcmMaxBytes) return false;
    if (turn_id <= cancelled_up_to_.load()) return true;  // drop stale frame

    if (flags & kFlagEnd) {
        play_end_received_.store(true);
    }
    if (payload_bytes == 0) return true;

    if (rx_count_.load() >= kDownlinkSlots) {
        return false;
    }
    size_t head = rx_head_.load();
    DownlinkSlot& slot = rx_slots_[head];
    slot.turn_id = turn_id;
    slot.sample_count = sample_count;
    slot.payload_bytes = payload_bytes;
    slot.flags = flags;
    memcpy(slot.payload, data + kProtoHdrBytes, payload_bytes);
    rx_head_.store((head + 1) % kDownlinkSlots);
    rx_count_.fetch_add(1);
    return true;
}

void AudioEngine::abortPlayback(uint32_t cancel_turn_id) {
    cancelled_up_to_.store(cancel_turn_id);
    rx_head_.store(0);
    rx_tail_.store(0);
    rx_count_.store(0);
    play_end_received_.store(false);
    awaiting_playback_.store(false);
    play_rms_env_.store(0.0f);
    barge_streak_ = 0;
    // Thread-safe mute without touching play_stereo_buf_/spk_handle_ owned by playback task.
    if (speaking_.exchange(false)) {
        if (power_) power_->setPaEnabled(false);
    }
    echo_guard_until_ms_ = millis() + 200;
}

void AudioEngine::writeStereoSilence(int blocks) {
    if (!codec_ready_ || !audio_powered_) return;
    memset(play_stereo_buf_, 0, sizeof(play_stereo_buf_));
    auto spk = static_cast<esp_codec_dev_handle_t>(spk_handle_);
    for (int i = 0; i < blocks; ++i) {
        esp_codec_dev_write(spk, play_stereo_buf_, sizeof(play_stereo_buf_));
    }
}

void AudioEngine::playChime(uint16_t freq_hz, uint16_t ms) {
    if (!codec_ready_ || !audio_powered_) return;
    bool was_pa = speaking_.load();
    if (!was_pa && power_) {
        power_->setPaEnabled(true);
        delay(45);  // Allow NS4150B amp to exit shutdown cleanly
    }
    auto spk = static_cast<esp_codec_dev_handle_t>(spk_handle_);
    size_t total = (kAudioRate * ms) / 1000;
    size_t emitted = 0;
    while (emitted < total) {
        size_t n = (total - emitted) < kFrameSamples ? (total - emitted) : kFrameSamples;
        for (size_t i = 0; i < n; ++i) {
            float t = static_cast<float>(emitted + i) / kAudioRate;
            float dur = ms / 1000.0f;
            float env = 1.0f;
            if (t < 0.01f) env = t / 0.01f;
            else if (dur - t < 0.02f) env = (dur - t) / 0.02f;
            int16_t s = static_cast<int16_t>(sinf(6.2831853f * freq_hz * t) * 14000.0f * env);
            play_stereo_buf_[i * 2] = s;
            play_stereo_buf_[i * 2 + 1] = s;
        }
        esp_codec_dev_write(spk, play_stereo_buf_, n * 2 * sizeof(int16_t));
        emitted += n;
    }
    writeStereoSilence(2);
    delay(35);
    if (!was_pa && power_) {
        power_->setPaEnabled(false);
    }
    echo_guard_until_ms_ = millis() + 200;
    Serial.printf("[AUDIO] chime done (%uHz %ums)\n", static_cast<unsigned>(freq_hz), static_cast<unsigned>(ms));
}

void AudioEngine::playStartChime() {
    if (!codec_ready_ || !audio_powered_) return;
    bool was_pa = speaking_.load();
    if (!was_pa && power_) {
        power_->setPaEnabled(true);
        delay(45);
    }
    auto spk = static_cast<esp_codec_dev_handle_t>(spk_handle_);
    auto emitTone = [&](uint16_t freq_hz, uint16_t ms) {
        size_t total = (kAudioRate * ms) / 1000;
        size_t emitted = 0;
        while (emitted < total) {
            size_t n = (total - emitted) < kFrameSamples ? (total - emitted) : kFrameSamples;
            for (size_t i = 0; i < n; ++i) {
                float t = static_cast<float>(emitted + i) / kAudioRate;
                float dur = ms / 1000.0f;
                float env = 1.0f;
                if (t < 0.01f) env = t / 0.01f;
                else if (dur - t < 0.02f) env = (dur - t) / 0.02f;
                int16_t s = static_cast<int16_t>(sinf(6.2831853f * freq_hz * t) * 14000.0f * env);
                play_stereo_buf_[i * 2] = s;
                play_stereo_buf_[i * 2 + 1] = s;
            }
            esp_codec_dev_write(spk, play_stereo_buf_, n * 2 * sizeof(int16_t));
            emitted += n;
        }
    };
    emitTone(660, 110);
    emitTone(880, 130);
    writeStereoSilence(2);
    delay(35);
    if (!was_pa && power_) {
        power_->setPaEnabled(false);
    }
    echo_guard_until_ms_ = millis() + 220;
    Serial.println("[AUDIO] chime done (start 660->880Hz)");
}

void AudioEngine::playStopChime() {
    if (!codec_ready_ || !audio_powered_) return;
    bool was_pa = speaking_.load();
    if (!was_pa && power_) {
        power_->setPaEnabled(true);
        delay(45);
    }
    auto spk = static_cast<esp_codec_dev_handle_t>(spk_handle_);
    auto emitTone = [&](uint16_t freq_hz, uint16_t ms) {
        size_t total = (kAudioRate * ms) / 1000;
        size_t emitted = 0;
        while (emitted < total) {
            size_t n = (total - emitted) < kFrameSamples ? (total - emitted) : kFrameSamples;
            for (size_t i = 0; i < n; ++i) {
                float t = static_cast<float>(emitted + i) / kAudioRate;
                float dur = ms / 1000.0f;
                float env = 1.0f;
                if (t < 0.01f) env = t / 0.01f;
                else if (dur - t < 0.02f) env = (dur - t) / 0.02f;
                int16_t s = static_cast<int16_t>(sinf(6.2831853f * freq_hz * t) * 14000.0f * env);
                play_stereo_buf_[i * 2] = s;
                play_stereo_buf_[i * 2 + 1] = s;
            }
            esp_codec_dev_write(spk, play_stereo_buf_, n * 2 * sizeof(int16_t));
            emitted += n;
        }
    };
    emitTone(660, 90);
    emitTone(440, 130);
    writeStereoSilence(2);
    delay(35);
    if (!was_pa && power_) {
        power_->setPaEnabled(false);
    }
    echo_guard_until_ms_ = millis() + 200;
    Serial.println("[AUDIO] chime done (stop 660->440Hz)");
}

uint32_t AudioEngine::freeDownlinkBytes() const {
    size_t used = rx_count_.load() * kAdpcmMaxBytes;
    return used >= kRxBufBytes ? 0 : static_cast<uint32_t>(kRxBufBytes - used);
}

bool AudioEngine::popPendingActivity() {
    return speech_activity_.exchange(false);
}

bool AudioEngine::popPlaybackIdleTimeout() {
    return playback_idle_timed_out_.exchange(false);
}

bool AudioEngine::popVoiceBargeIn() {
    return voice_barge_in_.exchange(false);
}

void AudioEngine::emitFrame(uint32_t turn_id, uint32_t seq, const int16_t* pcm, size_t n, bool end_flag) {
    if (!uplink_cb_) return;
    size_t payload_len = ima_adpcm_encode(pcm, n, tx_pkt_ + kProtoHdrBytes, kAdpcmMaxBytes);
    if (payload_len == 0) return;
    uint8_t flags = kFlagAdpcm | (end_flag ? kFlagEnd : 0);
    put16le(tx_pkt_ + 0, kProtoMagic);
    tx_pkt_[2] = kProtoVersion;
    tx_pkt_[3] = flags;
    put32le(tx_pkt_ + 4, turn_id);
    put32le(tx_pkt_ + 8, seq);
    put16le(tx_pkt_ + 12, static_cast<uint16_t>(n));
    put16le(tx_pkt_ + 14, static_cast<uint16_t>(payload_len));
    uplink_cb_(tx_pkt_, kProtoHdrBytes + payload_len, uplink_user_);
}

void AudioEngine::emitEndFrame(uint32_t turn_id, uint32_t seq) {
    if (!uplink_cb_) return;
    put16le(tx_pkt_ + 0, kProtoMagic);
    tx_pkt_[2] = kProtoVersion;
    tx_pkt_[3] = kFlagAdpcm | kFlagEnd;
    put32le(tx_pkt_ + 4, turn_id);
    put32le(tx_pkt_ + 8, seq);
    put16le(tx_pkt_ + 12, 0);
    put16le(tx_pkt_ + 14, 0);
    uplink_cb_(tx_pkt_, kProtoHdrBytes, uplink_user_);
}

void AudioEngine::tickCapture() {
    if (!codec_ready_ || !audio_powered_ || !listening_.load()) {
        delay(5);
        return;
    }
    // Half-duplex echo protection during reply wait/tail, plus double-talk barge-in while speaking.
    uint32_t now_ms_guard = millis();
    if (awaiting_playback_.load() && static_cast<int32_t>(now_ms_guard - awaiting_deadline_ms_.load()) >= 0) {
        awaiting_playback_.store(false);
    }
    if (speaking_.load()) {
        auto mic = static_cast<esp_codec_dev_handle_t>(mic_handle_);
        int rerr = esp_codec_dev_read(mic, cap_stereo_buf_, sizeof(cap_stereo_buf_));
        in_utterance_ = false;
        pre_count_ = 0;
        silence_frames_ = 0;
        voice_hit_streak_ = 0;
        if (rerr != ESP_OK) {
            delay(5);
            return;
        }
        cap_reads_.fetch_add(1);
        uint64_t sum_sq = 0;
        int32_t peak = 0;
        for (size_t i = 0; i < kFrameSamples; ++i) {
            int16_t s = cap_stereo_buf_[i * 2];
            int32_t a = s < 0 ? -int32_t(s) : int32_t(s);
            if (a > peak) peak = a;
            sum_sq += static_cast<uint64_t>(int32_t(s) * int32_t(s));
        }
        float rms = sqrtf(static_cast<float>(sum_sq) / kFrameSamples);
        last_rms_.store(rms);
        last_peak_.store(peak);

        uint32_t elapsed = now_ms_guard - play_started_ms_.load();
        if (elapsed < 1000) {
            if (rms > echo_rms_peak_) echo_rms_peak_ = rms;
            barge_streak_ = 0;
            play_quiet_frames_ = 0;
            return;
        }
        float prms = play_rms_env_.load();
        if (prms < 400.0f) {
            if (play_quiet_frames_ < 50) play_quiet_frames_++;
        } else {
            play_quiet_frames_ = 0;
        }
        bool pause_barge = (play_quiet_frames_ >= 12) &&
                           (rms >= fmaxf(650.0f, noise_floor_ * 4.0f + 250.0f)) &&
                           (peak >= 2200);
        bool loud_barge = (rms >= fmaxf(3200.0f, echo_rms_peak_ * 1.85f + 600.0f)) &&
                          (peak >= 9000);
        if (pause_barge || loud_barge) {
            barge_streak_++;
        } else {
            barge_streak_ = 0;
            if (prms >= 400.0f && rms > echo_rms_peak_) {
                echo_rms_peak_ = echo_rms_peak_ * 0.7f + rms * 0.3f;
            } else {
                echo_rms_peak_ = fmaxf(900.0f, echo_rms_peak_ * 0.996f);
            }
        }
        if (now_ms_guard - last_play_mic_log_ms_ >= 2000) {
            last_play_mic_log_ms_ = now_ms_guard;
            Serial.printf("[MIC-PLAY] rms=%.1f peak=%ld echo=%.1f play=%.1f quiet=%u streak=%u\n",
                          rms, static_cast<long>(peak), echo_rms_peak_, prms,
                          static_cast<unsigned>(play_quiet_frames_), static_cast<unsigned>(barge_streak_));
        }
        uint8_t need = pause_barge ? 5 : 6;
        if (barge_streak_ >= need) {  // 100-120 ms consecutive voice while speaking
            barge_streak_ = 0;
            voice_barge_in_.store(true);
            Serial.printf("[BARGE] voice detected rms=%.1f peak=%ld echo=%.1f play=%.1f quiet=%u\n",
                          rms, static_cast<long>(peak), echo_rms_peak_, prms,
                          static_cast<unsigned>(play_quiet_frames_));
        }
        return;
    }
    if (awaiting_playback_.load() ||
        static_cast<int32_t>(now_ms_guard - echo_guard_until_ms_) < 0) {
        in_utterance_ = false;
        pre_count_ = 0;
        silence_frames_ = 0;
        voice_hit_streak_ = 0;
        delay(5);
        return;
    }

    auto mic = static_cast<esp_codec_dev_handle_t>(mic_handle_);
    int rerr = esp_codec_dev_read(mic, cap_stereo_buf_, sizeof(cap_stereo_buf_));
    if (rerr != ESP_OK) {
        static uint32_t last_err_ms = 0;
        if (millis() - last_err_ms >= 1000) {
            last_err_ms = millis();
            Serial.printf("[MIC-ERR] esp_codec_dev_read=%d\n", rerr);
        }
        delay(5);
        return;
    }
    cap_reads_.fetch_add(1);

    // Verified hardware fact: only CH0 carries the ES8311 MIC signal; CH1 is zero.
    uint64_t sum_sq = 0;
    int32_t peak = 0;
    for (size_t i = 0; i < kFrameSamples; ++i) {
        int16_t s = cap_stereo_buf_[i * 2];
        cap_mono_buf_[i] = s;
        int32_t a = s < 0 ? -int32_t(s) : int32_t(s);
        if (a > peak) peak = a;
        sum_sq += static_cast<uint64_t>(int32_t(s) * int32_t(s));
    }
    float rms = sqrtf(static_cast<float>(sum_sq) / kFrameSamples);

    // Calibrated adaptive noise floor for C6_ePaper_1_54 MEMS mic
    if (!in_utterance_) {
        noise_floor_ = noise_floor_ * 0.96f + rms * 0.04f;
        if (noise_floor_ < 15.0f) noise_floor_ = 15.0f;
        if (noise_floor_ > 350.0f) noise_floor_ = 350.0f;
    }
    float start_thresh = noise_floor_ * 2.8f + 90.0f;
    float hold_thresh = noise_floor_ * 1.8f + 50.0f;
    last_rms_.store(rms);
    last_peak_.store(peak);
    last_thr_.store(start_thresh);

    uint32_t now_ms = millis();
    if (now_ms - last_mic_log_ms_ >= 1000) {
        last_mic_log_ms_ = now_ms;
        Serial.printf("[MIC] rms=%.1f peak=%ld floor=%.1f thr=%.1f talk=%d\n",
                      rms, static_cast<long>(peak), noise_floor_, start_thresh, in_utterance_ ? 1 : 0);
    }

    if (!in_utterance_) {
        // Push frame into 200 ms circular pre-buffer
        memcpy(pre_buf_[pre_head_], cap_mono_buf_, sizeof(cap_mono_buf_));
        pre_head_ = (pre_head_ + 1) % kPreFrames;
        if (pre_count_ < kPreFrames) pre_count_++;

        bool voice_hit = (rms >= start_thresh) || (peak >= 950);
        if (voice_hit) {
            voice_hit_streak_++;
        } else {
            voice_hit_streak_ = 0;
        }

        if (voice_hit_streak_ >= 3) {  // 3 consecutive 20ms frames (60ms)
            voice_hit_streak_ = 0;
            in_utterance_ = true;
            silence_frames_ = 0;
            uplink_seq_ = 0;
            speech_activity_.store(true);
            Serial.printf("[TX] start turn=%lu rms=%.1f peak=%ld thr=%.1f\n",
                          static_cast<unsigned long>(uplink_turn_id_), rms, static_cast<long>(peak), start_thresh);

            // Flush pre-buffer so first syllable is never clipped
            size_t start = (pre_head_ + kPreFrames - pre_count_) % kPreFrames;
            for (size_t i = 0; i < pre_count_; ++i) {
                size_t idx = (start + i) % kPreFrames;
                emitFrame(uplink_turn_id_, uplink_seq_++, pre_buf_[idx], kFrameSamples, false);
            }
            pre_count_ = 0;
        }
    } else {
        if (rms >= hold_thresh || peak >= 450) {
            silence_frames_ = 0;
            speech_activity_.store(true);
            emitFrame(uplink_turn_id_, uplink_seq_++, cap_mono_buf_, kFrameSamples, false);
        } else {
            silence_frames_++;
            // Emit trailing frames up to 300 ms, then wait until 1.0 s silence to commit turn
            if (silence_frames_ <= 15) {
                emitFrame(uplink_turn_id_, uplink_seq_++, cap_mono_buf_, kFrameSamples, false);
            }
            if (silence_frames_ >= 50) {  // 50 * 20 ms = 1.0 s silence
                emitEndFrame(uplink_turn_id_, uplink_seq_++);
                Serial.printf("[TX] end turn=%lu frames=%lu\n",
                              static_cast<unsigned long>(uplink_turn_id_),
                              static_cast<unsigned long>(uplink_seq_));
                in_utterance_ = false;
                silence_frames_ = 0;
                uplink_turn_id_++;
            }
        }
    }
}

void AudioEngine::tickPlayback() {
    if (!codec_ready_ || !audio_powered_) {
        delay(5);
        return;
    }

    size_t count = rx_count_.load();
    if (count == 0) {
        if (speaking_.load() && play_end_received_.load()) {
            writeStereoSilence(3);
            delay(50);
            if (power_) power_->setPaEnabled(false);
            speaking_.store(false);
            play_rms_env_.store(0.0f);
            awaiting_playback_.store(false);
            play_end_received_.store(false);
            echo_guard_until_ms_ = millis() + 450;
        } else if (speaking_.load() && !play_end_received_.load() &&
                   static_cast<int32_t>(millis() - last_play_frame_ms_.load()) >= 3500) {
            writeStereoSilence(2);
            delay(30);
            if (power_) power_->setPaEnabled(false);
            speaking_.store(false);
            play_rms_env_.store(0.0f);
            awaiting_playback_.store(false);
            play_end_received_.store(false);
            echo_guard_until_ms_ = millis() + 450;
            playback_idle_timed_out_.store(true);
            Serial.println("[AUDIO] playback idle timeout -> listening");
        } else if (!speaking_.load() && play_end_received_.load()) {
            awaiting_playback_.store(false);
            play_end_received_.store(false);
        }
        delay(4);
        return;
    }

    // Start speaker amp once we have a small jitter pre-buffer (or stream end already arrived)
    if (!speaking_.load()) {
        if (count < 4 && !play_end_received_.load()) {
            delay(4);
            return;
        }
        if (power_) {
            power_->setPaEnabled(true);
            delay(45);  // Allow NS4150B amp to exit shutdown cleanly
        }
        play_started_ms_.store(millis());
        play_rms_env_.store(0.0f);
        echo_rms_peak_ = 1200.0f;
        play_quiet_frames_ = 0;
        barge_streak_ = 0;
        speaking_.store(true);
        awaiting_playback_.store(false);
        last_play_frame_ms_.store(millis());
    }

    size_t tail = rx_tail_.load();
    DownlinkSlot slot = rx_slots_[tail];
    rx_tail_.store((tail + 1) % kDownlinkSlots);
    rx_count_.fetch_sub(1);

    if (slot.turn_id <= cancelled_up_to_.load()) return;

    size_t decoded = 0;
    if (slot.flags & kFlagAdpcm) {
        decoded = ima_adpcm_decode(slot.payload, slot.payload_bytes, slot.sample_count, play_mono_buf_, kFrameSamples);
    } else {
        decoded = slot.payload_bytes / 2;
        if (decoded > kFrameSamples) decoded = kFrameSamples;
        memcpy(play_mono_buf_, slot.payload, decoded * 2);
    }

    if (decoded > 0) {
        uint64_t play_sq = 0;
        for (size_t i = 0; i < decoded; ++i) {
            int16_t s = play_mono_buf_[i];
            play_stereo_buf_[i * 2] = s;
            play_stereo_buf_[i * 2 + 1] = s;
            play_sq += static_cast<uint64_t>(int32_t(s) * int32_t(s));
        }
        float play_rms = sqrtf(static_cast<float>(play_sq) / decoded);
        float cur_env = play_rms_env_.load();
        float next_env = (play_rms > cur_env) ? play_rms : (cur_env * 0.92f);
        play_rms_env_.store(next_env);
        esp_codec_dev_write(static_cast<esp_codec_dev_handle_t>(spk_handle_), play_stereo_buf_, decoded * 2 * sizeof(int16_t));
        played_ms_.fetch_add(static_cast<uint32_t>((decoded * 1000) / kAudioRate));
        last_play_frame_ms_.store(millis());
    }
}
