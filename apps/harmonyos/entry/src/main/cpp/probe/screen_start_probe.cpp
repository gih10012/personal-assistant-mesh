// SPDX-License-Identifier: Apache-2.0
#include "screen_start_probe.hpp"
#include <window_manager/oh_display_manager.h>
#include <algorithm>
#include <stdexcept>

namespace {
constexpr int32_t ERR_DISPLAY = -1002;
constexpr int32_t ERR_MEMORY = -1009;
int64_t WallTimeMs()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
}
std::string Code(const std::optional<int32_t> &value) { return value ? std::to_string(*value) : "null"; }
} // namespace

amita::ScreenStartProbe::ScreenStartProbe(ScreenStartProbeOptions options)
    : options_(std::move(options)), fence_(CaptureFence::Acquire(options_.filesDir)),
      journal_(options_.filesDir, options_.sessionId, options_.operationId)
{
    const int64_t remaining = options_.expiresAtMs - WallTimeMs();
    if (options_.timeoutMs < 1 || options_.timeoutMs > 10000 || remaining <= 0) {
        throw std::invalid_argument("screen_probe_live_deadline_required");
    }
    deadline_ = std::chrono::steady_clock::now() +
        std::chrono::milliseconds(std::min<int64_t>(options_.timeoutMs, remaining));
    // This O_EXCL + fsync tombstone precedes creation of a capture object. A
    // crash, a new callback ID or a new process never permits this start again.
    journal_.Attempt();
}

bool amita::ScreenStartProbe::Matches(const std::string &sessionId, const std::string &operationId) const
{
    return options_.sessionId == sessionId && options_.operationId == operationId;
}

void amita::ScreenStartProbe::Terminal(const char *state, std::optional<int32_t> code)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (terminal_) { return; }
    terminal_ = true; state_ = state; stateCode_ = code;
    changed_.notify_all();
}

void amita::ScreenStartProbe::Cancel()
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (!terminal_) {
        terminal_ = true;
        state_ = startInvoked_ ? "canceled" : "stopped_before_start";
        // A local cancellation is not a fabricated OS CANCELED callback.
        stateCode_.reset();
    }
    changed_.notify_all();
}

void amita::ScreenStartProbe::CancelAndWait()
{
    Cancel();
    std::unique_lock<std::mutex> lock(mutex_);
    // If libuv has not entered Run, cancellation will prevent its future Start.
    if (running_) { changed_.wait(lock, [this] { return done_; }); }
}

bool amita::ScreenStartProbe::Unreleased() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return done_ && capture_ != nullptr;
}

bool amita::ScreenStartProbe::ResultDurable() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return done_ && durable_;
}

std::string amita::ScreenStartProbe::ResultJson() const
{
    const auto result = Result();
    return "{\"format\":\"amita-phone-screen-start-probe/1\",\"state\":\"" + result.state +
        "\",\"start_code\":" + Code(result.startCode) + ",\"state_code\":" + Code(result.stateCode) +
        ",\"stop_code\":" + Code(result.stopCode) + ",\"release_code\":" + Code(result.releaseCode) + "}";
}

amita::ScreenStartProbeResult amita::ScreenStartProbe::Result() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return {state_, startCode_, stateCode_, stopCode_, releaseCode_};
}

void amita::ScreenStartProbe::OnState(OH_AVScreenCapture *, OH_AVScreenCaptureStateCode state, void *data)
{
    auto *self = static_cast<ScreenStartProbe *>(data);
    if (state == OH_SCREEN_CAPTURE_STATE_STARTED) { self->Terminal("started", static_cast<int32_t>(state)); }
    else if (state == OH_SCREEN_CAPTURE_STATE_CANCELED) { self->Terminal("canceled", static_cast<int32_t>(state)); }
    else { self->Terminal("error", static_cast<int32_t>(state)); }
}

void amita::ScreenStartProbe::OnError(OH_AVScreenCapture *, int32_t error, void *data)
{
    static_cast<ScreenStartProbe *>(data)->Terminal("error", error);
}

int32_t amita::ScreenStartProbe::Configure()
{
    int32_t width = 0, height = 0;
    if (OH_NativeDisplayManager_GetDefaultDisplayWidth(&width) != DISPLAY_MANAGER_OK ||
        OH_NativeDisplayManager_GetDefaultDisplayHeight(&height) != DISPLAY_MANAGER_OK ||
        width <= 0 || height <= 0 || width > 8192 || height > 8192) { return ERR_DISPLAY; }
    capture_ = OH_AVScreenCapture_Create();
    if (!capture_) { return ERR_MEMORY; }
    OH_AVScreenCaptureConfig config {};
    config.captureMode = OH_CAPTURE_HOME_SCREEN;
    config.dataType = OH_ORIGINAL_STREAM;
    config.videoInfo.videoCapInfo.videoFrameWidth = width;
    config.videoInfo.videoCapInfo.videoFrameHeight = height;
    config.videoInfo.videoCapInfo.videoSource = OH_VIDEO_SOURCE_SURFACE_RGBA;
    // Both audio configurations stay zero: the SDK explicitly ignores them.
    // Do not install a data callback or acquire/read either kind of buffer.
    auto code = OH_AVScreenCapture_SetStateCallback(capture_, OnState, this);
    if (code == AV_SCREEN_CAPTURE_ERR_OK) { code = OH_AVScreenCapture_SetErrorCallback(capture_, OnError, this); }
    if (code == AV_SCREEN_CAPTURE_ERR_OK) { code = OH_AVScreenCapture_SetMicrophoneEnabled(capture_, false); }
    if (code == AV_SCREEN_CAPTURE_ERR_OK) { code = OH_AVScreenCapture_Init(capture_, config); }
    if (code != AV_SCREEN_CAPTURE_ERR_OK) { return static_cast<int32_t>(code); }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (terminal_) { return 0; }
        if (std::chrono::steady_clock::now() >= deadline_ || WallTimeMs() >= options_.expiresAtMs) {
            terminal_ = true; state_ = "timeout"; return 0;
        }
        startInvoked_ = true;
    }
    // SetStateCallback above opts into the real system consent dialog. Do not
    // exempt privacy, launch an ability or create a continuous background task.
    return static_cast<int32_t>(OH_AVScreenCapture_StartScreenCapture(capture_));
}

void amita::ScreenStartProbe::Cleanup()
{
    if (!capture_) { return; }
    if (startInvoked_) {
        // Even a pending consent dialog, native error or local cancellation
        // reaches Stop. Release is attempted regardless of Stop's return code.
        stopCode_ = static_cast<int32_t>(OH_AVScreenCapture_StopScreenCapture(capture_));
    }
    releaseCode_ = static_cast<int32_t>(OH_AVScreenCapture_Release(capture_));
    if (*releaseCode_ == AV_SCREEN_CAPTURE_ERR_OK) { capture_ = nullptr; fence_.reset(); }
    else { fence_->MarkUnknown(); } // Retain callback userdata and lock in NAPI owner.
}

void amita::ScreenStartProbe::Run() noexcept
{
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (runCalled_) { return; }
        runCalled_ = true; running_ = true;
    }
    try {
        bool mayStart = false;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            if (!terminal_ && std::chrono::steady_clock::now() >= deadline_) {
                terminal_ = true; state_ = "timeout";
            }
            mayStart = !terminal_;
        }
        if (mayStart) {
            const int32_t code = Configure();
            if (startInvoked_ || code != 0) { startCode_ = code; }
            if (code != 0) { Terminal("error", std::nullopt); }
        }
        {
            std::unique_lock<std::mutex> lock(mutex_);
            if (!changed_.wait_until(lock, deadline_, [this] { return terminal_; })) {
                terminal_ = true; state_ = "timeout";
            }
        }
    } catch (...) {
        startCode_ = ERR_MEMORY;
        Terminal("error", std::nullopt);
    }
    // Cleanup runs on this worker, after Start has returned and outside all
    // platform callbacks. JS scheduling cannot extend the native deadline.
    Cleanup();
    try { journal_.Finish(ResultJson()); durable_ = true; }
    catch (...) { /* Attempted remains; original receipt must reconcile unknown. */ }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!capture_) { fence_.reset(); }
        running_ = false; done_ = true;
    }
    changed_.notify_all();
}
