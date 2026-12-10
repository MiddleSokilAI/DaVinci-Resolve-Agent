// Fixed host for the bundled Qt bootstrap DLL. It accepts no Lua, selectors,
// coordinates or key sequences. The PowerShell adapter supplies only its own
// pinned asset and the already verified original process/window identity.
using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

public sealed class BootstrapQtMarkerAction : IDisposable {
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern IntPtr LoadLibraryEx(string path, IntPtr file, uint flags);
    [DllImport("kernel32.dll", CharSet=CharSet.Ansi, SetLastError=true)]
    private static extern IntPtr GetProcAddress(IntPtr module, string name);
    [DllImport("kernel32.dll")] private static extern bool FreeLibrary(IntPtr module);
    [DllImport("user32.dll", SetLastError=true)]
    private static extern IntPtr SetWindowsHookEx(int kind, IntPtr callback, IntPtr module, uint thread);
    [DllImport("user32.dll")] private static extern bool UnhookWindowsHookEx(IntPtr hook);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    private static extern uint RegisterWindowMessage(string message);
    [DllImport("user32.dll", SetLastError=true)]
    private static extern IntPtr SendMessageTimeout(IntPtr window, uint message,
        UIntPtr wparam, IntPtr lparam, uint flags, uint timeout, out UIntPtr result);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate IntPtr SourceHash();
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private delegate bool Prepare(ulong window, uint process, ulong ticks, ulong foreground, ulong nonce, uint operation);
    [StructLayout(LayoutKind.Sequential, Pack=8)]
    private struct Selection { public int ready, blocked; }
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int Status(ulong nonce, out Selection selection);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private delegate bool Release(ulong nonce);

    private IntPtr module, hook, window;
    private uint process, thread;
    private ulong ticks, foreground, nonce;
    private uint timeout;
    private FileStream pinned, pinnedWorker;
    private Prepare prepare;
    private Status status;
    private Release release;
    private bool used, prepared, preparationAttempted, armed, disposed;
    public bool DispatchStarted { get; private set; }
    public int BlockedActivations { get; private set; }

    private static Exception Failure(string code) { return new InvalidOperationException("BSUI_"+code); }
    private static string Hash(byte[] bytes) {
        using(var sha=SHA256.Create()) {
            return BitConverter.ToString(sha.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
        }
    }
    private IntPtr Export(string name) {
        IntPtr value=GetProcAddress(module,name);
        if(value==IntPtr.Zero) throw Failure("QT_BOOTSTRAP_UNVERIFIED");
        return value;
    }
    private T Function<T>(string name) where T : class {
        return Marshal.GetDelegateForFunctionPointer(Export(name),typeof(T)) as T;
    }

    public BootstrapQtMarkerAction(string asset, string expectedHash, string expectedWorkerHash, long hwnd,
        uint pid, ulong creation, ulong foregroundWindow, uint timeoutMilliseconds=10000) {
        if(IntPtr.Size!=8 || hwnd==0 || pid==0 || creation==0)
            throw Failure("BACKGROUND_QT_UNAVAILABLE");
        if(timeoutMilliseconds<200 || timeoutMilliseconds>10000) throw Failure("QT_BOOTSTRAP_INVALID_TIMEOUT");
        timeout=timeoutMilliseconds;
        window=new IntPtr(hwnd); process=pid; ticks=creation; foreground=foregroundWindow;
        uint owner; thread=GetWindowThreadProcessId(window,out owner);
        if(thread==0 || owner!=pid) throw Failure("PROCESS_CHANGED");
        try {
            if(Path.GetFileName(asset)!="ResolveQtBootstrap.dll" ||
                (File.GetAttributes(asset)&FileAttributes.ReparsePoint)!=0)
                throw Failure("QT_BOOTSTRAP_UNVERIFIED");
            pinned=new FileStream(asset,FileMode.Open,FileAccess.Read,FileShare.Read);
            if(pinned.Length<1024 || pinned.Length>2097152) throw Failure("QT_BOOTSTRAP_UNVERIFIED");
            byte[] image=new byte[(int)pinned.Length]; int count=0;
            while(count<image.Length) {
                int read=pinned.Read(image,count,image.Length-count);
                if(read==0) throw Failure("QT_BOOTSTRAP_UNVERIFIED");
                count+=read;
            }
            if(Hash(image)!=expectedHash) throw Failure("QT_BOOTSTRAP_UNVERIFIED");
            string worker=Path.Combine(Path.GetDirectoryName(asset),"ResolveQtWorker.dll");
            if((File.GetAttributes(worker)&FileAttributes.ReparsePoint)!=0)
                throw Failure("QT_BOOTSTRAP_UNVERIFIED");
            pinnedWorker=new FileStream(worker,FileMode.Open,FileAccess.Read,FileShare.Read);
            if(pinnedWorker.Length<1024 || pinnedWorker.Length>2097152) throw Failure("QT_BOOTSTRAP_UNVERIFIED");
            using(var sha=SHA256.Create()) {
                string actual=BitConverter.ToString(sha.ComputeHash(pinnedWorker)).Replace("-", "").ToLowerInvariant();
                if(actual!=expectedWorkerHash) throw Failure("QT_BOOTSTRAP_UNVERIFIED");
            }
            // The shim has no Qt imports. Its only target-side load is this
            // pinned sibling; the target already owns its existing Qt DLLs.
            module=LoadLibraryEx(Path.GetFullPath(asset),IntPtr.Zero,0x100|0x800);
            if(module==IntPtr.Zero) throw Failure("BACKGROUND_QT_UNAVAILABLE");
            var source=Function<SourceHash>("ResolveAgentSourceSha");
            string code="";
            foreach(string name in new string[]{"BootstrapProtocol.h","ResolveQtBootstrap.cpp","ResolveQtWorker.cpp"}) {
                string body=File.ReadAllText(Path.Combine(Path.GetDirectoryName(asset),name),new UTF8Encoding(false,true));
                code+=name+"\n"+body.Replace("\r\n","\n")+"\n";
            }
            string codeHash=Hash(new UTF8Encoding(false,true).GetBytes(code));
            if(Marshal.PtrToStringAnsi(source())!=codeHash) throw Failure("QT_BOOTSTRAP_UNVERIFIED");
            prepare=Function<Prepare>("ResolveAgentPrepare");
            status=Function<Status>("ResolveAgentStatus");
            release=Function<Release>("ResolveAgentRelease");
            Export("ResolveAgentBootstrapHook");
        } catch { Dispose(); throw; }
    }

    private static string NativeCode(int code) {
        switch(-code) {
            case 10: return "PROCESS_CHANGED";
            case 11: return "BACKGROUND_QT_UNAVAILABLE";
            case 12: return "MODAL_BLOCKED";
            case 13: return "BACKGROUND_SCRIPT_ACTION_UNAVAILABLE";
            case 14: return "MENU_ITEM_AMBIGUOUS";
            case 15: return "MENU_TREE_LIMIT";
            case 16: return "BACKGROUND_QT_UI_CHANGED";
            case 17: return "BACKGROUND_FOCUS_CHANGED";
            case 18: return "BACKGROUND_ACTIVATION_GUARD_UNAVAILABLE";
            case 20: return "QT_BOOTSTRAP_CLEANUP_FAILED";
            default: return "QT_BOOTSTRAP_NATIVE_FAILED";
        }
    }

    public void PrepareHiddenAction() {
        if(disposed || preparationAttempted) throw Failure("QT_BOOTSTRAP_ALREADY_USED");
        preparationAttempted=true;
        RunNative(0);
        prepared=true;
    }

    private void RunNative(uint operation) {
        uint originalOwner;
        if(GetWindowThreadProcessId(window,out originalOwner)!=thread || originalOwner!=process)
            throw Failure("PROCESS_CHANGED");
        // Separate tickets prevent an old preparation message being accepted by
        // a later dispatch. Neither ticket nor operation is supplied over MCP.
        byte[] random=new byte[8];
        using(var rng=RandomNumberGenerator.Create()) { rng.GetBytes(random); }
        nonce=BitConverter.ToUInt64(random,0);
        if(nonce==0) nonce=1;
        if(!prepare((ulong)window.ToInt64(),process,ticks,foreground,nonce,operation))
            throw Failure("QT_BOOTSTRAP_PREPARE_REFUSED");
        armed=true;
        try {
            hook=SetWindowsHookEx(4,Export("ResolveAgentBootstrapHook"),module,thread);
            if(hook==IntPtr.Zero) throw Failure("BACKGROUND_QT_UNAVAILABLE");
            uint message=RegisterWindowMessage("ResolveAgent.FixedQtBootstrap.v2");
            if(message==0) throw Failure("BACKGROUND_QT_UNAVAILABLE");
            // Preparation cannot execute Lua. Dispatch queues the fixed Qt slot
            // once; a timeout after delivery remains uncertain until native
            // readback, even if the host cannot observe the queue acknowledgement.
            UIntPtr result;
            DispatchStarted=operation==1;
            IntPtr sent=SendMessageTimeout(window,message,new UIntPtr(nonce),
                new IntPtr(unchecked((long)~nonce)),2|0x20,timeout,out result);
            if(sent==IntPtr.Zero) throw Failure(operation==0
                ? "QT_BOOTSTRAP_PREPARE_TIMEOUT" : "QT_BOOTSTRAP_DISPATCH_TIMEOUT");
            Selection reply;
            int code=status(nonce,out reply);
            if(code<=-10) DispatchStarted=reply.ready==2;
            if(code!=3) throw Failure(code<=-10 ? NativeCode(code) : "QT_BOOTSTRAP_INVALID_REPLY");
            BlockedActivations+=reply.blocked;
            if(reply.ready!=(operation==0 ? 1 : 2)) throw Failure("QT_BOOTSTRAP_INVALID_REPLY");
        } finally { Detach(); }
    }

    private void ValidateIdentity() {
        uint mainOwner;
        if(GetWindowThreadProcessId(window,out mainOwner)!=thread || mainOwner!=process ||
            (ulong)Process.GetProcessById((int)process).StartTime.ToUniversalTime().Ticks!=ticks)
            throw Failure("PROCESS_CHANGED");
    }

    public void Invoke() {
        if(disposed || used || !prepared) throw Failure("QT_BOOTSTRAP_ALREADY_USED");
        used=true; ValidateIdentity();
        RunNative(1);
    }

    private void Detach() {
        if(hook!=IntPtr.Zero) {
            if(!UnhookWindowsHookEx(hook)) throw Failure("QT_BOOTSTRAP_CLEANUP_FAILED");
            hook=IntPtr.Zero;
        }
        if(armed) { release(nonce); armed=false; }
    }
    public void Dispose() {
        if(disposed) return;
        try { Detach(); }
        finally {
            // Keep a module whose hook could not be removed mapped until this
            // short-lived host exits; never free a live callback address.
            if(hook==IntPtr.Zero && module!=IntPtr.Zero) { FreeLibrary(module); module=IntPtr.Zero; }
            if(pinned!=null) { pinned.Dispose(); pinned=null; }
            if(pinnedWorker!=null) { pinnedWorker.Dispose(); pinnedWorker=null; }
            disposed=true;
        }
    }
}
