# 拉取 Android 离线唤醒词依赖（Sherpa-ONNX AAR + WenetSpeech 3.3M int8 KWS 模型）
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
New-Item -ItemType Directory -Force "$root\client\libs" | Out-Null
New-Item -ItemType Directory -Force "$root\client\assets\kws" | Out-Null
New-Item -ItemType Directory -Force "$root\.tmp\kws-pkg" | Out-Null

$aar = "$root\client\libs\sherpa-onnx-static-link-onnxruntime-2.0.4.aar"
if (-not (Test-Path $aar)) {
    Invoke-WebRequest -Uri 'https://github.com/k2-fsa/sherpa-onnx/releases/download/v2.0.4/sherpa-onnx-static-link-onnxruntime-2.0.4.aar' -OutFile $aar
}

$tar = "$root\.tmp\kws-pkg\sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2"
if (-not (Test-Path $tar)) {
    Invoke-WebRequest -Uri 'https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2' -OutFile $tar
}
tar -xjf $tar -C "$root\.tmp\kws-pkg"
$src = "$root\.tmp\kws-pkg\sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
Copy-Item "$src\encoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx" "$root\client\assets\kws\encoder.int8.onnx" -Force
Copy-Item "$src\decoder-epoch-99-avg-1-chunk-16-left-64.int8.onnx" "$root\client\assets\kws\decoder.int8.onnx" -Force
Copy-Item "$src\joiner-epoch-99-avg-1-chunk-16-left-64.int8.onnx" "$root\client\assets\kws\joiner.int8.onnx" -Force
Copy-Item "$src\tokens.txt" "$root\client\assets\kws\tokens.txt" -Force

New-Item -ItemType Directory -Force "$root\client\assets\asr" | Out-Null
New-Item -ItemType Directory -Force "$root\.tmp\asr-pkg" | Out-Null
$asrTar = "$root\.tmp\asr-pkg\sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01.tar.bz2"
if (-not (Test-Path $asrTar)) {
    curl.exe -fSL --retry 3 -o $asrTar 'https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01.tar.bz2'
}
tar -xjf $asrTar -C "$root\.tmp\asr-pkg"
$asrSrc = "$root\.tmp\asr-pkg\sherpa-onnx-streaming-zipformer-small-ctc-zh-int8-2025-04-01"
Copy-Item "$asrSrc\model.int8.onnx" "$root\client\assets\asr\model.int8.onnx" -Force
Copy-Item "$asrSrc\tokens.txt" "$root\client\assets\asr\tokens.txt" -Force
Write-Host "KWS + Streaming ASR assets ready."
