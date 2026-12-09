// Fixed GUI-thread bootstrap. No source evaluation, project API, input injection,
// popup display, foreground activation, or arbitrary QObject/method selectors.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <QtCore/QCoreApplication>
#include <QtCore/QPointer>
#include <QtWidgets/QApplication>
#include <QtWidgets/QMenu>
#include <QtWidgets/QMenuBar>
#include <QtWidgets/QWidget>

#ifndef RESOLVE_AGENT_SOURCE_SHA
#define RESOLVE_AGENT_SOURCE_SHA "development"
#endif

namespace {
constexpr ULONGLONG NetEpoch = 504911232000000000ULL;
constexpr int Prepared = 1, Running = 2, Completed = 3;
enum Failure { Identity = 10, QtUnavailable, Modal, MenuUnavailable, Ambiguous,
               MenuLimit, UnexpectedUi, ForegroundChanged, FocusGuard, NativeFault };

// Shared only between mappings of this exact DLL. A nonce and the original
// process creation time bind the single request; no script text/path is accepted.
#pragma data_seg(".ragent")
volatile LONG sharedSchema = 0x52414731;
volatile LONG state = 0;
volatile LONG dispatched = 0;
volatile LONG blocked = 0;
DWORD processId = 0, threadId = 0;
ULONGLONG windowId = 0, creationTicks = 0, foregroundId = 0, nonce = 0;
#pragma data_seg()
#pragma comment(linker, "/SECTION:.ragent,RWS")

bool identity() {
    DWORD owner = 0;
    HWND window = reinterpret_cast<HWND>(windowId);
    if (GetWindowThreadProcessId(window, &owner) != threadId || owner != processId)
        return false;
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, owner);
    if (!process) return false;
    FILETIME born{}, exit{}, kernel{}, user{};
    bool ok = GetProcessTimes(process, &born, &exit, &kernel, &user) != FALSE;
    CloseHandle(process);
    ULARGE_INTEGER value; value.LowPart = born.dwLowDateTime;
    value.HighPart = born.dwHighDateTime;
    return ok && value.QuadPart + NetEpoch == creationTicks;
}

LRESULT CALLBACK inhibitActivation(int code, WPARAM wp, LPARAM lp) {
    // This hook exists only inside the synchronous fixed Qt call on its GUI
    // thread. It neither hooks nor consumes mouse/keyboard messages. Other apps
    // remain unaffected; there is no foreground correction or global lock.
    if (code == HCBT_ACTIVATE || code == HCBT_SETFOCUS) {
        InterlockedIncrement(&blocked);
        return 1;
    }
    return CallNextHookEx(nullptr, code, wp, lp);
}

class ActivationScope {
    HHOOK hook;
public:
    ActivationScope() : hook(SetWindowsHookExW(WH_CBT, inhibitActivation, nullptr,
                                               GetCurrentThreadId())) {
        if (!hook) throw FocusGuard;
    }
    ~ActivationScope() { if (hook) UnhookWindowsHookEx(hook); }
    ActivationScope(const ActivationScope&) = delete;
    ActivationScope& operator=(const ActivationScope&) = delete;
};

void unchanged() {
    if (!identity()) throw Identity;
    if (reinterpret_cast<ULONGLONG>(GetForegroundWindow()) != foregroundId)
        throw ForegroundChanged;
    if (QApplication::activeModalWidget() || QApplication::activePopupWidget())
        throw UnexpectedUi;
}

QString label(QAction* action) {
    QString value = action->text();
    int tab = value.indexOf(QLatin1Char('\t'));
    if (tab >= 0) value.truncate(tab);
    return value.remove(QLatin1Char('&')).trimmed();
}

QAction* select(const QList<QAction*>& actions, const QString& first,
                const QString& second = QString(), bool optional = false) {
    if (actions.size() > 1024) throw MenuLimit;
    QAction* selected = nullptr;
    for (QAction* action : actions) {
        const QString name = label(action);
        if (name != first && (second.isEmpty() || name != second)) continue;
        if (selected) throw Ambiguous;
        selected = action;
    }
    if (!selected) { if (optional) return nullptr; throw MenuUnavailable; }
    if (!selected->isEnabled() || !selected->isVisible()) throw MenuUnavailable;
    return selected;
}

QMenu* populate(QAction* action) {
    QPointer<QMenu> menu = action->menu();
    if (!menu || menu->isVisible()) throw UnexpectedUi;
    unchanged();
    // Populate lazy scripts without QMenu::popup/exec, UIA Expand, setActiveAction
    // or any show/focus operation. This is the fixed standard QMenu signal.
    if (!QMetaObject::invokeMethod(menu.data(), "aboutToShow", Qt::DirectConnection))
        throw MenuUnavailable;
    if (!menu || menu->isVisible()) throw UnexpectedUi;
    unchanged();
    return menu.data();
}

void invokeMarker() {
    // Delay-loaded Qt is touched only in the already-running target process.
    if (!GetModuleHandleW(L"Qt5Core.dll") || !GetModuleHandleW(L"Qt5Widgets.dll"))
        throw QtUnavailable;
    if (QString::fromLatin1(qVersion()) != QStringLiteral("5.15.2"))
        throw QtUnavailable;
    auto* application = qobject_cast<QApplication*>(QCoreApplication::instance());
    if (!application) throw QtUnavailable;
    if (QApplication::activeModalWidget() || QApplication::activePopupWidget())
        throw Modal;
    QWidget* main = QWidget::find(static_cast<WId>(windowId));
    if (!main || !main->windowTitle().startsWith(QStringLiteral("DaVinci Resolve - ")))
        throw Identity;
    const auto bars = main->findChildren<QMenuBar*>();
    if (bars.size() != 1) throw Ambiguous;
    ActivationScope activation;
    unchanged();
    QMenu* workspace = populate(select(bars.first()->actions(), QStringLiteral("Workspace")));
    QMenu* scripts = populate(select(workspace->actions(), QStringLiteral("Scripts")));
    if (QAction* utility = select(scripts->actions(), QStringLiteral("Utility"), QString(), true))
        scripts = populate(utility);
    QPointer<QAction> script = select(scripts->actions(), QStringLiteral("Resolve Agent Marker"),
                                      QStringLiteral("Resolve Agent Marker.lua"));
    if (script->menu() || script->isSeparator()) throw MenuUnavailable;
    unchanged();
    // The owner records uncertainty before sending the message. This local flag
    // additionally distinguishes a positively observed pre-dispatch refusal.
    InterlockedExchange(&dispatched, 1);
    script->trigger();
    unchanged();
}
}

extern "C" __declspec(dllexport) const char* ResolveAgentSourceSha() {
    return RESOLVE_AGENT_SOURCE_SHA;
}

extern "C" __declspec(dllexport) BOOL ResolveAgentPrepare(
    ULONGLONG window, DWORD pid, ULONGLONG ticks, ULONGLONG foreground, ULONGLONG ticket) {
    if (!window || !pid || !ticks || !foreground || !ticket ||
        InterlockedCompareExchange(&state, 4, 0) != 0) return FALSE;
    windowId = window; processId = pid; creationTicks = ticks;
    foregroundId = foreground; nonce = ticket;
    DWORD owner = 0;
    threadId = GetWindowThreadProcessId(reinterpret_cast<HWND>(window), &owner);
    dispatched = 0; blocked = 0;
    if (!threadId || owner != pid || !identity()) { state = 0; return FALSE; }
    InterlockedExchange(&state, Prepared);
    return TRUE;
}

extern "C" __declspec(dllexport) LONG ResolveAgentStatus(
    ULONGLONG ticket, LONG* didDispatch, LONG* didBlock) {
    if (!ticket || ticket != nonce || !didDispatch || !didBlock) return -Identity;
    *didDispatch = InterlockedCompareExchange(&dispatched, 0, 0);
    *didBlock = InterlockedCompareExchange(&blocked, 0, 0);
    return InterlockedCompareExchange(&state, 0, 0);
}

extern "C" __declspec(dllexport) BOOL ResolveAgentRelease(ULONGLONG ticket) {
    if (!ticket || ticket != nonce || state == Running) return FALSE;
    InterlockedExchange(&state, 0);
    return TRUE;
}

extern "C" __declspec(dllexport) LRESULT CALLBACK ResolveAgentBootstrapHook(
    int code, WPARAM wp, LPARAM lp) {
    if (code >= 0 && lp && GetCurrentProcessId() == processId &&
        GetCurrentThreadId() == threadId) {
        const CWPSTRUCT* call = reinterpret_cast<const CWPSTRUCT*>(lp);
        if (call->message == RegisterWindowMessageW(L"ResolveAgent.FixedQtBootstrap.v1") &&
            reinterpret_cast<ULONGLONG>(call->hwnd) == windowId && call->wParam == nonce &&
            call->lParam == static_cast<LPARAM>(~nonce) &&
            InterlockedCompareExchange(&state, Running, Prepared) == Prepared) {
            LONG result = Completed;
            try { if (!identity()) throw Identity; invokeMarker(); }
            catch (Failure error) { result = -static_cast<LONG>(error); }
            catch (...) { result = -NativeFault; }
            InterlockedExchange(&state, result);
        }
    }
    return CallNextHookEx(nullptr, code, wp, lp);
}
