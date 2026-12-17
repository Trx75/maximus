#Requires -Version 5.1
<#
.SYNOPSIS
    Which capture device Windows itself considers the default, by name.

.DESCRIPTION
    The pipeline has to hand ffmpeg a device name, and until now an empty
    [voice].capture_device meant "take whatever ffmpeg lists first". That is ffmpeg's
    ordering, not the user's: someone who picks a different microphone in Windows settings
    would keep getting the one dshow happened to enumerate first, and nothing in the UI would
    say so.

    This host asks the operating system instead. It is a probe, not a capture path: it opens
    no microphone and plays no audio, it only reads the endpoint mapper.

    WHY THIS IS NOT A SHELL ONE-LINER. There is no cmdlet for audio endpoints, so the answer
    comes from the COM endpoint mapper. Every number in the interop block below was read out
    of the Windows SDK headers installed on this machine
    (10.0.26100.0\um\mmdeviceapi.h, um\propsys.h, um\functiondiscoverykeys_devpkey.h) rather
    than recalled, because two of them were wrong when recalled:

      * IMMDeviceEnumerator is {A95664D2-9614-4F35-A746-DE8DB63617E6}. The value commonly
        quoted on the internet ({A8709451-…}) is answered here with E_NOINTERFACE — measured,
        both through the CLR and by calling CoCreateInstance directly against MMDevApi.dll.
      * IPropertyStore's second vtable slot is GetAt, not GetValue. Declaring GetValue in
        slot 2 calls GetAt with the wrong arguments.

    The enumerator is also created from its CLSID rather than from `new` on the imported
    class: an instance built from the managed class is a callable wrapper that does not
    answer QueryInterface for the interface (measured: 0x80004002).

.OUTPUT (the Python side depends on it; see voice/availability.py)
    stdout, exactly one JSON line:
        {"ok":true,"default":"Microphone (USB 2.0 Camera)","id":"{0.0.1.00000000}.{…}",
         "roles":{"console":"…","multimedia":"…","communications":"…"},
         "endpoints":["Microphone (USB 2.0 Camera)","Microphone (NVIDIA Broadcast)"]}
        {"ok":false,"code":"no_enumerator"|"no_default"|"…","detail":"…"}
    stderr: diagnostics only. Never parsed.

    "No default" is a real answer and is reported as one; a caller that treated it as
    "the first device" would be guessing while claiming to have asked.
#>
[CmdletBinding()]
param(
    # Ask for the endpoint Windows picked for each role instead of stopping at the first
    # answer. The three roles disagree on machines that route communications somewhere else,
    # and the disagreement is worth seeing rather than hiding behind one number.
    [switch]$AllRoles
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Write-Json($object) {
    ConvertTo-Json -InputObject $object -Compress
}

$source = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

namespace MaximusVoice
{
    [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
    class MMDeviceEnumeratorComObject { }

    [ComImport, Guid("D666063F-1587-4E43-81F1-B948E807363F"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDevice
    {
        [PreserveSig]
        int Activate(ref Guid iid, int clsCtx, IntPtr activationParams, out IntPtr iface);
        [PreserveSig]
        int OpenPropertyStore(int access, out IPropertyStore store);
        [PreserveSig]
        int GetId([MarshalAs(UnmanagedType.LPWStr)] out string id);
        [PreserveSig]
        int GetState(out int state);
    }

    [ComImport, Guid("0BD7A1BE-7A1A-44DB-8397-CC5392387B5E"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDeviceCollection
    {
        [PreserveSig]
        int GetCount(out int count);
        [PreserveSig]
        int Item(int index, out IMMDevice device);
    }

    [ComImport, Guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore
    {
        [PreserveSig]
        int GetCount(out int count);
        [PreserveSig]
        int GetAt(int index, out PropertyKey key);
        [PreserveSig]
        int GetValue([In] ref PropertyKey key, [Out] PropVariant value);
        [PreserveSig]
        int SetValue([In] ref PropertyKey key, [In] PropVariant value);
        [PreserveSig]
        int Commit();
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PropertyKey
    {
        public Guid fmtid;
        public uint pid;
    }

    // PROPVARIANT, leading fields only: the type tag plus six reserved bytes, then the union.
    // Declared as a class so the marshaller passes it by pointer, which is what GetValue
    // writes through. Only VT_LPWSTR is read; anything else is reported, not coerced.
    [StructLayout(LayoutKind.Sequential)]
    class PropVariant
    {
        public ushort vt;
        public ushort wReserved1;
        public ushort wReserved2;
        public ushort wReserved3;
        public IntPtr p1;
        public IntPtr p2;
    }

    [ComImport, Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown),
     CoClass(typeof(MMDeviceEnumeratorComObject))]
    interface IMMDeviceEnumerator
    {
        [PreserveSig]
        int EnumAudioEndpoints(int dataFlow, int stateMask, out IMMDeviceCollection collection);
        [PreserveSig]
        int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice device);
        [PreserveSig]
        int GetDevice([MarshalAs(UnmanagedType.LPWStr)] string id, out IMMDevice device);
        [PreserveSig]
        int RegisterEndpointNotificationCallback(IntPtr client);
        [PreserveSig]
        int UnregisterEndpointNotificationCallback(IntPtr client);
    }

    public static class Endpoints
    {
        // DEVICE_STATE_ACTIVE
        const int Active = 0x1;
        // eCapture
        const int Capture = 1;

        public class Result
        {
            public string name;
            public string id;
            public string error;
        }

        static IMMDeviceEnumerator Enumerator()
        {
            Type t = Type.GetTypeFromCLSID(new Guid("BCDE0395-E52F-467C-8E3D-C4579291692E"));
            if (t == null) { return null; }
            return (IMMDeviceEnumerator)Activator.CreateInstance(t);
        }

        static string FriendlyName(IMMDevice device, out string id, out string error)
        {
            id = null;
            error = null;
            IPropertyStore store;
            int hr = device.OpenPropertyStore(0 /* STGM_READ */, out store);
            if (hr != 0) { error = "OpenPropertyStore hr=0x" + hr.ToString("X8"); return null; }

            // PKEY_Device_FriendlyName
            PropertyKey key = new PropertyKey
            {
                fmtid = new Guid("a45c254e-df1c-4efd-8020-67d146a850e0"),
                pid = 14
            };
            PropVariant value = new PropVariant();
            hr = store.GetValue(ref key, value);
            if (hr != 0) { error = "GetValue hr=0x" + hr.ToString("X8"); return null; }
            if (value.vt != 31 /* VT_LPWSTR */ || value.p1 == IntPtr.Zero)
            {
                error = "friendly name came back as VT " + value.vt;
                return null;
            }
            string name = Marshal.PtrToStringUni(value.p1);
            device.GetId(out id);
            return name;
        }

        public static Result DefaultEndpoint(int role, out string error)
        {
            error = null;
            Result result = new Result();
            IMMDeviceEnumerator enumerator = Enumerator();
            if (enumerator == null) { error = "no enumerator (CLSID not registered)"; return result; }

            IMMDevice device;
            int hr = enumerator.GetDefaultAudioEndpoint(Capture, role, out device);
            if (hr != 0)
            {
                // 0x80070490 = the role has no default endpoint. Not an unexpected state:
                // a machine with microphones can still have none chosen for a role.
                error = "GetDefaultAudioEndpoint hr=0x" + hr.ToString("X8");
                return result;
            }
            string id;
            result.name = FriendlyName(device, out id, out error);
            result.id = id;
            return result;
        }

        public static List<string> CaptureEndpoints(out string error)
        {
            error = null;
            var names = new List<string>();
            IMMDeviceEnumerator enumerator = Enumerator();
            if (enumerator == null) { error = "no enumerator (CLSID not registered)"; return names; }

            IMMDeviceCollection collection;
            int hr = enumerator.EnumAudioEndpoints(Capture, Active, out collection);
            if (hr != 0) { error = "EnumAudioEndpoints hr=0x" + hr.ToString("X8"); return names; }

            int count;
            hr = collection.GetCount(out count);
            if (hr != 0) { error = "GetCount hr=0x" + hr.ToString("X8"); return names; }

            for (int i = 0; i < count; i += 1)
            {
                IMMDevice device;
                hr = collection.Item(i, out device);
                if (hr != 0) { continue; }
                string id;
                string unused;
                string name = FriendlyName(device, out id, out unused);
                if (name != null) { names.Add(name); }
            }
            return names;
        }
    }
}
'@

try {
    Add-Type -TypeDefinition $source -Language CSharp
}
catch {
    Write-Json @{ ok = $false; code = 'interop_unavailable'; detail = $_.Exception.Message }
    exit 2
}

$roles = @{ console = 0; multimedia = 1; communications = 2 }
$chosen = $null
$chosenRole = $null
$roleNames = [ordered]@{}
$lastError = $null

# eConsole is what the Windows settings page calls "Default", so it is asked for first;
# eMultimedia and eCommunications are the fallbacks a machine might actually answer.
$order = if ($AllRoles) { @('console', 'multimedia', 'communications') } else { @('console', 'multimedia') }
foreach ($name in $order) {
    # Not `$error`: that is a PowerShell automatic variable and cannot be reassigned
    # (measured: VariableNotWritable, which killed the host before it printed anything).
    $roleError = $null
    $result = [MaximusVoice.Endpoints]::DefaultEndpoint($roles[$name], [ref]$roleError)
    if ($result.name) {
        $roleNames[$name] = $result.name
        if (-not $chosen) { $chosen = $result.name; $chosenRole = $name; $chosenId = $result.id }
    }
    elseif ($roleError) { $lastError = $roleError }
}

$endpointError = $null
$endpoints = [MaximusVoice.Endpoints]::CaptureEndpoints([ref]$endpointError)

if (-not $chosen) {
    # Reported as a failure to find a default, never as "so use the first one": the caller
    # already has ffmpeg's list and can make that choice knowingly.
    Write-Json @{
        ok        = $false
        code      = $(if ($endpointError) { 'no_enumerator' } else { 'no_default' })
        detail    = $(if ($lastError) { $lastError } else { $endpointError })
        endpoints = @($endpoints)
    }
    exit 1
}

Write-Json @{
    ok        = $true
    default   = $chosen
    role      = $chosenRole
    id        = $chosenId
    roles     = $roleNames
    endpoints = @($endpoints)
}
exit 0
