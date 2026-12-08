param([string]$ExpectedAccount)
$ErrorActionPreference='Stop'
$identity=[Security.Principal.WindowsIdentity]::GetCurrent()
if (-not ([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Optional autologon requires a lab administrator. Install the normal interactive task without -AutoLogon or use the approved school provisioning policy.'
}
Write-Warning 'Autologon opens a desktop after reboot. Local administrators can recover the LSA secret. Use a dedicated non-admin lab account approved by IT.'
$target=Get-Credential -Message 'Dedicated non-admin account for automatic sign-in'
if (-not $target) { throw 'No credential supplied' }
$nt=$target.GetNetworkCredential()
if ($ExpectedAccount -and $target.UserName -ne $ExpectedAccount) {
    throw 'Credential differs from the intended interactive task account.'
}
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class FarmLogonSecret {
 [StructLayout(LayoutKind.Sequential)] struct Attributes {
   public int Length; public IntPtr Root,Name; public uint Flags; public IntPtr Descriptor,Quality;
 }
 [StructLayout(LayoutKind.Sequential)] struct StringRef {
   public ushort Length,Max; public IntPtr Buffer;
 }
 [DllImport("advapi32.dll")] static extern uint LsaOpenPolicy(IntPtr n,ref Attributes a,uint access,out IntPtr handle);
 [DllImport("advapi32.dll")] static extern uint LsaStorePrivateData(IntPtr handle,ref StringRef name,ref StringRef value);
 [DllImport("advapi32.dll")] static extern uint LsaClose(IntPtr handle);
 public static void Store(System.Security.SecureString pass) {
   var a=new Attributes(); a.Length=Marshal.SizeOf(typeof(Attributes)); IntPtr h;
   uint rc=LsaOpenPolicy(IntPtr.Zero,ref a,0x20,out h);
   if(rc!=0) throw new Exception("LsaOpenPolicy: "+rc);
   var key=new StringRef(); var v=new StringRef();
   try {
     string name="DefaultPassword"; key.Buffer=Marshal.StringToHGlobalUni(name);
     key.Length=(ushort)(name.Length*2); key.Max=(ushort)(key.Length+2);
     v.Buffer=Marshal.SecureStringToGlobalAllocUnicode(pass); v.Length=(ushort)(pass.Length*2); v.Max=(ushort)(v.Length+2);
     rc=LsaStorePrivateData(h,ref key,ref v); if(rc!=0) throw new Exception("LsaStorePrivateData: "+rc);
   } finally { if(v.Buffer!=IntPtr.Zero) Marshal.ZeroFreeGlobalAllocUnicode(v.Buffer); Marshal.FreeHGlobal(key.Buffer); LsaClose(h); }
 }
}
'@
[FarmLogonSecret]::Store($target.Password)
$win='HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
Set-ItemProperty $win DefaultUserName $nt.UserName
Set-ItemProperty $win DefaultDomainName $nt.Domain
Set-ItemProperty $win AutoAdminLogon '1'
