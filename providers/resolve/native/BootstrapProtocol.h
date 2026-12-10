#pragma once
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#ifndef RESOLVE_AGENT_SOURCE_SHA
#define RESOLVE_AGENT_SOURCE_SHA "development"
#endif
constexpr int Prepared = 1, Running = 2, Completed = 3;
enum Failure { Identity = 10, QtUnavailable, Modal, MenuUnavailable, Ambiguous,
               MenuLimit, UnexpectedUi, ForegroundChanged, FocusGuard, NativeFault,
               FocusGuardCleanup };
struct NativeRequest {
    DWORD schema, process, thread, reserved;
    ULONGLONG window, creation, foreground, nonce;
};
struct NativeResult {
    LONG ready, blocked;
    ULONGLONG menuWindow;
    LONG x, y;
};
static_assert(sizeof(NativeResult) == 24, "Fixed x64 selection ABI");
static_assert(sizeof(NativeRequest) == 48, "Fixed x64 request ABI");
inline bool nativeIdentity(const NativeRequest& request) {
    DWORD owner = 0;
    if (GetWindowThreadProcessId(reinterpret_cast<HWND>(request.window), &owner)
        != request.thread || owner != request.process) return false;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, owner);
    if (!process) return false;
    FILETIME born{}, exit{}, kernel{}, user{};
    bool ok = GetProcessTimes(process, &born, &exit, &kernel, &user) != FALSE;
    CloseHandle(process);
    ULARGE_INTEGER value; value.LowPart = born.dwLowDateTime;
    value.HighPart = born.dwHighDateTime;
    return ok && value.QuadPart + 504911232000000000ULL == request.creation;
}
