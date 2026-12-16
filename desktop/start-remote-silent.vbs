' BotHeart silent launcher for Windows shortcut (no cmd / PowerShell console window).
' Usage: wscript.exe "D:\BotHeart\desktop\start-remote-silent.vbs" [args passed to start-remote.ps1]

Option Explicit

Function PsQuote(ByVal s)
    PsQuote = "'" & Replace(s, "'", "''") & "'"
End Function

Function ReadUtf8File(ByVal path)
    On Error Resume Next
    Dim stm
    Set stm = CreateObject("ADODB.Stream")
    stm.Type = 2
    stm.Charset = "utf-8"
    stm.Open
    stm.LoadFromFile path
    ReadUtf8File = stm.ReadText(-1)
    stm.Close
    If Err.Number <> 0 Then
        Err.Clear
        ReadUtf8File = ""
    End If
End Function

Dim fso, shell, scriptDir, psScript, exePath, logPath
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
psScript = fso.BuildPath(scriptDir, "start-remote.ps1")
exePath = fso.BuildPath(scriptDir, "dist\BotHeart.exe")
logPath = fso.BuildPath(fso.GetSpecialFolder(2), "botheart-launch-" & Replace(fso.GetTempName(), ".tmp", "") & ".log")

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
    CmdQuote = """" & Replace(s, """", "\""") & """"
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

Dim cmd, rc
cmd = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File " & CmdQuote(psScript) & psArgs

rc = shell.Run(cmd, 0, True)

If rc <> 0 Then
    MsgBox "BotHeart failed to start (exit " & CStr(rc) & "). Please run start-remote.ps1 in PowerShell for details.", vbExclamation, "BotHeart"
End If

WScript.Quit rc
