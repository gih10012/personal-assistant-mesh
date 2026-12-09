// SPDX-License-Identifier: Apache-2.0
#pragma once

#include <memory>
#include <string>

namespace amita {

// Shared by ordinary foreground capture and the diagnostic, including separate
// app processes. Never unlink the lock inode or clear an unknown-cleanup marker.
class CaptureFence {
public:
    static std::unique_ptr<CaptureFence> Acquire(const std::string &filesDir);
    ~CaptureFence();
    void MarkUnknown() noexcept;
    CaptureFence(const CaptureFence &) = delete;
    CaptureFence &operator=(const CaptureFence &) = delete;
private:
    CaptureFence(int directory, int descriptor) : directory_(directory), descriptor_(descriptor) {}
    int directory_ = -1;
    int descriptor_ = -1;
};

// The durable key is the original GUI session plus operation; changing callback
// window IDs cannot rearm it. Attempted-only means unknown, never permission to retry.
class ProbeJournal {
public:
    ProbeJournal(const std::string &filesDir, const std::string &sessionId, const std::string &operationId);
    ~ProbeJournal();
    void Attempt();
    void Finish(const std::string &result);
    std::string Read() const;
    ProbeJournal(const ProbeJournal &) = delete;
    ProbeJournal &operator=(const ProbeJournal &) = delete;
private:
    int directory_ = -1;
    std::string operation_;
};

} // namespace amita
