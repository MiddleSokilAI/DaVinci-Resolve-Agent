// Fixed GUI-thread shim. Qt is loaded only inside the existing target process.
#include "BootstrapProtocol.h"
namespace {
#pragma data_seg(".ragent")
NativeRequest request = {1,0,0,0,0,0,0,0};
volatile LONG state = 0, dispatched = 0, blocked = 0;
#pragma data_seg()
#pragma comment(linker, "/SECTION:.ragent,RWS")
LONG runWorker() {
    if (!nativeIdentity(request)) return -Identity;
    HMODULE self = nullptr;
    if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                           GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           reinterpret_cast<LPCWSTR>(&runWorker), &self)) return -NativeFault;
    WCHAR path[32768];
    DWORD length = GetModuleFileNameW(self, path, 32768);
    if (!length || length >= 32768) return -NativeFault;
    while (length && path[length-1] != L'\\' && path[length-1] != L'/') --length;
    const WCHAR name[] = L"ResolveQtWorker.dll";
    if (!length || length + sizeof(name)/sizeof(WCHAR) > 32768) return -NativeFault;
    for (unsigned i=0; i<sizeof(name)/sizeof(WCHAR); ++i) path[length+i]=name[i];
    if (!GetModuleHandleW(L"Qt5Core.dll") || !GetModuleHandleW(L"Qt5Widgets.dll")) return -QtUnavailable;
    HMODULE worker=LoadLibraryExW(path,nullptr,LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!worker) return -QtUnavailable;
    using Source = const char* (*)();
    using Invoke = LONG (*)(const NativeRequest*,DWORD,NativeResult*);
    auto source=reinterpret_cast<Source>(GetProcAddress(worker,"ResolveAgentWorkerSourceSha"));
    auto invoke=reinterpret_cast<Invoke>(GetProcAddress(worker,"ResolveAgentInvokeQtMarker"));
    LONG code=-NativeFault;
    if (source && invoke && lstrcmpA(source(),RESOLVE_AGENT_SOURCE_SHA)==0) {
        NativeResult result{};
        code=invoke(&request,sizeof(request),&result);
        InterlockedExchange(&dispatched,result.dispatched);
        InterlockedExchange(&blocked,result.blocked);
    }
    // A failed CBT unhook is already inactive/pass-through. Keep its callback
    // module mapped until process exit rather than freeing a live address.
    if (code != -FocusGuardCleanup) FreeLibrary(worker);
    return code;
}
}
extern "C" __declspec(dllexport) const char* ResolveAgentSourceSha() { return RESOLVE_AGENT_SOURCE_SHA; }
extern "C" __declspec(dllexport) BOOL ResolveAgentPrepare(
    ULONGLONG window,DWORD pid,ULONGLONG ticks,ULONGLONG foreground,ULONGLONG ticket) {
    if (!window || !pid || !ticks || !foreground || !ticket ||
        InterlockedCompareExchange(&state,4,0)!=0) return FALSE;
    DWORD owner=0;
    DWORD thread=GetWindowThreadProcessId(reinterpret_cast<HWND>(window),&owner);
    request=NativeRequest{1,pid,thread,0,window,ticks,foreground,ticket};
    dispatched=0; blocked=0;
    if (!thread || owner!=pid || !nativeIdentity(request)) {state=0;return FALSE;}
    InterlockedExchange(&state,Prepared);return TRUE;
}
extern "C" __declspec(dllexport) LONG ResolveAgentStatus(ULONGLONG ticket,LONG* didDispatch,LONG* didBlock) {
    if (!ticket || ticket!=request.nonce || !didDispatch || !didBlock) return -Identity;
    *didDispatch=InterlockedCompareExchange(&dispatched,0,0);
    *didBlock=InterlockedCompareExchange(&blocked,0,0);
    return InterlockedCompareExchange(&state,0,0);
}
extern "C" __declspec(dllexport) BOOL ResolveAgentRelease(ULONGLONG ticket) {
    if (!ticket || ticket!=request.nonce || state==Running) return FALSE;
    InterlockedExchange(&state,0);return TRUE;
}
extern "C" __declspec(dllexport) LRESULT CALLBACK ResolveAgentBootstrapHook(int code,WPARAM wp,LPARAM lp) {
    if (code>=0 && lp && InterlockedCompareExchange(&state,Prepared,Prepared)==Prepared &&
        GetCurrentProcessId()==request.process && GetCurrentThreadId()==request.thread) {
        const CWPSTRUCT* call=reinterpret_cast<const CWPSTRUCT*>(lp);
        if (call->message==RegisterWindowMessageW(L"ResolveAgent.FixedQtBootstrap.v1") &&
            reinterpret_cast<ULONGLONG>(call->hwnd)==request.window && call->wParam==request.nonce &&
            call->lParam==static_cast<LPARAM>(~request.nonce) &&
            InterlockedCompareExchange(&state,Running,Prepared)==Prepared) {
            LONG result=-NativeFault;
            try {result=runWorker();} catch (...) {result=-NativeFault;}
            InterlockedExchange(&state,result);
        }
    }
    return CallNextHookEx(nullptr,code,wp,lp);
}
