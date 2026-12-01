#include "HyphyEngineSpeechDuck.cpp"

#include <cassert>
#include <cstdio>
#include <vector>

class Peer final : public IVdjCallbacks8 {
public:
    HRESULT SendCommand(const char*) override { assert(false); return E_FAIL; }
    HRESULT GetInfo(const char* query, double* result) override {
        if (std::strcmp(query, "get_plugindeck") != 0) return E_FAIL;
        *result = deck;
        return S_OK;
    }
    HRESULT GetStringInfo(const char*, void*, int) override { return E_FAIL; }
    HRESULT DeclareParameter(void* storage, int type, int id, const char*, const char*, float size) override {
        assert(type == VDJPARAM_STRING && id == 1 && size >= 24);
        command = static_cast<char*>(storage);
        commandSize = static_cast<int>(size);
        return S_OK;
    }
    HRESULT GetSongBuffer(int, int, short**) override { return E_FAIL; }

    double deck = 1;
    char* command = nullptr;
    int commandSize = 0;
};

int main() {
    constexpr int rate = 48000;
    Peer callback;
    HyphyEngineSpeechDuck plugin;
    plugin.cb = &callback;
    plugin.SampleRate = rate;
    plugin.OnLoad();
    const auto render = [&] {
        std::vector<float> stereo(rate, 0.5f);
        plugin.OnProcessSamples(stereo.data(), rate / 2);
        return stereo.back() * 2;
    };
    const auto pulse = [&](int64_t at, bool on) {
        std::snprintf(callback.command, callback.commandSize, "%lld.%d",
                      static_cast<long long>(at), static_cast<int>(on));
        plugin.OnParameter(1);
    };
    const auto currentTime = [] {
        return std::chrono::duration_cast<std::chrono::microseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count();
    };
    assert(plugin.OnStart() == E_FAIL);
    pulse(currentTime(), true);
    assert(render() == 1.0f);
    callback.deck = 0;
    assert(plugin.OnStart() == S_OK);
    pulse(currentTime() - 600000, true);
    assert(render() == 1.0f);
    const auto firstPulse = currentTime();
    pulse(firstPulse, true);
    assert(render() == .20f);
    pulse(firstPulse + 1, false);
    pulse(firstPulse, true);
    assert(render() == 1.0f);
    plugin.OnStop();
    assert(render() == 1.0f);
}
