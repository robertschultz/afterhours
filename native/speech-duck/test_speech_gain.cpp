#include "SpeechGain.h"

#include <cassert>
#include <cmath>
#include <vector>

int main() {
    constexpr int rate = 48000;
    SpeechGain gain;
    const auto block = [&](int frames, int64_t time) {
        std::vector<float> source(2 * frames);
        for (int i = 0; i < frames; ++i) {
            source[2 * i] = 0.75f;
            source[2 * i + 1] = -0.5f;
        }
        gain.process(source.data(), frames, rate, time);
        for (int i = 0; i < frames; ++i)
            assert(std::abs(source[2 * i] / .75f - source[2 * i + 1] / -.5f) < 1e-6f);
        return source.back() / -.5f;
    };
    assert(block(32, 100) == 1.0f);
    gain.renew(150);
    const auto attack = block(rate / 25, 150);
    assert(attack > .55f && attack < .65f);
    assert(std::abs(block(rate / 10, 200) - .20f) < 1e-5f);
    assert(std::abs(block(32, 899) - .20f) < 1e-5f);
    assert(block(rate / 3, 900) == 1.0f);
    gain.renew(1300);
    assert(std::abs(block(rate / 10, 1300) - .20f) < 1e-5f);
    gain.renew(1900);
    assert(std::abs(block(32, 2060) - .20f) < 1e-5f);
    gain.release();
    const auto release = block(rate / 8, 2061);
    assert(release > .55f && release < .65f);
    assert(block(rate / 3, 2200) == 1.0f);
    gain.renew(2700);
    assert(std::abs(block(rate / 10, 2700) - .20f) < 1e-5f);
    gain.reset();
    assert(block(32, 2800) == 1.0f);
}
