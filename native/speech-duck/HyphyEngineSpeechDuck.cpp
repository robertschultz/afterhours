#include <vdjDsp8.h>

#include <charconv>
#include <chrono>
#include <cstring>
#include <mutex>
#include <string_view>

#include "SpeechGain.h"

namespace {
int64_t nowMilliseconds() noexcept {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}
}

class HyphyEngineSpeechDuck final : public IVdjPluginDsp8 {
public:
    HRESULT VDJ_API OnLoad() override {
        DeclareParameterString(command, 1, "Program speech", "Speech", sizeof(command));
        return S_OK;
    }

    HRESULT VDJ_API OnGetPluginInfo(TVdjPluginInfo8* info) override {
        info->PluginName = "Hyphy Engine Speech Duck";
        info->Author = "Hyphy Engine";
        info->Description = "Temporary Talk attenuation on the software master output";
        info->Version = "0.1.0";
        info->Bitmap = nullptr;
        info->Flags = 0;
        return S_OK;
    }

    HRESULT VDJ_API OnStart() override {
        double deck = -1;
        const bool master = GetInfo("get_plugindeck", &deck) == S_OK && deck == 0;
        gain.reset();
        onMaster.store(master, std::memory_order_release);
        return master ? S_OK : E_FAIL;
    }

    HRESULT VDJ_API OnStop() override {
        onMaster.store(false, std::memory_order_release);
        gain.release();
        return S_OK;
    }

    HRESULT VDJ_API OnParameter(int id) override {
        if (id != 1 || !onMaster.load(std::memory_order_acquire)) return S_OK;
        const std::lock_guard<std::mutex> lock(commandMutex);
        const std::string_view text(command, strnlen(command, sizeof(command)));
        const auto separator = text.find('.');
        if (separator == std::string_view::npos || separator + 2 != text.size()) return S_OK;
        const auto state = text.back();
        if (state != '0' && state != '1') return S_OK;
        int64_t sent = 0;
        const auto parsed = std::from_chars(text.data(), text.data() + separator, sent);
        if (parsed.ec != std::errc() || parsed.ptr != text.data() + separator) return S_OK;
        const auto now = std::chrono::duration_cast<std::chrono::microseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count();
        if (sent <= lastSent || sent < now - 450000 || sent > now + 10000) return S_OK;
        lastSent = sent;
        if (state == '1') gain.renew(nowMilliseconds());
        else gain.release();
        return S_OK;
    }

    HRESULT VDJ_API OnProcessSamples(float* buffer, int frames) override {
        if (onMaster.load(std::memory_order_acquire))
            gain.process(buffer, frames, SampleRate, nowMilliseconds());
        return S_OK;
    }

private:
    std::atomic<bool> onMaster{false};
    SpeechGain gain;
    std::mutex commandMutex; // SDK control callbacks only.
    int64_t lastSent = 0;
    char command[48]{};
};

HRESULT VDJ_API DllGetClassObject(const GUID& cls, const GUID& iid, void** object) {
    if (!object) return E_FAIL;
    *object = nullptr;
    if (std::memcmp(&cls, &CLSID_VdjPlugin8, sizeof(GUID)) ||
        std::memcmp(&iid, &IID_IVdjPluginDsp8, sizeof(GUID))) return CLASS_E_CLASSNOTAVAILABLE;
    *object = new HyphyEngineSpeechDuck();
    return S_OK;
}
