#include "smoke_core.h"
#include <iostream>

int main(int argc, char** argv) {
    const auto result = argc == 2 ? runFixedCpuDiagnostic(argv[1])
        : DiagnosticResult{false, "expected_preflight_verified_local_config", 0, -1};
    if (!result.ok) {
        std::cerr << "{\"ok\":false,\"reason\":\"" << result.reason << "\"}\n";
        return 1;
    }
    std::cout << "{\"ok\":true,\"backend_requested\":\"cpu\",\"elapsed_ms\":" << result.elapsedMs;
    if (result.peakRssKiB >= 0) std::cout << ",\"peak_rss_kib\":" << result.peakRssKiB;
    std::cout << "}\n";
    return 0;
}
