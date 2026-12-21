#pragma once
#include <cstdint>
#include <string>

struct DiagnosticResult {
    bool ok;
    const char* reason;
    std::int64_t elapsedMs;
    std::int64_t peakRssKiB;  // Whole-process high-water mark, not incremental inference memory.
};
DiagnosticResult runFixedCpuDiagnostic(const std::string& config) noexcept;
