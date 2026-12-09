// SPDX-License-Identifier: Apache-2.0
#pragma once

#include "capture_fence.hpp"
#include <multimedia/player_framework/native_avscreen_capture.h>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <memory>
#include <mutex>
#include <optional>
#include <string>

namespace amita {
struct ScreenStartProbeOptions {
    std::string filesDir;
    std::string sessionId;
    std::string operationId;
    int32_t timeoutMs = 10000;
    int64_t expiresAtMs = 0;
};

struct ScreenStartProbeResult {
    std::string state;
    std::optional<int32_t> startCode;
    std::optional<int32_t> stateCode;
    std::optional<int32_t> stopCode;
    std::optional<int32_t> releaseCode;
};

// No data callback, buffer acquisition, mapping, audio or output sink exists in
// this diagnostic. Only the system's state/error callbacks determine its result.
class ScreenStartProbe {
public:
    explicit ScreenStartProbe(ScreenStartProbeOptions options);
    void Run() noexcept;
    void Cancel();
    void CancelAndWait();
    bool Matches(const std::string &sessionId, const std::string &operationId) const;
    bool Unreleased() const;
    bool ResultDurable() const;
    ScreenStartProbeResult Result() const;
    std::string ResultJson() const;
private:
    static void OnState(OH_AVScreenCapture *, OH_AVScreenCaptureStateCode state, void *data);
    static void OnError(OH_AVScreenCapture *, int32_t error, void *data);
    void Terminal(const char *state, std::optional<int32_t> code);
    int32_t Configure();
    void Cleanup();
    ScreenStartProbeOptions options_;
    std::unique_ptr<CaptureFence> fence_;
    ProbeJournal journal_;
    OH_AVScreenCapture *capture_ = nullptr;
    std::chrono::steady_clock::time_point deadline_;
    mutable std::mutex mutex_;
    std::condition_variable changed_;
    bool terminal_ = false;
    bool startInvoked_ = false;
    bool running_ = false;
    bool done_ = false;
    bool durable_ = false;
    bool runCalled_ = false;
    std::string state_ = "timeout";
    std::optional<int32_t> startCode_;
    std::optional<int32_t> stateCode_;
    std::optional<int32_t> stopCode_;
    std::optional<int32_t> releaseCode_;
};
} // namespace amita
