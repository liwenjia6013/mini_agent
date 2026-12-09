# mini_agent workspace folder picker (Windows).
# Modern IFileOpenDialog (FOS_PICKFOLDERS) instead of the old FolderBrowserDialog, which
# enumerates the whole shell namespace tree and stalls on mapped/disconnected network drives.
#
# Run standalone to test:   pwsh -File pick_folder.ps1   (or powershell -File pick_folder.ps1)
# Output: base64(UTF-8) of the chosen path on stdout (pure ASCII), or nothing on cancel.
# Exit code: 0 = picked or cancelled; non-zero = error.
$ErrorActionPreference = 'Stop'

# The dialog is COM; STA makes it host reliably (required by both PowerShell 5.1 and 7.x).
Add-Type -AssemblyName System.Windows.Forms

$csharp = @'
using System;
using System.Runtime.InteropServices;
using System.Windows.Forms;

// IFileOpenDialog wrapper. The modern Vista+ folder picker (FOS_PICKFOLDERS) opens fast and
// does NOT walk the whole shell tree — the old FolderBrowserDialog stalled on slow/network
// drives. The dialog itself is pure COM interop (mscorlib), so it works on 5.1 and 7.x alike.
public class FolderPickerDialog
{
    public string Description { get; set; }
    public string SelectedPath { get; private set; }

    public DialogResult ShowDialog(IWin32Window owner)
    {
        const uint FOS_PICKFOLDERS = 0x00000020;
        const uint FOS_FORCEFILESYSTEM = 0x00000040;
        const uint SIGDN_FILESYSPATH = 0x80058000;
        var clsid = new Guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7");

        var dialog = (IFileOpenDialog)Activator.CreateInstance(Type.GetTypeFromCLSID(clsid));
        dialog.SetOptions(FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM);
        if (!string.IsNullOrEmpty(Description))
            dialog.SetTitle(Description);

        IntPtr ownerHwnd = (owner != null) ? owner.Handle : IntPtr.Zero;
        if (dialog.Show(ownerHwnd) != 0)  // cancelled (HRESULT_FROM_WIN32(ERROR_CANCELLED))
        {
            Marshal.ReleaseComObject(dialog);
            return DialogResult.Cancel;
        }

        IntPtr itemPtr;
        if (dialog.GetResult(out itemPtr) != 0 || itemPtr == IntPtr.Zero)
        {
            Marshal.ReleaseComObject(dialog);
            return DialogResult.Cancel;
        }

        IShellItem item = (IShellItem)Marshal.GetObjectForIUnknown(itemPtr);
        IntPtr namePtr;
        item.GetDisplayName(SIGDN_FILESYSPATH, out namePtr);
        SelectedPath = Marshal.PtrToStringUni(namePtr);
        Marshal.FreeCoTaskMem(namePtr);
        Marshal.ReleaseComObject(item);
        Marshal.ReleaseComObject(dialog);
        return DialogResult.OK;
    }

    [ComImport, Guid("42F85136-DB7E-439C-85F1-E4075D135FC8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IFileOpenDialog
    {
        [PreserveSig] int Show(IntPtr parent);
        int SetFileTypes(uint cFileTypes, IntPtr rgFilterSpec);
        int SetFileTypeIndex(uint iFileType);
        int GetFileTypeIndex(out uint piFileType);
        int Advise(IntPtr pfde, out uint pdwCookie);
        int Unadvise(uint dwCookie);
        int SetOptions(uint fos);
        int GetOptions(out uint pfos);
        int SetDefaultFolder(IntPtr psi);
        int SetFolder(IntPtr psi);
        int GetFolder(out IntPtr ppsi);
        int GetCurrentSelection(out IntPtr ppsi);
        int SetFileName(string pszName);
        int GetFileName(out IntPtr pszName);
        int SetTitle(string pszTitle);
        int SetOkButtonLabel(string pszText);
        int SetFileNameLabel(string pszLabel);
        [PreserveSig] int GetResult(out IntPtr ppsi);
        int AddPlace(IntPtr psi, int fdap);
        int SetDefaultExtension(string pszDefaultExtension);
        int Close(int hr);
        int SetClientGuid(ref Guid guid);
        int ClearClientData();
        int SetFilter(IntPtr pFilter);
        int GetResults(out IntPtr ppenum);
        int GetSelectedItems(out IntPtr ppsai);
    }

    [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellItem
    {
        int BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
        int GetParent(out IntPtr ppsi);
        int GetDisplayName(uint sigdn, out IntPtr ppszName);
        int GetAttributes(uint sfgaoMask, out uint psfgaoAttribs);
        int Compare(IntPtr psi, uint hint, out int piOrder);
    }
}
'@

Add-Type -TypeDefinition $csharp -ReferencedAssemblies System.Windows.Forms

$d = New-Object FolderPickerDialog
$d.Description = 'Choose a workspace'

# Invisible topmost owner. An ownerless dialog lands wherever the z-order puts a process with
# no visible window — a background HTTP server cannot claim the foreground, so the dialog
# sometimes opened behind the browser. TopMost on the owner carries through ShowDialog($o).
$o = New-Object System.Windows.Forms.Form
$o.TopMost = $true
$o.ShowInTaskbar = $false
$o.FormBorderStyle = 'None'
$o.Opacity = 0
$o.StartPosition = 'CenterScreen'
$o.Show()

$r = $d.ShowDialog($o)
$o.Close()

if ($r -eq 'OK') {
    # base64(UTF-8) is pure ASCII: neither the console code page nor a UTF-8 BOM can corrupt
    # the path. (Writing UTF-8 via [Text.Encoding]::UTF8 would prepend a BOM; U+FEFF is not
    # whitespace, so .strip() keeps it and the folder reads as "Not a directory".)
    [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($d.SelectedPath))
}
