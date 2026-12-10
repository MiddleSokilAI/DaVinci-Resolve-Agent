"""Background bootstrap on synthetic objects and a private owned Win32 window.

No Resolve process is discovered, minimized, restored or otherwise contacted.
"""

from __future__ import annotations

import pytest
from test_windows_bootstrap import _offline_powershell


@pytest.mark.parametrize(
    ("native", "uia", "accepted"),
    [
        ("DaVinci Resolve - Example", "Resolve", True),
        ("DaVinci Resolve - Example", "DaVinci Resolve", True),
        ("DaVinci Resolve - Example", "", True),
        ("DaVinci Resolve - Example", "DaVinci Resolve - Example", True),
        ("Project Manager", "Project Manager", True),
        ("Other application", "Resolve", False),
        ("DaVinci Resolve - Example", "DaVinci Resolve - Other", False),
        ("Project Manager", "Resolve", False),
    ],
)
def test_native_caption_only_supplies_generic_uia_name_on_bound_window(
    native: str, uia: str, accepted: bool,
) -> None:
    result = _offline_powershell(r"""
        $script:Data=ConvertFrom-Json ([Console]::In.ReadToEnd());
        $script:CaptionReads=0;
        function Get-BootstrapNativeCaption {
            param($Handle,$ProcessId)
            if($Handle -ne 456 -or $ProcessId -ne 123){throw 'Wrong window'}
            $script:CaptionReads++;return $script:Data.native
        }
        $window=[pscustomobject]@{Current=[pscustomobject]@{
            NativeWindowHandle=456;Name=$script:Data.uia
        }};
        $title=$null;$errorCode=$null;
        try {$title=Get-BootstrapWindowTitle $window 123}
        catch {$errorCode=$_.Exception.Message}
        @{title=$title;error=$errorCode;reads=$script:CaptionReads}|
            ConvertTo-Json -Compress
    """, {"native": native, "uia": uia})
    assert result == {
        "title": native if accepted else None,
        "error": None if accepted else "BSUI_WINDOW_TITLE_AMBIGUOUS",
        "reads": 1,
    }


@pytest.mark.parametrize("fault", [
    "none", "maximized", "foreground-unavailable", "focus-during-restore",
    "focus-before-dispatch", "focus-after-dispatch", "context", "hash",
    "restore", "dispatch", "offscreen",
])
def test_background_restore_guards_dispatch_and_never_retries(fault: str) -> None:
    result = _offline_powershell(r"""
        $script:Fault=ConvertFrom-Json ([Console]::In.ReadToEnd());
        $script:State='minimized';$script:Foreground=789;
        $script:Restores=0;$script:Invokes=0;$script:DispatchStarted=$false;
        $script:Main=[pscustomobject]@{Current=[pscustomobject]@{IsOffscreen=$false}};
        if($script:Fault -ceq 'foreground-unavailable'){$script:Foreground=0}
        function Get-BootstrapForegroundHandle {return $script:Foreground}
        function New-BootstrapFocusGuard {
            if($script:Foreground -le 0){
                Fail-Bootstrap 'BACKGROUND_FOREGROUND_UNAVAILABLE'
            }
            $guard=[pscustomobject]@{Foreground=[IntPtr]::new($script:Foreground)};
            $guard|Add-Member ScriptMethod Check {};
            $guard|Add-Member ScriptMethod Dispose {};
            return $guard
        }
        function Assert-BootstrapContext {
            if($script:Restores -gt 0 -and $script:Fault -ceq 'context'){
                Fail-Bootstrap 'PROCESS_CHANGED'
            }
            return $script:Main
        }
        function Get-BootstrapWindowState {param($Main) return $script:State}
        function Get-BootstrapScriptHash {
            if($script:Fault -ceq 'hash'){Fail-Bootstrap 'MANAGED_SCRIPT_CHANGED'}
            return 'verified-hash'
        }
        function Start-BootstrapBackgroundRestore {
            $script:Restores++;
            if($script:Fault -ceq 'restore'){Fail-Bootstrap 'WINDOW_RESTORE_FAILED'}
            $script:State=if($script:Fault -ceq 'maximized'){'maximized'}else{'normal'};
            if($script:Fault -ceq 'focus-during-restore'){$script:Foreground=999}
            if($script:Fault -ceq 'offscreen'){$script:Main.Current.IsOffscreen=$true}
        }
        function Activate-BootstrapWindow {throw 'Forbidden activation'}
        function Assert-BootstrapForeground {throw 'Forbidden focus API'}
        function Find-BootstrapMenuItem {
            param($Names,$Optional)
            return [pscustomobject]@{}
        }
        function Expand-BootstrapMenu {throw 'Activating submenu expansion used'}
        function Get-BootstrapQtAction {return Get-BootstrapMarkerAction $null}
        function Get-BootstrapMarkerAction {
            param($Item)
            if($script:Fault -ceq 'focus-before-dispatch'){$script:Foreground=999}
            $action=[pscustomobject]@{};
            $action|Add-Member ScriptMethod Invoke {
                $script:Invokes++;
                if($script:Fault -ceq 'dispatch'){throw 'uncertain dispatch'}
                if($script:Fault -ceq 'focus-after-dispatch'){$script:Foreground=999}
            };
            return $action
        }
        $errorCode=$null;$response=$null;
        try {
            $response=Invoke-BootstrapManagedMarker ([pscustomobject]@{
                background_only=$true;
                expected_process=[pscustomobject]@{pid=123;window_state='minimized'};
                expected_sha256='verified-hash'
            })
        }catch{$errorCode=$_.Exception.Message}
        @{error=$errorCode;restores=$script:Restores;invokes=$script:Invokes;
          started=$script:DispatchStarted;response=$response}|
            ConvertTo-Json -Compress -Depth 5
    """, fault)
    successful = fault in {"none", "maximized"}
    dispatched = successful or fault in {"dispatch", "focus-after-dispatch"}
    assert result["restores"] == int(fault not in {"hash", "foreground-unavailable"})
    assert result["invokes"] == int(dispatched)
    assert result["started"] is dispatched
    assert (result["error"] is None) is successful
    if successful:
        response = result["response"]
        assert response["foreground_before"] == response["foreground_after"] == 789
        assert response["minimized_restored"] is True
        assert response["process"]["window_state"] == (
            "maximized" if fault == "maximized" else "normal"
        )
        assert response["native_connection_verified"] is False


def test_background_restore_timeout_does_not_dispatch_or_restore_twice() -> None:
    result = _offline_powershell(r"""
        $script:RestoreForeground=$null;$script:RestoredMinimized=$false;
        $script:Restores=0;
        function Get-BootstrapForegroundHandle {return 789}
        function Get-BootstrapScriptHash {return 'verified'}
        function Start-BootstrapBackgroundRestore {$script:Restores++}
        function Assert-BootstrapContext {return [pscustomobject]@{}}
        function Get-BootstrapWindowState {param($Main) return 'minimized'}
        $errorCode=$null;
        try{$null=Restore-BootstrapBackgroundWindow}catch{$errorCode=$_.Exception.Message}
        @{error=$errorCode;restores=$script:Restores;restored=$script:RestoredMinimized}|
            ConvertTo-Json -Compress
    """)
    assert result == {
        "error": "BSUI_WINDOW_RESTORE_FAILED", "restores": 1, "restored": False,
    }


@pytest.mark.parametrize("window_state", ["normal", "maximized", "minimized"])
@pytest.mark.parametrize("available", [False, True])
def test_direct_background_action_never_opens_menus_and_disposes_focus_guard(
    window_state: str, available: bool,
) -> None:
    result = _offline_powershell(r"""
        $data=ConvertFrom-Json ([Console]::In.ReadToEnd());
        $script:State=$data.state;$script:Available=$data.available;
        $script:Calls=0;$script:Disposed=0;$script:Checks=0;
        $script:DispatchStarted=$false;$script:Restores=0;
        function New-BootstrapFocusGuard {
            $guard=[pscustomobject]@{Foreground=[IntPtr]::new(789)};
            $guard|Add-Member ScriptMethod Check {$script:Checks++};
            $guard|Add-Member ScriptMethod Dispose {$script:Disposed++};
            return $guard
        }
        function Get-BootstrapForegroundHandle {return 789}
        function Assert-BootstrapContext {
            return [pscustomobject]@{Current=[pscustomobject]@{IsOffscreen=$false}}
        }
        function Get-BootstrapWindowState {param($Main) return $script:State}
        function Get-BootstrapScriptHash {return 'hash'}
        function Start-BootstrapBackgroundRestore {
            $script:State='normal';$script:Restores++
        }
        function Activate-BootstrapWindow {throw 'Forbidden activation'}
        function Expand-BootstrapMenu {throw 'Forbidden menu expansion'}
        function Find-BootstrapMenuItem {
            param($Names,$Optional)
            if(($Names -join '|') -cne 'Resolve Agent Marker|Resolve Agent Marker.lua'){
                throw 'Parent menu discovery requested'
            }
            if(!$Optional){throw 'Unsafe fallback requested'}
            if($script:Available){return [pscustomobject]@{}}
        }
        function Get-BootstrapMarkerAction {
            param($Item)
            $action=[pscustomobject]@{};
            $action|Add-Member ScriptMethod Invoke {$script:Calls++};return $action
        }
        function Get-BootstrapQtAction {
            throw 'BSUI_BACKGROUND_QT_UNAVAILABLE'
        }
        $errorCode=$null;$response=$null;
        try{
            $response=Invoke-BootstrapManagedMarker ([pscustomobject]@{
                background_only=$true;expected_sha256='hash';
                expected_process=[pscustomobject]@{pid=123;window_state=$data.state}
            })
        }catch{$errorCode=$_.Exception.Message}
        @{error=$errorCode;calls=$script:Calls;disposed=$script:Disposed;
          checks=$script:Checks;started=$script:DispatchStarted;
          restores=$script:Restores;response=$response}|
            ConvertTo-Json -Depth 5 -Compress
    """, {"state": window_state, "available": available})
    assert result["error"] == (
        None if available else "BSUI_BACKGROUND_SCRIPT_ACTION_UNAVAILABLE"
    )
    assert result["calls"] == int(available)
    assert result["started"] is available
    assert result["disposed"] == 1
    assert result["checks"] >= 2
    assert result["restores"] == int(window_state == "minimized")
    if available:
        assert result["response"]["foreground_before"] == 789
        assert result["response"]["foreground_after"] == 789


@pytest.mark.parametrize("window_state", ["normal", "maximized", "minimized"])
@pytest.mark.parametrize("validation_failure", [False, True])
def test_hidden_leaf_fallback_disposes_action_even_if_final_validation_fails(
    window_state: str, validation_failure: bool,
) -> None:
    result = _offline_powershell(r"""
        $data=ConvertFrom-Json ([Console]::In.ReadToEnd());
        $script:State=$data.state;$script:FailValidation=$data.fail;
        $script:Prepared=$false;$script:Fallbacks=0;$script:GuardDisposed=0;
        $script:DispatchStarted=$false;$script:Restores=0;
        Add-Type @'
using System;
public sealed class OwnedHiddenAction : IDisposable {
    public static int Calls, Disposals;
    public void Invoke(){Calls++;}
    public void Dispose(){Disposals++;}
}
'@;
        function New-BootstrapFocusGuard {
            $guard=[pscustomobject]@{Foreground=[IntPtr]::new(789)};
            $guard|Add-Member ScriptMethod Check {};
            $guard|Add-Member ScriptMethod Dispose {$script:GuardDisposed++};
            return $guard
        }
        function Get-BootstrapForegroundHandle {return 789}
        function Assert-BootstrapContext {
            if($script:Prepared -and $script:FailValidation){throw 'IDENTITY_CHANGED'}
            return [pscustomobject]@{Current=[pscustomobject]@{IsOffscreen=$false}}
        }
        function Get-BootstrapWindowState {param($Main) return $script:State}
        function Get-BootstrapScriptHash {return 'hash'}
        function Start-BootstrapBackgroundRestore {
            $script:State='normal';$script:Restores++
        }
        function Activate-BootstrapWindow {throw 'Forbidden activation'}
        function Expand-BootstrapMenu {throw 'Forbidden menu expansion'}
        function Find-BootstrapMenuItem {
            param($Names,$Optional)
            if(($Names -join '|') -cne 'Resolve Agent Marker|Resolve Agent Marker.lua'){
                throw 'Parent menu discovery requested'
            }
            if(!$Optional){throw 'Unsafe discovery'}
            return $null
        }
        function Get-BootstrapQtAction {
            $script:Fallbacks++;$script:Prepared=$true;return [OwnedHiddenAction]::new()
        }
        $errorCode=$null;$response=$null;
        try{
            $response=Invoke-BootstrapManagedMarker ([pscustomobject]@{
                background_only=$true;expected_sha256='hash';
                expected_process=[pscustomobject]@{pid=123;window_state=$data.state}
            })
        }catch{$errorCode=$_.Exception.Message}
        @{error=$errorCode;calls=[OwnedHiddenAction]::Calls;
          disposed=[OwnedHiddenAction]::Disposals;guards=$script:GuardDisposed;
          started=$script:DispatchStarted;fallbacks=$script:Fallbacks;
          restores=$script:Restores;response=$response}|
            ConvertTo-Json -Depth 5 -Compress
    """, {"state": window_state, "fail": validation_failure})
    assert result["error"] == ("IDENTITY_CHANGED" if validation_failure else None)
    assert result["fallbacks"] == result["disposed"] == result["guards"] == 1
    assert result["calls"] == int(not validation_failure)
    assert result["started"] is not validation_failure
    assert result["restores"] == int(window_state == "minimized")
    if not validation_failure:
        assert result["response"]["foreground_before"] == 789
        assert result["response"]["foreground_after"] == 789


@pytest.mark.parametrize("code", [
    "BACKGROUND_FOCUS_CHANGED", "BACKGROUND_QT_UI_CHANGED",
    "QT_BOOTSTRAP_UNVERIFIED", "BACKGROUND_SCRIPT_ACTION_UNAVAILABLE",
])
def test_qt_preparation_refusal_never_uses_a_legacy_dispatch(code: str) -> None:
    result = _offline_powershell(r"""
        $script:Code=ConvertFrom-Json ([Console]::In.ReadToEnd());
        function Get-BootstrapQtAction {throw ('BSUI_'+$script:Code)}
        function Find-BootstrapMenuItem {throw 'Forbidden legacy dispatch'}
        try{$null=Get-BootstrapBackgroundAction;throw 'Unexpected success'}
        catch {$_.Exception.Message|ConvertTo-Json -Compress}
    """, code)
    assert result == "BSUI_" + code


def test_native_foreground_event_guard_remembers_transient_change_without_ui() -> None:
    result = _offline_powershell(r"""
        Initialize-BootstrapRuntime;
        $initial=[BootstrapNative]::GetForegroundWindow();
        $guard=$null;$code=$null;
        try{
            $guard=New-BootstrapFocusGuard;
            $guard.Check();
            # Inject notifications into the REAL event callback, never change focus.
            $flags=[Reflection.BindingFlags]'Instance,NonPublic';
            $callback=[BootstrapFocusGuard].GetField('callback',$flags).GetValue($guard);
            $null=$callback.DynamicInvoke([object[]]@(
                [IntPtr]::Zero,[uint32]3,[IntPtr]::new(1),[int]0,[int]0,
                [uint32]0,[uint32]0));
            $null=$callback.DynamicInvoke([object[]]@(
                [IntPtr]::Zero,[uint32]3,$initial,[int]0,[int]0,
                [uint32]0,[uint32]0));
            try{$guard.Check()}catch{$code=$_.Exception.Message}
        }catch{$code=$_.Exception.Message}
        finally{if($null -ne $guard){$guard.Dispose();$guard.Dispose()}}
        @{code=$code;foreground_available=($initial -ne [IntPtr]::Zero);
          unchanged=($initial -eq [BootstrapNative]::GetForegroundWindow())}|
            ConvertTo-Json -Compress
    """)
    assert result["unchanged"] is True
    assert result["code"] and (
        "BSUI_BACKGROUND_FOCUS_CHANGED" if result["foreground_available"]
        else "BSUI_BACKGROUND_FOREGROUND_UNAVAILABLE"
    ) in result["code"]


def test_native_noactivate_restores_only_private_minimized_window() -> None:
    result = _offline_powershell(r"""
        Initialize-BootstrapRuntime;
        Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Reflection;
using System.Threading;
public static class BackgroundRestoreFixture {
    [StructLayout(LayoutKind.Sequential)] private struct Point {public int x,y;}
    [StructLayout(LayoutKind.Sequential)] private struct Message {
        public IntPtr window;public uint id;public UIntPtr wparam;public IntPtr lparam;
        public uint time;public Point point;public uint extra;
    }
    [DllImport("user32.dll",CharSet=CharSet.Unicode)]
    public static extern IntPtr CreateWindowEx(uint exStyle,string name,string title,
        uint style,int x,int y,int w,int h,IntPtr parent,IntPtr menu,
        IntPtr instance,IntPtr param);
    [DllImport("user32.dll")] public static extern bool DestroyWindow(IntPtr window);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr window);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll",CharSet=CharSet.Unicode)]
    private static extern IntPtr CreateDesktop(string name,IntPtr device,IntPtr mode,
        uint flags,uint access,IntPtr security);
    [DllImport("user32.dll")] private static extern bool SetThreadDesktop(IntPtr d);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr d);
    [DllImport("user32.dll")] private static extern bool PeekMessage(
        out Message message,IntPtr window,uint min,uint max,uint remove);
    [DllImport("user32.dll")]
    private static extern bool TranslateMessage(ref Message m);
    [DllImport("user32.dll")]
    private static extern IntPtr DispatchMessage(ref Message m);
    public static void Pump(IntPtr window) {
        Message message;
        while(PeekMessage(out message,window,0,0,1)) {
            TranslateMessage(ref message);DispatchMessage(ref message);
        }
    }
    public static string Run(Type native) {
        string result=null;Exception failure=null;
        var desktop=CreateDesktop("BootstrapFixture-"+Guid.NewGuid().ToString("N"),
            IntPtr.Zero,IntPtr.Zero,0,0x10000000,IntPtr.Zero);
        if(desktop==IntPtr.Zero)throw new Exception("Cannot create private desktop");
        try {
            var thread=new Thread(delegate() {
                IntPtr window=IntPtr.Zero;
                try {
                    if(!SetThreadDesktop(desktop))
                        throw new Exception("Desktop binding");
                    // Never SwitchDesktop. This window cannot enter the user's desktop.
                    window=CreateWindowEx(0x08000080,"STATIC",
                        "Bootstrap restore fixture",
                        0x30CF0000,0,0,1,1,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero);
                    if(window==IntPtr.Zero)throw new Exception("Cannot create fixture");
                    uint owner=(uint)System.Diagnostics.Process.GetCurrentProcess().Id;
                    var restore=native.GetMethod("RestoreBackground");
                    bool wasMinimized=IsIconic(window),wrongOwner=false,again=false;
                    var before=GetForegroundWindow();
                    try {restore.Invoke(null,new object[]{window,owner+1});}
                    catch(TargetInvocationException e) {
                        wrongOwner=e.InnerException.Message=="BSUI_WINDOW_IDENTITY_CHANGED";
                    }
                    string caption=(string)native.GetMethod("WindowCaption").Invoke(
                        null,new object[]{window,owner});
                    restore.Invoke(null,new object[]{window,owner});
                    bool foregroundSame=true;
                    for(int i=0;i<100;i++) {
                        Pump(window);
                        foregroundSame &= before==GetForegroundWindow();
                        if(!IsIconic(window))break;
                        Thread.Sleep(10);
                    }
                    try {restore.Invoke(null,new object[]{window,owner});}
                    catch(TargetInvocationException e) {
                        again=e.InnerException.Message=="BSUI_WINDOW_STATE_CHANGED";
                    }
                    result=String.Join("|",wasMinimized,!IsIconic(window),wrongOwner,
                        again,caption,foregroundSame);
                }catch(Exception e){failure=e;}
                finally{if(window!=IntPtr.Zero)DestroyWindow(window);}
            });
            thread.IsBackground=true;thread.Start();
            // Join before closing the desktop or returning a result.
            thread.Join();
            if(failure!=null)throw failure;
            return result;
        }finally{CloseDesktop(desktop);}
    }
}
'@;
        [BackgroundRestoreFixture]::Run([BootstrapNative])|ConvertTo-Json -Compress
    """)
    assert result == "True|True|True|True|Bootstrap restore fixture|True"
