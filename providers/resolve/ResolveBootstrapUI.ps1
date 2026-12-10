# Fixed opt-in bootstrap driver. Stdin contains data, never executable source.
# Inspection changes no UI. Invocation opens only our fixed managed Scripts item.
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$script:DispatchStarted = $false
$script:ExpectedProcess = $null
$script:ExpectedSha256 = ''
$script:RestoredMinimized = $false
$script:RestoreForeground = $null
$script:ForegroundMonitor = $null
$script:WindowCandidates = @()
$script:WindowCandidatesTruncated = $false

function Fail-Bootstrap([string]$Code) { throw ('BSUI_' + $Code) }

function Assert-BootstrapKeys($Object, [string[]]$Keys) {
    if ($Object -isnot [pscustomobject] -or
        ((@($Object.PSObject.Properties.Name | Sort-Object) -join ',') -cne
         (@($Keys | Sort-Object) -join ','))) { Fail-Bootstrap 'INVALID_REQUEST' }
}

function Assert-BootstrapUniqueKeys([string]$Text) {
    # ConvertFrom-Json overwrites duplicate/case-variant properties. Scan string
    # tokens before decoding, including escaped spellings of duplicate keys.
    $objects = [Collections.Generic.Stack[hashtable]]::new()
    for ($i=0; $i -lt $Text.Length; $i++) {
        if ($Text[$i] -ceq '{') { $objects.Push(@{}); continue }
        if ($Text[$i] -ceq '}') {
            if ($objects.Count -gt 0) { $null=$objects.Pop() }
            continue
        }
        if ($Text[$i] -cne '"') { continue }
        $start=$i; $i++
        while ($i -lt $Text.Length -and $Text[$i] -cne '"') {
            if ($Text[$i] -ceq '\') { $i++ }
            $i++
        }
        if ($i -ge $Text.Length) { Fail-Bootstrap 'INVALID_REQUEST' }
        $next=$i+1
        while ($next -lt $Text.Length -and [char]::IsWhiteSpace($Text[$next])) { $next++ }
        if ($next -lt $Text.Length -and $Text[$next] -ceq ':' -and $objects.Count -gt 0) {
            try { $key=ConvertFrom-Json -InputObject $Text.Substring($start,$i-$start+1) }
            catch { Fail-Bootstrap 'INVALID_REQUEST' }
            $current=$objects.Peek()
            if ($current.ContainsKey($key)) { Fail-Bootstrap 'INVALID_REQUEST' }
            $current[$key]=$true
        }
    }
}

function Get-BootstrapOfficialExecutable {
    $knownProgramFiles=[Environment]::GetFolderPath([Environment+SpecialFolder]::ProgramFiles)
    if(-not $knownProgramFiles -or -not [IO.Path]::IsPathRooted($knownProgramFiles)){
        Fail-Bootstrap 'INSTALLATION_PATH_UNAVAILABLE'
    }
    return [IO.Path]::GetFullPath((Join-Path $knownProgramFiles 'Blackmagic Design\DaVinci Resolve\Resolve.exe'))
}

function Get-BootstrapProjectHint([string]$Title) {
    $prefix='DaVinci Resolve - '
    if (-not $Title.StartsWith($prefix,[StringComparison]::Ordinal)) { return $null }
    $name=$Title.Substring($prefix.Length)
    if (-not $name -or $name.Length -gt 256 -or $name -cne $name.Trim() -or
        $name -ceq 'Untitled Project' -or $name -match '[\x00-\x1f\x7f]') { return $null }
    return $name
}

function Assert-BootstrapProcessData($Process, [bool]$RequireWindow = $false) {
    Assert-BootstrapKeys $Process @('pid','creation_time','executable_path','window_handle',
        'window_title','project_name_hint','window_state')
    if (($Process.pid -isnot [int] -and $Process.pid -isnot [long]) -or
        $Process.pid -le 0 -or $Process.pid -gt [uint32]::MaxValue -or
        $Process.creation_time -isnot [string] -or
        $Process.creation_time -cnotmatch '^[1-9][0-9]{0,18}\z' -or
        [decimal]$Process.creation_time -gt 3155378975999999999 -or
        $Process.executable_path -isnot [string] -or $Process.executable_path.Length -gt 1024 -or
        -not [string]::Equals([IO.Path]::GetFullPath($Process.executable_path),
            (Get-BootstrapOfficialExecutable),[StringComparison]::OrdinalIgnoreCase) -or
        ($Process.window_handle -isnot [int] -and $Process.window_handle -isnot [long]) -or
        $Process.window_handle -lt 0 -or
        $Process.window_title -isnot [string] -or $Process.window_title.Length -gt 512 -or
        $Process.window_title -match '[\x00-\x1f\x7f]' -or
        $Process.window_state -cnotin @('normal','maximized','minimized')) {
        Fail-Bootstrap 'INVALID_REQUEST'
    }
    $hint=Get-BootstrapProjectHint $Process.window_title
    if (($null -eq $hint -and $null -ne $Process.project_name_hint) -or
        ($null -ne $hint -and ($Process.project_name_hint -isnot [string] -or
            $Process.project_name_hint -cne $hint)) -or
        ($RequireWindow -and ($Process.window_handle -le 0 -or $null -eq $hint))) {
        Fail-Bootstrap 'INVALID_REQUEST'
    }
}

function ConvertTo-BootstrapRequest([string]$Text) {
    if (-not $Text -or $Text.Length -gt 8192) { Fail-Bootstrap 'INVALID_REQUEST' }
    Assert-BootstrapUniqueKeys $Text
    try { $request=ConvertFrom-Json -InputObject $Text -ErrorAction Stop }
    catch { Fail-Bootstrap 'INVALID_REQUEST' }
    if ($request -isnot [pscustomobject] -or
        $null -eq $request.PSObject.Properties['operation']) { Fail-Bootstrap 'INVALID_REQUEST' }
    if ($request.operation -isnot [string]) { Fail-Bootstrap 'INVALID_REQUEST' }
    switch -CaseSensitive ($request.operation) {
        'inspect' { Assert-BootstrapKeys $request @('operation') }
        'invoke_managed_marker' {
            $keys=@('operation','expected_process','expected_sha256')
            if ($null -ne $request.PSObject.Properties['background_only']) {
                if ($request.background_only -isnot [bool] -or !$request.background_only) { Fail-Bootstrap 'INVALID_REQUEST' }
                $keys+=,'background_only'
            }
            Assert-BootstrapKeys $request $keys
            Assert-BootstrapProcessData $request.expected_process $true
            if ($request.expected_sha256 -isnot [string] -or
                $request.expected_sha256 -cnotmatch '^[0-9a-f]{64}\z') { Fail-Bootstrap 'INVALID_REQUEST' }
        }
        default { Fail-Bootstrap 'INVALID_OPERATION' }
    }
    return $request
}

function Initialize-BootstrapRuntime {
    Add-Type -AssemblyName UIAutomationClient
    Add-Type -AssemblyName UIAutomationTypes
    Add-Type -AssemblyName WindowsBase
    if (-not ('BootstrapNative' -as [type])) {
        Add-Type @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public static class BootstrapNative {
    private delegate bool WindowCallback(IntPtr window, IntPtr data);
    [DllImport("user32.dll", SetLastError=true)] private static extern bool EnumWindows(WindowCallback callback, IntPtr data);
    [DllImport("user32.dll",CharSet=CharSet.Unicode)] private static extern int GetWindowText(IntPtr window,StringBuilder text,int size);
    [DllImport("user32.dll", SetLastError=true)] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)] private static extern bool GetUserObjectInformation(IntPtr obj, int index, StringBuilder value, uint length, out uint needed);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr handle, out uint id);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr window);
    [DllImport("user32.dll", SetLastError=true)] private static extern bool ShowWindowAsync(IntPtr window,int command);
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")] private static extern bool BringWindowToTop(IntPtr window);
    [DllImport("user32.dll")] private static extern bool AttachThreadInput(uint source,uint target,bool attach);
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    private static void CheckOwner(IntPtr window,uint expectedProcess) {
        uint owner; GetWindowThreadProcessId(window,out owner);
        if(window==IntPtr.Zero || owner!=expectedProcess)
            throw new InvalidOperationException("BSUI_WINDOW_IDENTITY_CHANGED");
    }
    public static string WindowCaption(IntPtr window,uint expectedProcess) {
        CheckOwner(window,expectedProcess);
        var text=new StringBuilder(512);
        GetWindowText(window,text,text.Capacity);
        CheckOwner(window,expectedProcess);
        return text.ToString();
    }
    public static void RestoreBackground(IntPtr window,uint expectedProcess) {
        CheckOwner(window,expectedProcess);
        if(!IsWindowVisible(window) || !IsIconic(window))
            throw new InvalidOperationException("BSUI_WINDOW_STATE_CHANGED");
        // SW_SHOWNOACTIVATE. Never use SW_RESTORE or a focus/input API here.
        if(!ShowWindowAsync(window,4))
            throw new InvalidOperationException("BSUI_WINDOW_RESTORE_FAILED");
    }
    public static IntPtr[] WindowHandles(uint expectedProcess) {
        var handles=new List<IntPtr>(); int visited=0; int owned=0; bool limit=false;
        WindowCallback callback=delegate(IntPtr window,IntPtr data) {
            if(++visited>4096) { limit=true; return false; }
            uint process; GetWindowThreadProcessId(window,out process);
            if(process==expectedProcess) {
                if(++owned>64) { limit=true; return false; }
                var title=new StringBuilder(512);
                GetWindowText(window,title,title.Capacity);
                // A caption is only a discovery hint. UIA and owner checks bind it.
                if(title.ToString().StartsWith("DaVinci Resolve - ",StringComparison.Ordinal))
                    handles.Add(window);
            }
            return true;
        };
        bool complete=EnumWindows(callback,IntPtr.Zero);
        if(limit)throw new InvalidOperationException("BSUI_WINDOW_TREE_LIMIT");
        if(!complete)throw new InvalidOperationException("BSUI_WINDOW_ENUMERATION_UNAVAILABLE");
        return handles.ToArray();
    }
    public static void ActivateWindow(IntPtr window,uint expectedProcess) {
        uint process;
        GetWindowThreadProcessId(window,out process);
        if(process!=expectedProcess)throw new InvalidOperationException("BSUI_PROCESS_CHANGED");
        uint foregroundProcess;
        uint foregroundThread=GetWindowThreadProcessId(GetForegroundWindow(),out foregroundProcess);
        if(foregroundProcess==expectedProcess)return;
        BringWindowToTop(window);SetForegroundWindow(window);
        GetWindowThreadProcessId(GetForegroundWindow(),out foregroundProcess);
        if(foregroundProcess==expectedProcess)return;
        uint currentThread=GetCurrentThreadId();bool attached=false;
        try {
            if(foregroundThread!=0 && foregroundThread!=currentThread) {
                attached=AttachThreadInput(currentThread,foregroundThread,true);
                if(!attached)throw new InvalidOperationException("BSUI_ACTIVATION_DENIED");
            }
            BringWindowToTop(window);SetForegroundWindow(window);
        } finally {
            if(attached && !AttachThreadInput(currentThread,foregroundThread,false))
                throw new InvalidOperationException("BSUI_ACTIVATION_DETACH_FAILED");
        }
    }
    public static bool InteractiveDesktop() {
        IntPtr desktop=OpenInputDesktop(0,false,1);
        if(desktop==IntPtr.Zero) return false;
        try {
            uint needed; var name=new StringBuilder(256);
            return GetUserObjectInformation(desktop,2,name,512,out needed)
                && String.Equals(name.ToString(),"Default",StringComparison.OrdinalIgnoreCase);
        } finally { CloseDesktop(desktop); }
    }
}
public sealed class BootstrapFocusGuard : IDisposable {
    private delegate void WinEvent(IntPtr hook,uint ev,IntPtr window,int obj,int child,uint thread,uint time);
    [StructLayout(LayoutKind.Sequential)] private struct Point {public int x,y;}
    [StructLayout(LayoutKind.Sequential)] private struct Message {
        public IntPtr window;public uint id;public UIntPtr wparam;public IntPtr lparam;
        public uint time;public Point point;
    }
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern IntPtr SetWinEventHook(uint min,uint max,IntPtr module,WinEvent callback,uint process,uint thread,uint flags);
    [DllImport("user32.dll")] private static extern bool UnhookWinEvent(IntPtr hook);
    [DllImport("user32.dll")] private static extern bool PeekMessageW(out Message message,IntPtr window,uint min,uint max,uint remove);
    [DllImport("user32.dll")] private static extern bool TranslateMessage(ref Message message);
    [DllImport("user32.dll")] private static extern IntPtr DispatchMessageW(ref Message message);
    private WinEvent callback;
    private IntPtr hook;
    private bool changed;
    public IntPtr Foreground { get; private set; }
    public BootstrapFocusGuard() {
        Foreground=GetForegroundWindow();
        if(Foreground==IntPtr.Zero)throw new Exception("BSUI_BACKGROUND_FOREGROUND_UNAVAILABLE");
        callback=delegate(IntPtr h,uint ev,IntPtr window,int obj,int child,uint thread,uint time) {
            if(window!=Foreground)changed=true;
        };
        // Out-of-context, read-only EVENT_SYSTEM_FOREGROUND observation.
        hook=SetWinEventHook(3,3,IntPtr.Zero,callback,0,0,0);
        if(hook==IntPtr.Zero)throw new Exception("BSUI_BACKGROUND_FOCUS_MONITOR_UNAVAILABLE");
        try { Check(); } catch { Dispose();throw; }
    }
    public void Check() {
        Message message;int count=0;
        while(PeekMessageW(out message,IntPtr.Zero,0,0,1)) {
            if(++count>256)throw new Exception("BSUI_BACKGROUND_FOCUS_MONITOR_UNAVAILABLE");
            TranslateMessage(ref message);DispatchMessageW(ref message);
        }
        if(changed || GetForegroundWindow()!=Foreground)
            throw new Exception("BSUI_BACKGROUND_FOCUS_CHANGED");
    }
    public void Dispose() {
        if(hook!=IntPtr.Zero) {
            if(!UnhookWinEvent(hook))throw new Exception("BSUI_BACKGROUND_FOCUS_MONITOR_UNAVAILABLE");
            hook=IntPtr.Zero;
        }
        GC.KeepAlive(callback);
    }
}
'@ | Out-Null
    }
}

function Assert-BootstrapDesktop {
    if (-not [Environment]::UserInteractive -or -not [BootstrapNative]::InteractiveDesktop()) {
        Fail-Bootstrap 'DESKTOP_UNAVAILABLE'
    }
}

function Get-BootstrapProcessToken($Process) {
    $Process.Refresh()
    if ($Process.HasExited -or $Process.ProcessName -cne 'Resolve') { Fail-Bootstrap 'PROCESS_CHANGED' }
    $path=[IO.Path]::GetFullPath($Process.MainModule.FileName)
    if (-not [string]::Equals($path,(Get-BootstrapOfficialExecutable),
        [StringComparison]::OrdinalIgnoreCase)) { Fail-Bootstrap 'WRONG_PROCESS' }
    $result=@{
        pid=[long]$Process.Id; creation_time=$Process.StartTime.ToUniversalTime().Ticks.ToString();
        executable_path=$path; window_handle=[long]0; window_title='';
        project_name_hint=$null; window_state='normal'
    }
    $Process.Refresh()
    if ($Process.HasExited) { Fail-Bootstrap 'PROCESS_CHANGED' }
    return $result
}

function Add-BootstrapWindowCandidate($Window) {
    if ($script:WindowCandidates.Count -ge 16) { $script:WindowCandidatesTruncated=$true; return }
    $current=$Window.Current
    $script:WindowCandidates+=,@{
        pid=[long]$current.ProcessId; class_name=([string]$current.ClassName).Substring(0,[Math]::Min(128,([string]$current.ClassName).Length));
        automation_id=([string]$current.AutomationId).Substring(0,[Math]::Min(256,([string]$current.AutomationId).Length));
        name=([string]$current.Name).Substring(0,[Math]::Min(512,([string]$current.Name).Length));
        native_handle=[long]$current.NativeWindowHandle; control_type=[string]$current.ControlType.ProgrammaticName;
        is_offscreen=[bool]$current.IsOffscreen
    }
}

function Find-BootstrapMainInRoots([object[]]$Roots,[long]$ProcessId,[bool]$SearchDescendants=$true) {
    if ($Roots.Count -gt 64) { Fail-Bootstrap 'WINDOW_TREE_LIMIT' }
    $classCondition=[System.Windows.Automation.OrCondition]::new(
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ClassNameProperty,'UiMainWindowImp'),
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ClassNameProperty,'UiMainWindow'))
    $editorCondition=[System.Windows.Automation.OrCondition]::new($classCondition,
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::AutomationIdProperty,'UiMainWindow'))
    $managerCondition=[System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::AutomationIdProperty,'UiProjectManagerDialog')
    $windowCondition=[System.Windows.Automation.OrCondition]::new($editorCondition,$managerCondition)
    $windows=@(); $seen=@{}
    foreach ($root in $Roots) {
        # Qt can expose the editor below a generic top-level Resolve container.
        # Search only that process's roots and the observed fixed editor identity.
        $candidates=@($root)
        if ($SearchDescendants) {
            $candidates+=@($root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$windowCondition))
        }
        if ($candidates.Count -gt 64) { Fail-Bootstrap 'WINDOW_TREE_LIMIT' }
        foreach ($candidate in $candidates) {
            Add-BootstrapWindowCandidate $candidate
            # On a cold launch only the Project Manager window exists. Bind its
            # exact observed identity; generic Qt containers are not editors.
            $manager=($candidate.Current.ClassName -ceq 'ProjectManager::UiProjectManagerDialogImp' -and
                $candidate.Current.AutomationId -ceq 'UiProjectManagerDialog' -and
                $candidate.Current.Name -ceq 'Project Manager' -and -not $candidate.Current.IsOffscreen)
            if ($candidate.Current.ProcessId -ne $ProcessId -or
                ($candidate.Current.ClassName -cnotin @('UiMainWindowImp','UiMainWindow') -and
                    $candidate.Current.AutomationId -cne 'UiMainWindow' -and -not $manager) -or
                $candidate.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window -or
                $candidate.Current.NativeWindowHandle -le 0) { continue }
            $identity=$candidate.GetRuntimeId() -join ':'
            if (-not $seen.ContainsKey($identity)) { $seen[$identity]=$true; $windows+=,$candidate }
        }
    }
    if ($windows.Count -gt 1) { Fail-Bootstrap 'MAIN_WINDOW_AMBIGUOUS' }
    if ($windows.Count -eq 0) { return $null }
    return $windows[0]
}

function Get-BootstrapDesktopRoots([long]$ProcessId) {
    return @([System.Windows.Automation.AutomationElement]::RootElement.FindAll(
        [System.Windows.Automation.TreeScope]::Children,
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ProcessIdProperty,[int]$ProcessId)))
}

function Get-BootstrapWindowHandles([long]$ProcessId) {
    return [BootstrapNative]::WindowHandles([uint32]$ProcessId)
}

function Get-BootstrapHandleElement([long]$Handle,[long]$ProcessId) {
    [uint32]$owner=0
    $null=[BootstrapNative]::GetWindowThreadProcessId([IntPtr]::new($Handle),[ref]$owner)
    if ($owner -ne $ProcessId) { Fail-Bootstrap 'WINDOW_IDENTITY_CHANGED' }
    $element=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new($Handle))
    $null=[BootstrapNative]::GetWindowThreadProcessId([IntPtr]::new($Handle),[ref]$owner)
    if ($owner -ne $ProcessId -or $element.Current.ProcessId -ne $ProcessId -or
        $element.Current.NativeWindowHandle -ne $Handle) { Fail-Bootstrap 'WINDOW_IDENTITY_CHANGED' }
    return $element
}

function Get-BootstrapNativeEditors([long]$ProcessId) {
    $handles=@(Get-BootstrapWindowHandles $ProcessId)
    if ($handles.Count -gt 64) { Fail-Bootstrap 'WINDOW_TREE_LIMIT' }
    $seen=@{}
    foreach ($handle in $handles) {
        $number=[long]$handle
        if ($number -le 0) { Fail-Bootstrap 'WINDOW_IDENTITY_CHANGED' }
        if ($seen.ContainsKey($number)) { continue }
        $seen[$number]=$true
        $element=Get-BootstrapHandleElement $number $ProcessId
        $current=$element.Current
        if ($current.ProcessId -ne $ProcessId -or $current.NativeWindowHandle -ne $number) {
            Fail-Bootstrap 'WINDOW_IDENTITY_CHANGED'
        }
        # Hidden Qt editors are absent from desktop roots but accessible by HWND.
        # Never promote a dormant, hidden Project Manager or a title-only match.
        if ($current.ClassName -cin @('UiMainWindowImp','UiMainWindow') -and
            $current.AutomationId -ceq 'UiMainWindow' -and
            $current.ControlType -eq [System.Windows.Automation.ControlType]::Window) {
            $element
        }
    }
}

function Get-BootstrapMain([long]$ProcessId) {
    $script:WindowCandidates=@(); $script:WindowCandidatesTruncated=$false
    $roots=@(Get-BootstrapDesktopRoots $ProcessId)
    $main=Find-BootstrapMainInRoots $roots $ProcessId
    if ($null -ne $main) { return $main }
    # Read-only fallback: no show/restore, foreground, input or accessibility action.
    $editors=@(Get-BootstrapNativeEditors $ProcessId)
    return Find-BootstrapMainInRoots $editors $ProcessId $false
}

function Get-BootstrapWindowState($Main) {
    $pattern=$null
    if (-not $Main.TryGetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern,[ref]$pattern)) {
        Fail-Bootstrap 'WINDOW_STATE_UNAVAILABLE'
    }
    switch ($pattern.Current.WindowVisualState.ToString()) {
        'Normal' { return 'normal' }
        'Maximized' { return 'maximized' }
        'Minimized' { return 'minimized' }
        default { Fail-Bootstrap 'WINDOW_STATE_UNAVAILABLE' }
    }
}

function Get-BootstrapNativeCaption([long]$Handle,[long]$ProcessId) {
    return [BootstrapNative]::WindowCaption([IntPtr]::new($Handle),[uint32]$ProcessId)
}

function Get-BootstrapWindowTitle($Window,[long]$ProcessId) {
    $caption=Get-BootstrapNativeCaption ([long]$Window.Current.NativeWindowHandle) $ProcessId
    $uia=[string]$Window.Current.Name
    # Qt exposes only "Resolve" through UIA while minimized. The native caption
    # is a routing hint on this bound HWND, never native project identity proof.
    if ($caption -cne $uia -and ($uia -cnotin @('','Resolve','DaVinci Resolve') -or
        $null -eq (Get-BootstrapProjectHint $caption))) { Fail-Bootstrap 'WINDOW_TITLE_AMBIGUOUS' }
    return $caption
}

function Test-BootstrapModal($Main,[long]$ProcessId) {
    if (-not $Main.Current.IsEnabled) { return $true }
    $condition=[System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::ProcessIdProperty,[int]$ProcessId)
    $items=@([System.Windows.Automation.AutomationElement]::RootElement.FindAll(
        [System.Windows.Automation.TreeScope]::Children,$condition))
    $items+=@($Main.FindAll([System.Windows.Automation.TreeScope]::Descendants,
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
            [System.Windows.Automation.ControlType]::Window)))
    if ($items.Count -gt 256) { Fail-Bootstrap 'WINDOW_TREE_LIMIT' }
    foreach ($item in $items) {
        if ($item.Current.IsOffscreen -or [System.Windows.Automation.Automation]::Compare($item,$Main)) { continue }
        $pattern=$null
        if ($item.TryGetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern,[ref]$pattern) -and
            $pattern.Current.IsModal) { return $true }
        if ($item.Current.ClassName -match 'Dialog|MessageBox') { return $true }
    }
    return $false
}

function Get-BootstrapInspection {
    $result=@{
        ok=$true; operation='inspect'; backend='windows_bootstrap';
        state='resolve_not_running'; eligible=$false; process=$null;
        project_state='unverified'; native_connection_verified=$false; dispatch_started=$false;
        window_candidates=@(); window_candidates_truncated=$false
    }
    try { Assert-BootstrapDesktop }
    catch { $result.state='desktop_unavailable'; return $result }
    $enumerationErrors=@()
    $processes=@(Get-Process -Name Resolve -ErrorAction SilentlyContinue -ErrorVariable enumerationErrors)
    foreach ($enumerationError in $enumerationErrors) {
        if ($enumerationError.FullyQualifiedErrorId -cne
            'NoProcessFoundForGivenName,Microsoft.PowerShell.Commands.GetProcessCommand') {
            Fail-Bootstrap 'PROCESS_ENUMERATION_UNAVAILABLE'
        }
    }
    if ($processes.Count -gt 1) { $result.state='process_ambiguous'; return $result }
    if ($processes.Count -eq 0) { return $result }
    $token=Get-BootstrapProcessToken $processes[0]
    $result.process=$token
    $main=Get-BootstrapMain $token.pid
    $result.window_candidates=@($script:WindowCandidates)
    $result.window_candidates_truncated=[bool]$script:WindowCandidatesTruncated
    if ($null -eq $main) { $result.state='window_unavailable'; return $result }
    $token.window_handle=[long]$main.Current.NativeWindowHandle
    $token.window_title=Get-BootstrapWindowTitle $main $token.pid
    $token.window_state=Get-BootstrapWindowState $main
    $token.project_name_hint=Get-BootstrapProjectHint $token.window_title
    if (Test-BootstrapModal $main $token.pid) { $result.state='modal_blocked'; return $result }
    if ($null -eq $token.project_name_hint) { $result.state='project_manager'; return $result }
    $result.state='project_window'; $result.eligible=$true
    return $result
}

function Assert-BootstrapContext {
    Assert-BootstrapDesktop
    $process=Get-Process -Id $script:ExpectedProcess.pid -ErrorAction Stop
    $token=Get-BootstrapProcessToken $process
    if ($token.creation_time -cne $script:ExpectedProcess.creation_time -or
        -not [string]::Equals($token.executable_path,$script:ExpectedProcess.executable_path,
            [StringComparison]::OrdinalIgnoreCase)) { Fail-Bootstrap 'PROCESS_CHANGED' }
    $main=Get-BootstrapMain $token.pid
    if ($null -eq $main -or [long]$main.Current.NativeWindowHandle -ne $script:ExpectedProcess.window_handle -or
        (Get-BootstrapWindowTitle $main $token.pid) -cne $script:ExpectedProcess.window_title) { Fail-Bootstrap 'PROJECT_WINDOW_CHANGED' }
    if (Test-BootstrapModal $main $token.pid) { Fail-Bootstrap 'MODAL_BLOCKED' }
    return $main
}

function Assert-BootstrapForeground {
    [uint32]$foregroundProcess=0
    [void][BootstrapNative]::GetWindowThreadProcessId([BootstrapNative]::GetForegroundWindow(),[ref]$foregroundProcess)
    if ($foregroundProcess -ne $script:ExpectedProcess.pid) { Fail-Bootstrap 'FOCUS_LOST' }
}

function Get-BootstrapForegroundHandle {
    return [long][BootstrapNative]::GetForegroundWindow()
}

function Assert-BootstrapRestoreForeground {
    $monitor=Get-Variable -Name ForegroundMonitor -Scope Script -ValueOnly -ErrorAction SilentlyContinue
    if ($null -ne $monitor) { $monitor.Check() }
    if ((Get-BootstrapForegroundHandle) -ne $script:RestoreForeground) {
        Fail-Bootstrap 'BACKGROUND_FOCUS_CHANGED'
    }
}

function Start-BootstrapBackgroundRestore {
    $main=Assert-BootstrapContext
    Assert-BootstrapRestoreForeground
    [BootstrapNative]::RestoreBackground([IntPtr]::new($main.Current.NativeWindowHandle),
        [uint32]$script:ExpectedProcess.pid)
}

function Restore-BootstrapBackgroundWindow {
    if ($null -eq $script:RestoreForeground) { $script:RestoreForeground=Get-BootstrapForegroundHandle }
    if ($script:RestoreForeground -le 0) { Fail-Bootstrap 'BACKGROUND_FOREGROUND_UNAVAILABLE' }
    $null=Get-BootstrapScriptHash
    Start-BootstrapBackgroundRestore
    $deadline=[DateTime]::UtcNow.AddSeconds(5)
    do {
        Assert-BootstrapRestoreForeground
        $main=Assert-BootstrapContext
        if ((Get-BootstrapWindowState $main) -cne 'minimized') {
            $script:RestoredMinimized=$true
            return $main
        }
        Start-Sleep -Milliseconds 50
    } while ([DateTime]::UtcNow -lt $deadline)
    Fail-Bootstrap 'WINDOW_RESTORE_FAILED'
}

function Activate-BootstrapWindow {
    $null=Assert-BootstrapContext
    [BootstrapNative]::ActivateWindow([IntPtr]::new($script:ExpectedProcess.window_handle),
        [uint32]$script:ExpectedProcess.pid)
    Start-Sleep -Milliseconds 150
    $null=Assert-BootstrapContext
    Assert-BootstrapForeground
}

function Get-BootstrapScriptHash {
    if (-not $env:APPDATA) { Fail-Bootstrap 'APPDATA_UNAVAILABLE' }
    $path=Join-Path $env:APPDATA 'Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility\Resolve Agent Marker.lua'
    $entry=Get-Item -LiteralPath $path -Force -ErrorAction Stop
    $cursor=$entry
    while ($null -ne $cursor) {
        if (($cursor.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { Fail-Bootstrap 'LINKED_SCRIPT_PATH' }
        $cursor=if ($cursor -is [IO.FileInfo]) { $cursor.Directory } else { $cursor.Parent }
    }
    if ($entry -isnot [IO.FileInfo] -or $entry.Length -gt 4194304) { Fail-Bootstrap 'MANAGED_SCRIPT_UNVERIFIED' }
    $stream=[IO.File]::OpenRead($path)
    try {
        $buffer=[byte[]]::new(4194305); $count=0
        while ($count -lt $buffer.Length) {
            $read=$stream.Read($buffer,$count,$buffer.Length-$count)
            if ($read -eq 0) { break }
            $count+=$read
        }
        if ($count -gt 4194304) { Fail-Bootstrap 'MANAGED_SCRIPT_UNVERIFIED' }
        $data=[byte[]]::new($count)
        [Array]::Copy($buffer,$data,$count)
    } finally { $stream.Dispose() }
    $text=[Text.UTF8Encoding]::new($false,$true).GetString($data).TrimStart([char]0xfeff)
    if (-not $text.Replace("`r`n","`n").Replace("`r","`n").StartsWith(
        "-- DaVinci Resolve Agent: managed Free marker menu script`n",[StringComparison]::Ordinal)) {
        Fail-Bootstrap 'UNMANAGED_SCRIPT'
    }
    $sha=[Security.Cryptography.SHA256]::Create()
    try { $hash=([BitConverter]::ToString($sha.ComputeHash($data))).Replace('-','').ToLowerInvariant() }
    finally { $sha.Dispose() }
    if ($hash -cne $script:ExpectedSha256) { Fail-Bootstrap 'MANAGED_SCRIPT_CHANGED' }
    return $hash
}

function Find-BootstrapMenuItem([string[]]$Names, [bool]$Optional = $false) {
    $null=Assert-BootstrapContext
    $roots=@([System.Windows.Automation.AutomationElement]::RootElement.FindAll(
        [System.Windows.Automation.TreeScope]::Children,
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ProcessIdProperty,
            [int]$script:ExpectedProcess.pid)))
    if ($roots.Count -gt 64) { Fail-Bootstrap 'WINDOW_TREE_LIMIT' }
    $matches=@(); $seen=@{}
    foreach ($root in $roots) {
        $items=@($root.FindAll([System.Windows.Automation.TreeScope]::Descendants,
            [System.Windows.Automation.PropertyCondition]::new(
                [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
                [System.Windows.Automation.ControlType]::MenuItem)))
        if ($items.Count -gt 1024) { Fail-Bootstrap 'MENU_TREE_LIMIT' }
        foreach ($item in $items) {
            if ($item.Current.ProcessId -ne $script:ExpectedProcess.pid -or $item.Current.IsOffscreen -or
                -not $item.Current.IsEnabled -or $item.Current.Name -cnotin $Names) { continue }
            $identity=$item.GetRuntimeId() -join ':'
            if (-not $seen.ContainsKey($identity)) { $seen[$identity]=$true; $matches+=,$item }
        }
    }
    if ($matches.Count -gt 1) { Fail-Bootstrap 'MENU_ITEM_AMBIGUOUS' }
    if ($matches.Count -eq 0) {
        if ($Optional) { return $null }
        Fail-Bootstrap 'MENU_ITEM_UNAVAILABLE'
    }
    return $matches[0]
}

function Expand-BootstrapMenu($Item) {
    if ($script:BackgroundOnly) { Fail-Bootstrap 'BACKGROUND_MENU_EXPANSION_FORBIDDEN' }
    $null=Assert-BootstrapContext
    if (!$script:BackgroundOnly) { Assert-BootstrapForeground }
    $expand=$null
    if ($Item.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern,[ref]$expand)) {
        if ($expand.Current.ExpandCollapseState -eq [System.Windows.Automation.ExpandCollapseState]::Collapsed) {
            $expand.Expand()
        } elseif ($expand.Current.ExpandCollapseState -ne [System.Windows.Automation.ExpandCollapseState]::Expanded) {
            Fail-Bootstrap 'MENU_EXPANSION_UNAVAILABLE'
        }
    } else {
        $invoke=$null
        if (-not $Item.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$invoke)) {
            Fail-Bootstrap 'MENU_PATTERN_UNAVAILABLE'
        }
        $invoke.Invoke()
    }
    # Match the verified Qt menu-settling interval before locating the next item.
    Start-Sleep -Milliseconds 750
}

function Initialize-BootstrapAccessibility {
    if ('BootstrapMarkerAction' -as [type]) { return }
    Add-Type -ReferencedAssemblies Accessibility -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using Accessibility;
public sealed class BootstrapMarkerAction {
    [DllImport("oleacc.dll")] private static extern int AccessibleObjectFromWindow(IntPtr h,uint id,ref Guid iid,[MarshalAs(UnmanagedType.Interface)] out object value);
    [DllImport("oleacc.dll")] private static extern int AccessibleChildren(IAccessible acc,int start,int count,[Out,MarshalAs(UnmanagedType.LPArray,ArraySubType=UnmanagedType.Struct,SizeParamIndex=2)] object[] children,out int got);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr h,out uint pid);
    private IAccessible owner;
    private object child;
    private IntPtr window;
    private int process;
    public static void ValidateSnapshot(string name,int role,int state,string action) {
        if(name!="Resolve Agent Marker" && name!="Resolve Agent Marker.lua") throw new Exception("BSUI_SCRIPT_ACCESSIBILITY_CHANGED");
        if(role!=12 || (state & (1|0x8000|0x10000|0x40000000))!=0) throw new Exception("BSUI_SCRIPT_ACCESSIBILITY_UNAVAILABLE");
        if(action!="Execute" && action!="Press" && action!="\u0412\u0438\u043a\u043e\u043d\u0430\u0442\u0438") throw new Exception("BSUI_SCRIPT_DEFAULT_ACTION_UNAVAILABLE");
    }
    private void Validate() {
        uint pid; GetWindowThreadProcessId(window,out pid);
        if(pid!=process) throw new Exception("BSUI_PROCESS_CHANGED");
        ValidateSnapshot(owner.get_accName(child),Convert.ToInt32(owner.get_accRole(child)),Convert.ToInt32(owner.get_accState(child)),owner.get_accDefaultAction(child));
    }
    public static BootstrapMarkerAction Prepare(IntPtr window,int process) {
        uint pid; GetWindowThreadProcessId(window,out pid);
        if(window==IntPtr.Zero || pid!=process) throw new Exception("BSUI_PROCESS_CHANGED");
        object value; Guid iid=new Guid("618736e0-3c3d-11cf-810c-00aa00389b71");
        int result=AccessibleObjectFromWindow(window,0xfffffffcu,ref iid,out value);
        if(result!=0) throw new Exception("BSUI_SCRIPT_ACCESSIBILITY_UNAVAILABLE");
        IAccessible acc=(IAccessible)value;
        int count=acc.accChildCount;
        if(count<1 || count>128) throw new Exception("BSUI_MENU_TREE_LIMIT");
        object[] children=new object[count]; int got;
        result=AccessibleChildren(acc,0,count,children,out got);
        if(result<0 || got!=count) throw new Exception("BSUI_SCRIPT_ACCESSIBILITY_UNAVAILABLE");
        BootstrapMarkerAction selected=null; int matches=0;
        foreach(object item in children) {
            IAccessible owner=acc; object child=item;
            if(!(item is int)) { owner=(IAccessible)item; child=0; }
            string name=owner.get_accName(child);
            if(name=="Resolve Agent Marker" || name=="Resolve Agent Marker.lua") {
                matches++;
                selected=new BootstrapMarkerAction {owner=owner,child=child,window=window,process=process};
            }
        }
        if(matches!=1) throw new Exception("BSUI_SCRIPT_ACCESSIBILITY_AMBIGUOUS");
        selected.Validate();
        return selected;
    }
    public void Invoke() { Validate(); owner.accDoDefaultAction(child); }
}
'@
}

function Get-BootstrapMarkerAction($Item) {
    # Qt exposes this leaf through MSAA even when UIA Invoke silently does nothing.
    # Select exactly one action before dispatch; never retry via a second API.
    Initialize-BootstrapAccessibility
    $identity=$Item.GetRuntimeId()
    if ($identity.Count -lt 3 -or $identity[0] -ne 42 -or $identity[1] -eq 0) {
        Fail-Bootstrap 'SCRIPT_ACCESSIBILITY_UNAVAILABLE'
    }
    return [BootstrapMarkerAction]::Prepare([IntPtr]::new($identity[1]),[int]$script:ExpectedProcess.pid)
}

function New-BootstrapFocusGuard { return [BootstrapFocusGuard]::new() }

function Get-BootstrapQtAction {
    if (-not ('BootstrapQtMarkerAction' -as [type])) {
        Add-Type -ReferencedAssemblies Accessibility -Path (Join-Path $PSScriptRoot 'ResolveQtBootstrap.cs')
    }
    $null=Assert-BootstrapContext
    Assert-BootstrapRestoreForeground
    $asset=Join-Path $PSScriptRoot 'native/ResolveQtBootstrap.dll'
    # Pins correspond to the reviewed, source-bound native CI build. Neither
    # paths nor hashes can be supplied through the MCP request.
    $hash='e1d46eef8bde0aef4e652544f0eee582df674905573c009946912782c9dc0f84'
    $workerHash='d1c66433ef64d2116237593ae25c1a9c0a1c93ef4c4778cebc2e98742c985da4'
    $action=[BootstrapQtMarkerAction]::new($asset,$hash,$workerHash,
        [long]$script:ExpectedProcess.window_handle,[uint32]$script:ExpectedProcess.pid,
        [uint64]$script:ExpectedProcess.creation_time,[uint64]$script:RestoreForeground)
    try {
        $action.PrepareHiddenAction()
        $null=Assert-BootstrapContext
        Assert-BootstrapRestoreForeground
        return $action
    } catch { $action.Dispose(); throw }
}

function Get-BootstrapBackgroundAction {
    # Resolve can expose UIA while its MSAA menu has no children. Prefer the
    # fixed Qt path even when UIA appears to expose the script. Only an unsupported
    # Qt runtime may use the existing exposed accessibility leaf.
    try { return Get-BootstrapQtAction }
    catch {
        if ($_.Exception.ToString() -notmatch '\bBSUI_BACKGROUND_QT_UNAVAILABLE\b') { throw }
    }
    $item=Find-BootstrapMenuItem @('Resolve Agent Marker','Resolve Agent Marker.lua') $true
    if ($null -eq $item) { Fail-Bootstrap 'BACKGROUND_SCRIPT_ACTION_UNAVAILABLE' }
    return Get-BootstrapMarkerAction $item
}

function Invoke-BootstrapManagedMarkerCore($Request) {
    $script:BackgroundOnly=($null -ne $Request.PSObject.Properties['background_only'])
    $script:RestoredMinimized=$false
    $script:RestoreForeground=$null
    if ($script:BackgroundOnly) {
        $script:ForegroundMonitor=New-BootstrapFocusGuard
        $script:RestoreForeground=$script:ForegroundMonitor.Foreground.ToInt64()
        Assert-BootstrapRestoreForeground
    }
    $script:ExpectedProcess=$Request.expected_process
    $script:ExpectedSha256=$Request.expected_sha256
    $main=Assert-BootstrapContext
    $hash=Get-BootstrapScriptHash
    $state=Get-BootstrapWindowState $main
    if ($state -cne $script:ExpectedProcess.window_state) { Fail-Bootstrap 'WINDOW_STATE_CHANGED' }
    if ($state -ceq 'minimized') {
        if ($script:BackgroundOnly) { $main=Restore-BootstrapBackgroundWindow }
        else {
            $pattern=$null
            if (-not $main.TryGetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern,[ref]$pattern)) {
                Fail-Bootstrap 'WINDOW_RESTORE_UNAVAILABLE'
            }
            $pattern.SetWindowVisualState([System.Windows.Automation.WindowVisualState]::Normal)
            $script:RestoredMinimized=$true
            Start-Sleep -Milliseconds 200
            $main=Assert-BootstrapContext
            if ((Get-BootstrapWindowState $main) -ceq 'minimized') { Fail-Bootstrap 'WINDOW_RESTORE_FAILED' }
        }
    }
    if ($main.Current.IsOffscreen) { Fail-Bootstrap 'WINDOW_OFFSCREEN' }
    if (!$script:BackgroundOnly) { Activate-BootstrapWindow }
    $menuPath=@('Workspace','Scripts','Utility')
    $invoke=$null
    if ($script:BackgroundOnly) {
        Assert-BootstrapRestoreForeground
        $invoke=Get-BootstrapBackgroundAction
    } else {
        Expand-BootstrapMenu (Find-BootstrapMenuItem @('Workspace'))
        Expand-BootstrapMenu (Find-BootstrapMenuItem @('Scripts'))
        $menuPath=@('Workspace','Scripts')
        $utility=Find-BootstrapMenuItem @('Utility') $true
        if ($null -ne $utility) { Expand-BootstrapMenu $utility; $menuPath+=,'Utility' }
        $item=Find-BootstrapMenuItem @('Resolve Agent Marker','Resolve Agent Marker.lua')
        if (-not $item.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$invoke)) {
            Fail-Bootstrap 'SCRIPT_INVOKE_UNAVAILABLE'
        }
    }
    try {
        $null=Assert-BootstrapContext
        if (!$script:BackgroundOnly) { Assert-BootstrapForeground }
        $null=Get-BootstrapScriptHash
        if ($null -ne $script:RestoreForeground) { Assert-BootstrapRestoreForeground }
        # No retry after this boundary, even when Invoke blocks or throws. A native
        # round trip, not this driver response, determines whether startup succeeded.
        $script:DispatchStarted=$true
        $invoke.Invoke()
    }
    catch {
        if (('BootstrapQtMarkerAction' -as [type]) -and ($invoke -is [BootstrapQtMarkerAction])) {
            $script:DispatchStarted=$invoke.DispatchStarted
        }
        throw
    } finally {
        if ($invoke -is [IDisposable]) { $invoke.Dispose() }
    }
    if ($null -ne $script:RestoreForeground) { Assert-BootstrapRestoreForeground }
    $menuPath+=,'Resolve Agent Marker'
    $process=@{}
    foreach ($property in $script:ExpectedProcess.PSObject.Properties) { $process[$property.Name]=$property.Value }
    if ($script:RestoredMinimized) { $process.window_state=Get-BootstrapWindowState $main }
    $result=@{
        ok=$true; operation='invoke_managed_marker'; backend='windows_bootstrap';
        state='dispatch_requested'; eligible=$true; process=$process;
        project_state='unverified'; native_connection_verified=$false; dispatch_started=$true;
        script_sha256=$hash; menu_path=@($menuPath); minimized_restored=[bool]$script:RestoredMinimized
    }
    if ($null -ne $script:RestoreForeground) {
        $result.foreground_before=[long]$script:RestoreForeground
        $result.foreground_after=Get-BootstrapForegroundHandle
    }
    return $result
}

function Invoke-BootstrapManagedMarker($Request) {
    $script:ForegroundMonitor=$null
    try { return Invoke-BootstrapManagedMarkerCore $Request }
    finally {
        if ($null -ne $script:ForegroundMonitor) { $script:ForegroundMonitor.Dispose() }
        $script:ForegroundMonitor=$null
    }
}

try {
    $inputBuffer=[char[]]::new(8193)
    $inputLength=[Console]::In.ReadBlock($inputBuffer,0,$inputBuffer.Length)
    if ($inputLength -gt 8192) { Fail-Bootstrap 'INVALID_REQUEST' }
    $request=ConvertTo-BootstrapRequest ([string]::new($inputBuffer,0,$inputLength))
    Initialize-BootstrapRuntime
    $result=if ($request.operation -ceq 'inspect') { Get-BootstrapInspection }
        else { Invoke-BootstrapManagedMarker $request }
    [Console]::WriteLine(($result | ConvertTo-Json -Depth 6 -Compress))
    exit 0
} catch {
    $code='DRIVER_FAILURE'
    if ($_.Exception.Message -match 'BSUI_([A-Z][A-Z0-9_]+)') { $code=$Matches[1] }
    $phase=if ($script:DispatchStarted) { 'after_dispatch' } else { 'before_dispatch' }
    [Console]::WriteLine((@{ ok=$false; error=@{ code=$code;
        uncertain=[bool]$script:DispatchStarted; phase=$phase } } | ConvertTo-Json -Depth 4 -Compress))
    exit 1
}
