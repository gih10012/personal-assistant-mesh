// SPDX-License-Identifier: Apache-2.0
#include "capture_fence.hpp"

#include <cerrno>
#include <fcntl.h>
#include <stdexcept>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {
constexpr const char *UNKNOWN = ".amita-screen-capture-cleanup-unknown-v1";
struct Descriptor {
    int fd = -1;
    explicit Descriptor(int value) : fd(value) {}
    ~Descriptor() { if (fd >= 0) { close(fd); } }
    int Take() { const int result = fd; fd = -1; return result; }
};

[[noreturn]] void Fail(const char *code) { throw std::runtime_error(code); }

int OpenDirectory(const std::string &path)
{
    if (path.empty() || path[0] != '/' || path.size() > 4096 || path.find('\0') != std::string::npos) {
        Fail("screen_capture_storage_invalid");
    }
    const int fd = open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) { Fail("screen_capture_storage_unavailable"); }
    return fd;
}

int ChildDirectory(int parent, const std::string &name)
{
    if (mkdirat(parent, name.c_str(), 0700) != 0 && errno != EEXIST) { Fail("screen_probe_journal_unavailable"); }
    Descriptor directory(openat(parent, name.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC));
    if (directory.fd < 0 || fsync(parent) != 0) { Fail("screen_probe_journal_unavailable"); }
    return directory.Take();
}

bool ValidId(const std::string &value)
{
    if (value.empty() || value.size() > 128 || value == "." || value == "..") { return false; }
    for (const unsigned char c : value) {
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
            c == '-' || c == '_' || c == '.' || c == ':')) { return false; }
    }
    return true;
}

void WriteAll(int fd, const std::string &contents)
{
    size_t offset = 0;
    while (offset < contents.size()) {
        const ssize_t count = write(fd, contents.data() + offset, contents.size() - offset);
        if (count < 0 && errno == EINTR) { continue; }
        if (count <= 0) { Fail("screen_probe_journal_unavailable"); }
        offset += static_cast<size_t>(count);
    }
    if (fsync(fd) != 0) { Fail("screen_probe_journal_unavailable"); }
}
} // namespace

std::unique_ptr<amita::CaptureFence> amita::CaptureFence::Acquire(const std::string &filesDir)
{
    Descriptor directory(OpenDirectory(filesDir));
    Descriptor lock(openat(directory.fd, ".amita-screen-capture-v1.lock",
        O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, 0600));
    struct stat info {};
    if (lock.fd < 0 || fstat(lock.fd, &info) != 0 || !S_ISREG(info.st_mode) || info.st_nlink != 1) {
        Fail("screen_capture_lock_unavailable");
    }
    if (flock(lock.fd, LOCK_EX | LOCK_NB) != 0) {
        Fail(errno == EWOULDBLOCK ? "screen_capture_busy" : "screen_capture_lock_unavailable");
    }
    if (fstatat(directory.fd, UNKNOWN, &info, AT_SYMLINK_NOFOLLOW) == 0 || errno != ENOENT) {
        Fail("screen_capture_original_cleanup_unknown");
    }
    auto result = std::unique_ptr<CaptureFence>(new CaptureFence(directory.fd, lock.fd));
    directory.Take(); lock.Take();
    return result;
}

amita::CaptureFence::~CaptureFence()
{
    if (descriptor_ >= 0) { close(descriptor_); }
    if (directory_ >= 0) { close(directory_); }
}

void amita::CaptureFence::MarkUnknown() noexcept
{
    Descriptor marker(openat(directory_, UNKNOWN, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600));
    if (marker.fd >= 0) { fsync(marker.fd); }
    fsync(directory_);
    // The live owner also retains this fence and callback userdata. If storage
    // itself fails, the in-process lock still prevents claiming clean release.
}

amita::ProbeJournal::ProbeJournal(const std::string &filesDir, const std::string &sessionId,
    const std::string &operationId) : operation_(operationId)
{
    if (!ValidId(sessionId) || !ValidId(operationId)) { Fail("screen_probe_original_identity_invalid"); }
    Descriptor root(OpenDirectory(filesDir));
    Descriptor probes(ChildDirectory(root.fd, ".amita-screen-start-probe-v1"));
    directory_ = ChildDirectory(probes.fd, sessionId);
}

amita::ProbeJournal::~ProbeJournal() { if (directory_ >= 0) { close(directory_); } }

void amita::ProbeJournal::Attempt()
{
    const std::string name = operation_ + ".attempted";
    Descriptor attempt(openat(directory_, name.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600));
    if (attempt.fd < 0) {
        Fail(errno == EEXIST ? "screen_probe_original_already_attempted" : "screen_probe_attempt_persistence_failed");
    }
    WriteAll(attempt.fd, "amita-phone-screen-start-probe/1\n");
    if (fsync(directory_) != 0) { Fail("screen_probe_attempt_persistence_failed"); }
}

void amita::ProbeJournal::Finish(const std::string &result)
{
    const std::string name = operation_ + ".result.json";
    const std::string temporary = operation_ + ".result.pending";
    Descriptor output(openat(directory_, temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600));
    if (output.fd < 0) { Fail("screen_probe_result_persistence_failed"); }
    WriteAll(output.fd, result);
    if (renameat(directory_, temporary.c_str(), directory_, name.c_str()) != 0 || fsync(directory_) != 0) {
        Fail("screen_probe_result_persistence_failed");
    }
}

std::string amita::ProbeJournal::Read() const
{
    const std::string name = operation_ + ".result.json";
    Descriptor input(openat(directory_, name.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK));
    struct stat info {};
    if (input.fd < 0) { Fail("screen_probe_original_outcome_unknown"); }
    if (fstat(input.fd, &info) != 0 || !S_ISREG(info.st_mode) || info.st_size <= 0 || info.st_size > 1024) {
        Fail("screen_probe_original_result_invalid");
    }
    std::string contents;
    char buffer[1025];
    while (contents.size() <= 1024) {
        const ssize_t count = read(input.fd, buffer, sizeof(buffer));
        if (count < 0 && errno == EINTR) { continue; }
        if (count < 0) { Fail("screen_probe_original_outcome_unknown"); }
        if (count == 0) { return contents; }
        contents.append(buffer, static_cast<size_t>(count));
    }
    Fail("screen_probe_original_result_invalid");
}
