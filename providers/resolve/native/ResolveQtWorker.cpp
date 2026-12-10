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

#include "BootstrapProtocol.h"
namespace {
NativeRequest context{};
NativeResult selection{};
thread_local bool inhibitEnabled = false;
thread_local bool cleanupFailed = false;
LRESULT CALLBACK inhibitActivation(int code, WPARAM wp, LPARAM lp) {
    // This hook exists only inside the synchronous fixed Qt call on its GUI
    // thread. It neither hooks nor consumes mouse/keyboard messages. Other apps
    // remain unaffected; there is no foreground correction or global lock.
    if (inhibitEnabled && (code == HCBT_ACTIVATE || code == HCBT_SETFOCUS)) {
        ++selection.blocked;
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
        inhibitEnabled = true;
    }
    ~ActivationScope() {
        inhibitEnabled = false;
        if (hook && !UnhookWindowsHookEx(hook)) cleanupFailed = true;
    }
    ActivationScope(const ActivationScope&) = delete;
    ActivationScope& operator=(const ActivationScope&) = delete;
};

void unchanged() {
    if (!nativeIdentity(context)) throw Identity;
    if (reinterpret_cast<ULONGLONG>(GetForegroundWindow()) != context.foreground)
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

void prepareMarker() {
    // Qt is touched only in the already-running target process.
    if (!GetModuleHandleW(L"Qt5Core.dll") || !GetModuleHandleW(L"Qt5Widgets.dll"))
        throw QtUnavailable;
    if (QString::fromLatin1(qVersion()) != QStringLiteral("5.15.2"))
        throw QtUnavailable;
    auto* application = qobject_cast<QApplication*>(QCoreApplication::instance());
    if (!application) throw QtUnavailable;
    if (QApplication::activeModalWidget() || QApplication::activePopupWidget())
        throw Modal;
    QWidget* main = QWidget::find(static_cast<WId>(context.window));
    WCHAR caption[1024];
    int captionLength = GetWindowTextW(reinterpret_cast<HWND>(context.window), caption, 1024);
    // Preserve the authoritative Win32 caption fallback: Qt accessibility and
    // QWidget titles can remain generic even for the confirmed editor window.
    if (!main || captionLength <= 0 || captionLength >= 1023 ||
        !QString::fromWCharArray(caption, captionLength).startsWith(QStringLiteral("DaVinci Resolve - ")))
        throw Identity;
    const auto bars = main->findChildren<QMenuBar*>();
    if (bars.size() != 1) throw Ambiguous;
    ActivationScope activation;
    unchanged();
    QPointer<QMenu> workspace = populate(select(bars.first()->actions(), QStringLiteral("Workspace")));
    QPointer<QMenu> scripts = populate(select(workspace->actions(), QStringLiteral("Scripts")));
    if (QAction* utility = select(scripts->actions(), QStringLiteral("Utility"), QString(), true))
        scripts = populate(utility);
    QPointer<QAction> script = select(scripts->actions(), QStringLiteral("Resolve Agent Marker"),
                                      QStringLiteral("Resolve Agent Marker.lua"));
    if (script->menu() || script->isSeparator()) throw MenuUnavailable;
    unchanged();
    // Materialize/layout only the hidden QMenu, never show it. The host obtains
    // the fixed leaf through MSAA hit-testing and retains the existing guarded
    // asynchronous accessibility invocation. No script runs inside this DLL.
    scripts->ensurePolished();
    if (!scripts || !script) throw UnexpectedUi;
    scripts->adjustSize();
    if (!scripts || !script) throw UnexpectedUi;
    HWND menu = reinterpret_cast<HWND>(scripts->winId());
    if (!scripts || !script) throw UnexpectedUi;
    DWORD owner = 0;
    if (GetWindowThreadProcessId(menu, &owner) != context.thread || owner != context.process)
        throw Identity;
    const QRect rect = scripts->actionGeometry(script.data());
    if (!rect.isValid() || scripts->isVisible()) throw UnexpectedUi;
    const QPoint point = rect.center();
    const qreal ratio = scripts->devicePixelRatioF();
    POINT physical{qRound(point.x() * ratio), qRound(point.y() * ratio)};
    if (!ClientToScreen(menu, &physical)) throw NativeFault;
    unchanged();
    selection.ready = 1;
    selection.menuWindow = reinterpret_cast<ULONGLONG>(menu);
    selection.x = physical.x; selection.y = physical.y;
}
}
extern "C" __declspec(dllexport) const char* ResolveAgentWorkerSourceSha() {
    return RESOLVE_AGENT_SOURCE_SHA;
}
extern "C" __declspec(dllexport) LONG ResolveAgentPrepareQtMarker(
    const NativeRequest* request, DWORD size, NativeResult* output) {
    if (!request || !output || size != sizeof(NativeRequest) || request->schema != 1 ||
        request->reserved || !nativeIdentity(*request) ||
        GetCurrentProcessId() != request->process || GetCurrentThreadId() != request->thread)
        return -Identity;
    context = *request; selection = NativeResult{}; cleanupFailed = false;
    LONG result = Completed;
    try { prepareMarker(); }
    catch (Failure error) { result = -static_cast<LONG>(error); }
    catch (...) { result = -NativeFault; }
    if (cleanupFailed) result = -FocusGuardCleanup;
    *output = selection;
    return result;
}
