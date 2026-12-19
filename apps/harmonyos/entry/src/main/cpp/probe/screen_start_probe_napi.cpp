// SPDX-License-Identifier: Apache-2.0
#include "screen_start_probe_napi.hpp"
#include "screen_start_probe.hpp"
#include <cmath>
#include <memory>
#include <mutex>
#include <stdexcept>

namespace {
std::mutex activeMutex;
std::shared_ptr<amita::ScreenStartProbe> active;
bool shuttingDown = false;

napi_value Undefined(napi_env env) { napi_value value = nullptr; napi_get_undefined(env, &value); return value; }
bool ReadString(napi_env env, napi_value object, const char *name, size_t limit, std::string &value)
{
    napi_value property = nullptr;
    size_t length = 0, copied = 0;
    if (napi_get_named_property(env, object, name, &property) != napi_ok ||
        napi_get_value_string_utf8(env, property, nullptr, 0, &length) != napi_ok || length == 0 || length > limit) {
        return false;
    }
    value.resize(length + 1);
    if (napi_get_value_string_utf8(env, property, value.data(), value.size(), &copied) != napi_ok || copied != length) {
        return false;
    }
    value.resize(length);
    return value.find('\0') == std::string::npos;
}
bool ReadNumber(napi_env env, napi_value object, const char *name, double minimum, double maximum, double &value)
{
    napi_value property = nullptr;
    return napi_get_named_property(env, object, name, &property) == napi_ok &&
        napi_get_value_double(env, property, &value) == napi_ok && std::isfinite(value) &&
        value == std::floor(value) && value >= minimum && value <= maximum;
}
bool ReadOptions(napi_env env, napi_value object, amita::ScreenStartProbeOptions &options, bool start)
{
    double timeout = 0, expires = 0;
    if (!ReadString(env, object, "filesDir", 4096, options.filesDir) ||
        !ReadString(env, object, "sessionId", 128, options.sessionId) ||
        !ReadString(env, object, "operationId", 128, options.operationId)) { return false; }
    if (!start) { return true; }
    if (!ReadNumber(env, object, "timeoutMs", 1, 10000, timeout) ||
        !ReadNumber(env, object, "expiresAtMs", 1, 9007199254740991.0, expires)) { return false; }
    options.timeoutMs = static_cast<int32_t>(timeout); options.expiresAtMs = static_cast<int64_t>(expires);
    return true;
}

napi_value NativeResult(napi_env env, const amita::ScreenStartProbeResult &result)
{
    napi_value object = nullptr, text = nullptr;
    if (napi_create_object(env, &object) != napi_ok) { return nullptr; }
    if (napi_create_string_utf8(env, "amita-phone-screen-start-probe/1", NAPI_AUTO_LENGTH, &text) != napi_ok ||
        napi_set_named_property(env, object, "format", text) != napi_ok ||
        napi_create_string_utf8(env, result.state.c_str(), result.state.size(), &text) != napi_ok ||
        napi_set_named_property(env, object, "state", text) != napi_ok) { return nullptr; }
    const std::pair<const char *, std::optional<int32_t>> codes[] = {
        {"start_code", result.startCode}, {"state_code", result.stateCode},
        {"stop_code", result.stopCode}, {"release_code", result.releaseCode}
    };
    for (const auto &code : codes) {
        napi_value value = nullptr;
        const auto status = code.second ? napi_create_int32(env, *code.second, &value) : napi_get_null(env, &value);
        if (status != napi_ok || napi_set_named_property(env, object, code.first, value) != napi_ok) { return nullptr; }
    }
    return object;
}

struct Job {
    napi_deferred deferred = nullptr;
    napi_async_work work = nullptr;
    std::shared_ptr<amita::ScreenStartProbe> session;
};

void Execute(napi_env, void *data) { static_cast<Job *>(data)->session->Run(); }

void Complete(napi_env env, napi_status status, void *data)
{
    std::unique_ptr<Job> job(static_cast<Job *>(data));
    const bool durable = status == napi_ok && job->session->ResultDurable();
    if (env) {
        const napi_value result = durable ? NativeResult(env, job->session->Result()) : nullptr;
        if (result) { napi_resolve_deferred(env, job->deferred, result); }
        else {
            napi_value message = nullptr, error = nullptr;
            napi_create_string_utf8(env, "screen_probe_original_outcome_unknown", NAPI_AUTO_LENGTH, &message);
            napi_create_error(env, nullptr, message, &error);
            napi_reject_deferred(env, job->deferred, error);
        }
        napi_delete_async_work(env, job->work);
    }
    std::lock_guard<std::mutex> lock(activeMutex);
    if (active == job->session && !job->session->Unreleased()) { active.reset(); }
    // An unsuccessful Release retains callback userdata and the shared fence.
}

napi_value Start(napi_env env, napi_callback_info info)
{
    napi_value argument = nullptr; size_t argc = 1;
    napi_get_cb_info(env, info, &argc, &argument, nullptr, nullptr);
    amita::ScreenStartProbeOptions options;
    if (argc != 1 || !ReadOptions(env, argument, options, true)) {
        napi_throw_error(env, "-1001", "screen_probe_options_invalid"); return Undefined(env);
    }
    try {
        std::lock_guard<std::mutex> lock(activeMutex);
        if (shuttingDown || active) { throw std::runtime_error("screen_capture_busy_or_cleanup_unknown"); }
        auto job = std::make_unique<Job>();
        napi_value promise = nullptr, resource = nullptr;
        if (napi_create_promise(env, &job->deferred, &promise) != napi_ok ||
            napi_create_string_utf8(env, "amitaScreenStartProbe", NAPI_AUTO_LENGTH, &resource) != napi_ok) {
            throw std::runtime_error("screen_probe_native_allocation_failed");
        }
        job->session = std::make_shared<amita::ScreenStartProbe>(std::move(options));
        if (napi_create_async_work(env, nullptr, resource, Execute, Complete, job.get(), &job->work) != napi_ok) {
            throw std::runtime_error("screen_probe_original_outcome_unknown");
        }
        active = job->session;
        if (napi_queue_async_work(env, job->work) != napi_ok) {
            active.reset(); napi_delete_async_work(env, job->work);
            throw std::runtime_error("screen_probe_original_outcome_unknown");
        }
        job.release();
        return promise;
    } catch (const std::exception &error) {
        napi_throw_error(env, "-1011", error.what());
    } catch (...) { napi_throw_error(env, "-1009", "screen_probe_native_allocation_failed"); }
    return Undefined(env);
}

napi_value Stop(napi_env env, napi_callback_info info)
{
    napi_value argument = nullptr; size_t argc = 1;
    napi_get_cb_info(env, info, &argc, &argument, nullptr, nullptr);
    std::string session, operation;
    if (argc != 1 || !ReadString(env, argument, "sessionId", 128, session) ||
        !ReadString(env, argument, "operationId", 128, operation)) {
        napi_throw_error(env, "-1001", "screen_probe_original_identity_invalid"); return Undefined(env);
    }
    std::lock_guard<std::mutex> lock(activeMutex);
    if (active && active->Matches(session, operation)) { active->Cancel(); }
    return Undefined(env);
}

napi_value Read(napi_env env, napi_callback_info info)
{
    napi_value argument = nullptr; size_t argc = 1;
    napi_get_cb_info(env, info, &argc, &argument, nullptr, nullptr);
    amita::ScreenStartProbeOptions options;
    if (argc != 1 || !ReadOptions(env, argument, options, false)) {
        napi_throw_error(env, "-1001", "screen_probe_options_invalid"); return Undefined(env);
    }
    try {
        const amita::ProbeJournal journal(options.filesDir, options.sessionId, options.operationId);
        const std::string result = journal.Read();
        napi_value text = nullptr;
        napi_create_string_utf8(env, result.c_str(), result.size(), &text);
        return text;
    } catch (const std::exception &error) { napi_throw_error(env, "-1011", error.what()); }
    catch (...) { napi_throw_error(env, "-1009", "screen_probe_original_outcome_unknown"); }
    return Undefined(env);
}

void Cleanup(void *)
{
    std::shared_ptr<amita::ScreenStartProbe> original;
    { std::lock_guard<std::mutex> lock(activeMutex); shuttingDown = true; original = active; }
    if (original) { original->CancelAndWait(); }
}
} // namespace

napi_value RegisterScreenStartProbe(napi_env env, napi_value exports)
{
    napi_property_descriptor methods[] = {
        {"startProbe", nullptr, Start, nullptr, nullptr, nullptr, napi_default, nullptr},
        {"stopProbe", nullptr, Stop, nullptr, nullptr, nullptr, napi_default, nullptr},
        {"readProbe", nullptr, Read, nullptr, nullptr, nullptr, napi_default, nullptr}
    };
    napi_define_properties(env, exports, 3, methods);
    napi_add_env_cleanup_hook(env, Cleanup, nullptr);
    return exports;
}
