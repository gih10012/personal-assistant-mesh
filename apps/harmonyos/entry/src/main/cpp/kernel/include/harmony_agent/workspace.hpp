#pragma once

#include <cstddef>
#include <string>
#include <string_view>

namespace harmony_agent {

inline constexpr std::size_t workspace_file_limit = 16 * 1024 * 1024;

std::string read_workspace_file(const std::string &root, std::string_view path,
                                std::size_t max_bytes = workspace_file_limit);
void write_workspace_file(const std::string &root, std::string_view path, std::string_view contents);
int try_workspace_work_lock(const std::string &files_dir);
std::string read_workspace_work_journal(const std::string &files_dir, bool scheduled);
void write_workspace_work_journal(const std::string &files_dir, bool scheduled, std::string_view contents);

}
