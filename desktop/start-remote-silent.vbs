' BotHeart silent launcher for Windows shortcut (no cmd / PowerShell console window).
' Usage: wscript.exe "D:\BotHeart\desktop\start-remote-silent.vbs" [args passed to start-remote.ps1]

Option Explicit

Dim fso, shell, scriptDir, psScript, exePath
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
psScript = fso.BuildPath(scriptDir, "start-remote.ps1")
exePath = fso.BuildPath(scriptDir, "dist\BotHeart.exe")

If Not fso.FileExists(psScript) Then
    MsgBox "Missing launcher script:" & vbCrLf & psScript, vbCritical, "BotHeart"
    WScript.Quit 1
End If

Function IsSafeSwitch(ByVal s)
    Dim re
    Set re = New RegExp
    re.Pattern = "^-[A-Za-z][A-Za-z0-9_]*$"
    re.IgnoreCase = True
    IsSafeSwitch = re.Test(s)
End Function

Function CmdQuote(ByVal s)
    ' Quote per Windows CommandLineToArgvW rules; reject control characters (CR/LF/NUL).
    If InStr(s, vbCr) > 0 Or InStr(s, vbLf) > 0 Or InStr(s, Chr(0)) > 0 Then
        MsgBox "Invalid control character in launch argument.", vbCritical, "BotHeart"
        WScript.Quit 1
    End If
    Dim out, idx, ch, backslashes
    out = """"
    backslashes = 0
    For idx = 1 To Len(s)
        ch = Mid(s, idx, 1)
        If ch = "\" Then
            backslashes = backslashes + 1
        ElseIf ch = """" Then
            out = out & String(backslashes * 2 + 1, "\") & """"
            backslashes = 0
        Else
            If backslashes > 0 Then
                out = out & String(backslashes, "\")
                backslashes = 0
            End If
            out = out & ch
        End If
    Next
    If backslashes > 0 Then
        out = out & String(backslashes * 2, "\")
    End If
    CmdQuote = out & """"
End Function

Dim psArgs, i, arg, hasExePath
psArgs = ""
hasExePath = False
For i = 0 To WScript.Arguments.Count - 1
    arg = WScript.Arguments(i)
    If LCase(arg) = "-exepath" Then hasExePath = True
    If Left(arg, 1) = "-" Then
        If Not IsSafeSwitch(arg) Then
            MsgBox "Invalid launch switch rejected: " & arg, vbCritical, "BotHeart"
            WScript.Quit 1
        End If
        psArgs = psArgs & " " & arg
    Else
        psArgs = psArgs & " " & CmdQuote(arg)
    End If
Next
If Not hasExePath Then
    psArgs = " -ExePath " & CmdQuote(exePath) & psArgs
End If

Dim psExe, cmd, rc
psExe = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe")
If Not fso.FileExists(psExe) Then
    MsgBox "Windows PowerShell not found: " & psExe, vbCritical, "BotHeart"
    WScript.Quit 1
End If
cmd = CmdQuote(psExe) & " -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File " & CmdQuote(psScript) & psArgs

rc = shell.Run(cmd, 0, True)

If rc <> 0 Then
    MsgBox "BotHeart failed to start (exit " & CStr(rc) & "). Please run start-remote.ps1 in PowerShell for details.", vbExclamation, "BotHeart"
End If

WScript.Quit rc
