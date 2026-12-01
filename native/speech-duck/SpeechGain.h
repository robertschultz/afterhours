#pragma once

#include <algorithm>
#include <atomic>
#include <cstdint>

class SpeechGain {
public:
    static constexpr int64_t leaseMilliseconds = 750;
    static constexpr float ducked = 0.20f;

    void renew(int64_t now) noexcept {
        expires.store(now + leaseMilliseconds, std::memory_order_release);
    }

    void release() noexcept {
        expires.store(0, std::memory_order_release);
    }

    void reset() noexcept {
        release();
        resetGain.store(true, std::memory_order_release);
    }

    void process(float* stereo, int frames, int rate, int64_t now) noexcept {
        if (!stereo || frames <= 0 || rate < 8000 || rate > 192000) return;
        if (resetGain.exchange(false, std::memory_order_acq_rel)) gain = 1.0f;
        const auto until = expires.load(std::memory_order_acquire);
        if (until <= now && gain == 1.0f) return;
        const int activeFrames = until > now ? std::min<int64_t>(frames, ((until - now) * rate + 999) / 1000) : 0;
        constexpr float delta = 1.0f - ducked;
        const float attack = delta / (0.080f * rate);
        const float release = delta / (0.250f * rate);
        for (int i = 0; i < frames; ++i) {
            // Expiry takes effect within a buffer as well as between callbacks.
            gain = i < activeFrames ? std::max(ducked, gain - attack) : std::min(1.0f, gain + release);
            stereo[2 * i] *= gain;
            stereo[2 * i + 1] *= gain;
        }
    }

private:
    static_assert(std::atomic<int64_t>::is_always_lock_free);
    std::atomic<int64_t> expires{0};
    std::atomic<bool> resetGain{false};
    float gain = 1.0f;  // Audio thread only.
};
