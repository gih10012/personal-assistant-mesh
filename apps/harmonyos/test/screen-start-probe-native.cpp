// SPDX-License-Identifier: Apache-2.0
#include "probe/screen_start_probe.hpp"
#include <window_manager/oh_display_manager.h>
#include <atomic>
#include <cassert>
#include <chrono>
#include <filesystem>
#include <iostream>
#include <stdexcept>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

struct OH_AVScreenCapture {
    OH_AVScreenCapture_OnStateChange state = nullptr;
    OH_AVScreenCapture_OnError error = nullptr;
    void *stateData = nullptr;
    void *errorData = nullptr;
};
namespace {
enum Mode { STARTED, CANCELED, ERROR, PENDING, INIT_ERROR, RELEASE_ERROR };
Mode mode = STARTED;
std::atomic<int> starts {0}, creates {0}, stops {0}, releases {0};
bool inStart = false, inCallback = false;
std::string attempted;
int64_t Now()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
}
amita::ScreenStartProbeOptions Options(const std::string &root, const std::string &op, int timeout = 100)
{
    attempted = root + "/.amita-screen-start-probe-v1/original-gui/" + op + ".attempted";
    return {root, "original-gui", op, timeout, Now() + 2000};
}
template<class Work> void Rejects(Work work)
{
    bool rejected = false;
    try { work(); } catch (const std::exception &) { rejected = true; }
    assert(rejected);
}
void ChildOk(pid_t child)
{
    int status = 0;
    assert(child > 0 && waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
}
void Emit(amita::ScreenStartProbe &probe, const std::string &root, const std::string &op)
{
    assert(probe.ResultDurable());
    const auto json = probe.ResultJson();
    assert(amita::ProbeJournal(root, "original-gui", op).Read() == json);
    std::cout << json << std::endl;
}
} // namespace

extern "C" {
NativeDisplayManager_ErrorCode OH_NativeDisplayManager_GetDefaultDisplayWidth(int32_t *value)
{ *value = 1080; return DISPLAY_MANAGER_OK; }
NativeDisplayManager_ErrorCode OH_NativeDisplayManager_GetDefaultDisplayHeight(int32_t *value)
{ *value = 1920; return DISPLAY_MANAGER_OK; }
OH_AVScreenCapture *OH_AVScreenCapture_Create()
{
    assert(std::filesystem::file_size(attempted) > 0); // durable attempt before all native effects
    creates++; return new OH_AVScreenCapture();
}
OH_AVSCREEN_CAPTURE_ErrCode OH_AVScreenCapture_SetStateCallback(OH_AVScreenCapture *capture,
    OH_AVScreenCapture_OnStateChange callback, void *data)
{ capture->state = callback; capture->stateData = data; return AV_SCREEN_CAPTURE_ERR_OK; }
OH_AVSCREEN_CAPTURE_ErrCode OH_AVScreenCapture_SetErrorCallback(OH_AVScreenCapture *capture,
    OH_AVScreenCapture_OnError callback, void *data)
{ capture->error = callback; capture->errorData = data; return AV_SCREEN_CAPTURE_ERR_OK; }
OH_AVSCREEN_CAPTURE_ErrCode OH_AVScreenCapture_SetMicrophoneEnabled(OH_AVScreenCapture *, bool enabled)
{ assert(!enabled); return AV_SCREEN_CAPTURE_ERR_OK; }
OH_AVSCREEN_CAPTURE_ErrCode OH_AVScreenCapture_Init(OH_AVScreenCapture *capture, OH_AVScreenCaptureConfig config)
{
    assert(capture->state && capture->error);
    assert(config.dataType == OH_ORIGINAL_STREAM && config.captureMode == OH_CAPTURE_HOME_SCREEN);
    assert(config.audioInfo.micCapInfo.audioSampleRate == 0 && config.audioInfo.micCapInfo.audioChannels == 0);
    assert(config.audioInfo.innerCapInfo.audioSampleRate == 0 && config.audioInfo.innerCapInfo.audioChannels == 0);
    assert(config.videoInfo.videoCapInfo.videoFrameWidth > 0 && config.videoInfo.videoCapInfo.videoFrameHeight > 0);
    return mode == INIT_ERROR ? static_cast<OH_AVSCREEN_CAPTURE_ErrCode>(-778) : AV_SCREEN_CAPTURE_ERR_OK;
}
OH_AVSCREEN_CAPTURE_ErrCode OH_AVScreenCapture_StartScreenCapture(OH_AVScreenCapture *capture)
{
    inStart = true; starts++;
    inCallback = true;
    if (mode == STARTED || mode == RELEASE_ERROR) { capture->state(capture, OH_SCREEN_CAPTURE_STATE_STARTED, capture->stateData); }
    if (mode == CANCELED) { capture->state(capture, OH_SCREEN_CAPTURE_STATE_CANCELED, capture->stateData); }
    if (mode == ERROR) { capture->error(capture, -777, capture->errorData); }
    inCallback = false; inStart = false;
    return AV_SCREEN_CAPTURE_ERR_OK; // A zero return alone must never report started.
}
OH_AVSCREEN_CAPTURE_ErrCode OH_AVScreenCapture_StopScreenCapture(OH_AVScreenCapture *)
{
    assert(!inStart && !inCallback); stops++;
    return mode == CANCELED ? AV_SCREEN_CAPTURE_ERR_OPERATE_NOT_PERMIT : AV_SCREEN_CAPTURE_ERR_OK;
}
OH_AVSCREEN_CAPTURE_ErrCode OH_AVScreenCapture_Release(OH_AVScreenCapture *capture)
{
    assert(!inStart && !inCallback); releases++;
    if (mode == RELEASE_ERROR) { return AV_SCREEN_CAPTURE_ERR_OPERATE_NOT_PERMIT; }
    delete capture; return AV_SCREEN_CAPTURE_ERR_OK;
}
} // extern C

int main(int argc, char **argv)
{
    assert(argc == 2);
    const std::string root = argv[1];
    for (Mode selected : {STARTED, CANCELED, ERROR, PENDING}) {
        mode = selected;
        const auto op = "operation-" + std::to_string(selected);
        amita::ScreenStartProbe probe(Options(root, op, selected == PENDING ? 20 : 100));
        probe.Run(); Emit(probe, root, op);
        assert(!probe.Unreleased());
        Rejects([&] { amita::ScreenStartProbe replay(Options(root, op)); });
    }
    {
        mode = STARTED;
        amita::ScreenStartProbe probe(Options(root, "prestart"));
        const int before = creates;
        probe.Cancel(); probe.Run(); Emit(probe, root, "prestart");
        assert(creates == before);
    }
    {
        mode = PENDING;
        amita::ScreenStartProbe probe(Options(root, "on-work-stop", 1000));
        const int before = starts;
        std::thread worker([&] { probe.Run(); });
        while (starts == before) { std::this_thread::yield(); }
        probe.CancelAndWait(); worker.join(); Emit(probe, root, "on-work-stop");
    }
    {
        mode = INIT_ERROR;
        amita::ScreenStartProbe probe(Options(root, "init-error"));
        const int before = starts;
        probe.Run(); Emit(probe, root, "init-error"); assert(starts == before);
    }
    assert(creates == 6 && starts == 5 && stops == 5 && releases == 6);
    {
        auto foreground = amita::CaptureFence::Acquire(root);
        const auto child = fork();
        if (child == 0) { Rejects([&] { amita::CaptureFence::Acquire(root); }); _exit(0); }
        ChildOk(child);
    }
    {
        const auto child = fork();
        if (child == 0) { amita::ProbeJournal(root, "original-gui", "crash").Attempt(); _exit(0); }
        ChildOk(child);
        Rejects([&] { amita::ProbeJournal(root, "original-gui", "crash").Read(); });
        Rejects([&] { amita::ScreenStartProbe replay(Options(root, "crash")); });
    }
    {
        const std::string quarantine = root + "/quarantine";
        std::filesystem::create_directory(quarantine);
        const auto child = fork();
        if (child == 0) {
            mode = RELEASE_ERROR;
            auto *probe = new amita::ScreenStartProbe(Options(quarantine, "failed-release"));
            probe->Run(); assert(probe->Unreleased() && probe->ResultDurable());
            _exit(0); // Simulate process death after a failed Release, never free live userdata.
        }
        ChildOk(child);
        Rejects([&] { amita::CaptureFence::Acquire(quarantine); });
        assert(amita::ProbeJournal(quarantine, "original-gui", "failed-release").Read().find("\"release_code\":0") == std::string::npos);
    }
}
