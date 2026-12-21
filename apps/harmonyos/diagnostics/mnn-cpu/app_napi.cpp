#include <atomic>
#include <memory>
#include <new>
#include <string>
#include <string_view>
#include <cstring>
#include <array>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <rawfile/raw_file_manager.h>
#include <rawfile/raw_file.h>
#include <napi/native_api.h>
#include "smoke_core.h"

namespace {
std::atomic_bool busy{false};

struct Job {
    napi_async_work work = nullptr;
    napi_deferred deferred = nullptr;
    std::string root;
    napi_env env = nullptr;
    napi_ref resourcesRef = nullptr;
    NativeResourceManager* resources = nullptr;
    ~Job() {
        if (resources) OH_ResourceManager_ReleaseNativeResourceManager(resources);
        if (resourcesRef) napi_delete_reference(env, resourcesRef);
    }
    DiagnosticResult result{false, "not_run", 0, -1};
};

void Execute(napi_env, void* data) {
    auto* j = static_cast<Job*>(data);
    try {
        std::string unique = j->root + "/amita-mnn-fixture.XXXXXX";
        if (!mkdtemp(unique.data())) { j->result.reason = "fixture_directory_unavailable"; return; }
        struct Scratch {
            const std::string& name;
            ~Scratch() { std::error_code ignored; std::filesystem::remove_all(name, ignored); }
        } scratch{unique};
        constexpr const char* names[] = {
            "config.json", "llm_config.json", "llm.mnn", "llm.mnn.weight", "tokenizer.mtok"
        };
        std::array<char, 65536> buffer{};
        long total = 0;
        for (auto name : names) {
            const auto rawName = std::string("mnn-fixture/") + name;
            std::unique_ptr<RawFile, decltype(&OH_ResourceManager_CloseRawFile)> file(
                OH_ResourceManager_OpenRawFile(j->resources, rawName.c_str()),
                &OH_ResourceManager_CloseRawFile);
            long remaining = file ? OH_ResourceManager_GetRawFileSize(file.get()) : -1;
            if (remaining <= 0 || remaining > 300000000L - total) {
                j->result.reason = "bundled_fixture_unavailable"; return;
            }
            total += remaining;
            std::ofstream output(unique + "/" + name, std::ios::binary | std::ios::out);
            while (remaining > 0 && output) {
                const auto want = static_cast<size_t>(remaining < 65536 ? remaining : 65536);
                int got = OH_ResourceManager_ReadRawFile(file.get(), buffer.data(), want);
                if (got <= 0 || static_cast<size_t>(got) > want) break;
                output.write(buffer.data(), got);
                remaining -= got;
            }
            output.close();
            if (remaining != 0 || !output) { j->result.reason = "fixture_stage_failed"; return; }
        }
        j->result = runFixedCpuDiagnostic(unique + "/config.json");
    } catch (...) {
        j->result.reason = "fixture_stage_failed";
    }
}

void Complete(napi_env env, napi_status status, void* data) {
    std::unique_ptr<Job> j(static_cast<Job*>(data));
    const auto r = status == napi_ok ? j->result : DiagnosticResult{false, "not_completed", 0, -1};
    napi_value value = nullptr, ok = nullptr, reason = nullptr, elapsed = nullptr, peak = nullptr;
    if (napi_create_object(env, &value) == napi_ok &&
        napi_get_boolean(env, r.ok, &ok) == napi_ok &&
        napi_create_string_utf8(env, r.reason, NAPI_AUTO_LENGTH, &reason) == napi_ok &&
        napi_create_int64(env, r.elapsedMs, &elapsed) == napi_ok &&
        napi_create_int64(env, r.peakRssKiB, &peak) == napi_ok &&
        napi_set_named_property(env, value, "ok", ok) == napi_ok &&
        napi_set_named_property(env, value, "reason", reason) == napi_ok &&
        napi_set_named_property(env, value, "elapsedMs", elapsed) == napi_ok &&
        napi_set_named_property(env, value, "processPeakRssKiB", peak) == napi_ok) {
        napi_resolve_deferred(env, j->deferred, value);
    } else {
        napi_value undefined = nullptr;
        if (napi_get_undefined(env, &undefined) == napi_ok)
            napi_reject_deferred(env, j->deferred, undefined);
    }
    napi_delete_async_work(env, j->work);
    busy.store(false);
}

napi_value Fail(napi_env env, const char* message) {
    napi_throw_error(env, nullptr, message);
    return nullptr;
}

// Internal app glue only: the signed app provides its own sandbox and resource manager.
napi_value Start(napi_env env, napi_callback_info info) {
    size_t count = 3, length = 0, copied = 0;
    napi_value args[3]{}, promise = nullptr, name = nullptr;
    if (napi_get_cb_info(env, info, &count, args, nullptr, nullptr) != napi_ok ||
        count != 2 || napi_get_value_string_utf8(env, args[0], nullptr, 0, &length) != napi_ok ||
        length < 2 || length > 512) return Fail(env, "invalid_fixture_root");
    char root[513]{};
    if (napi_get_value_string_utf8(env, args[0], root, sizeof(root), &copied) != napi_ok ||
        copied != length || root[0] != '/' || std::strlen(root) != length) {
        return Fail(env, "invalid_fixture_root");
    }
    const std::string_view directory(root, length);
    if (directory.find("/../") != std::string::npos || directory.find("/./") != std::string::npos ||
        directory.back() == '/' || directory.substr(length - 2) == "/." ||
        (length >= 3 && directory.substr(length - 3) == "/..")) {
        return Fail(env, "invalid_fixture_root");
    }
    if (busy.exchange(true)) return Fail(env, "diagnostic_already_running");
    auto job = std::unique_ptr<Job>(new (std::nothrow) Job());
    if (!job) {
        busy.store(false);
        return Fail(env, "scheduler_unavailable");
    }
    try {
        job->root.assign(directory);
    } catch (...) {
        busy.store(false);
        return Fail(env, "scheduler_unavailable");
    }
    job->env = env;
    if (napi_create_reference(env, args[1], 1, &job->resourcesRef) != napi_ok) {
        busy.store(false);
        return Fail(env, "resource_manager_unavailable");
    }
    job->resources = OH_ResourceManager_InitNativeResourceManager(env, args[1]);
    if (!job->resources) {
        busy.store(false);
        return Fail(env, "resource_manager_unavailable");
    }
    if (napi_create_string_utf8(env, "amitaOfflineDiagnostic", NAPI_AUTO_LENGTH, &name) != napi_ok ||
        napi_create_async_work(env, nullptr, name, Execute, Complete, job.get(), &job->work) != napi_ok) {
        busy.store(false);
        return Fail(env, "scheduler_unavailable");
    }
    if (napi_create_promise(env, &job->deferred, &promise) != napi_ok) {
        napi_delete_async_work(env, job->work);
        busy.store(false);
        return Fail(env, "scheduler_unavailable");
    }
    if (napi_queue_async_work(env, job->work) != napi_ok) {
        napi_value undefined = nullptr;
        if (napi_get_undefined(env, &undefined) == napi_ok)
            napi_reject_deferred(env, job->deferred, undefined);
        napi_delete_async_work(env, job->work);
        busy.store(false);
        return promise;
    }
    job.release();
    return promise;
}

napi_value Init(napi_env env, napi_value exports) {
    napi_property_descriptor prop{"runBundledFixture", nullptr, Start, nullptr, nullptr,
                                  nullptr, napi_default, nullptr};
    return napi_define_properties(env, exports, 1, &prop) == napi_ok ? exports : nullptr;
}
napi_module module{1, 0, nullptr, Init, "amita_mnn_diag", nullptr, {0}};
}

extern "C" __attribute__((constructor)) void RegisterOfflineDiagnostic() {
    napi_module_register(&module);
}
