#include <chrono>
#include <iostream>
#include <memory>
#include <ostream>
#include <streambuf>
#include <string>
#include <sys/resource.h>

#include <llm/llm.hpp>

namespace {
class BoundedOutput final : public std::streambuf {
public:
    std::string value;
protected:
    int_type overflow(int_type ch) override {
        if (traits_type::eq_int_type(ch, traits_type::eof())) {
            return traits_type::not_eof(ch);
        }
        if (value.size() >= 256) return traits_type::eof();
        value.push_back(traits_type::to_char_type(ch));
        return ch;
    }
};

bool expected(const std::string& text) {
    const auto start = text.find_first_not_of(" \t\r\n");
    const auto end = text.find_last_not_of(" \t\r\n");
    return start != std::string::npos && text.compare(start, end - start + 1, "ORANGE") == 0;
}

int fail(const char* reason) {
    std::cerr << "{\"ok\":false,\"reason\":\"" << reason << "\"}\n";
    return 1;
}
}

int main(int argc, char** argv) {
    if (argc != 2) return fail("expected_preflight_verified_local_config");
    using MNN::Transformer::Llm;
    try {
        const auto before = std::chrono::steady_clock::now();
        std::unique_ptr<Llm, decltype(&Llm::destroy)> model(Llm::createLLM(argv[1]), &Llm::destroy);
        if (!model || !model->set_config(R"({"backend_type":"cpu","thread_num":2})") || !model->load()) {
            return fail("cpu_model_load_failed");
        }
        BoundedOutput buffer;
        std::ostream out(&buffer);
        model->response(std::string("Reply with exactly this uppercase word: ORANGE"),
                        &out, nullptr, 12);
        if (!out || !expected(buffer.value)) return fail("unexpected_fixed_prompt_output");
        const auto millis = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now() - before).count();
        rusage usage{};
        const bool has_memory = getrusage(RUSAGE_SELF, &usage) == 0;
        std::cout << "{\"ok\":true,\"backend_requested\":\"cpu\",\"elapsed_ms\":" << millis;
        if (has_memory) std::cout << ",\"peak_rss_kib\":" << usage.ru_maxrss;
        std::cout << "}\n";
    } catch (...) {
        return fail("native_runtime_failed");
    }
    return 0;
}
