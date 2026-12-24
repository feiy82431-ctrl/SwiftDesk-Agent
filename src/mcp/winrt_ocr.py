"""Persistent Windows native WinRT OCR helper (zh-Hans-CN / en-US).

Uses a single long-lived PowerShell 5.1 WinRT worker process so WinRT assemblies
load once (~400ms cold), and every subsequent local OCR call completes in ~60-120ms
with zero external model downloads.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

_PS_WORKER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($op, $resultType) {
  $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
  $task.Wait() | Out-Null
  return $task.Result
}

$langZh = New-Object Windows.Globalization.Language('zh-Hans-CN')
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langZh)
if ($null -eq $engine) {
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}

Write-Output '{"ready":true}'
[Console]::Out.Flush()

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $line = $line.Trim()
  if ($line.Length -eq 0) { continue }
  try {
    $req = $line | ConvertFrom-Json
    $imgPath = [string]$req.path
    $file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imgPath)) ([Windows.Storage.StorageFile])
    $stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $ocrRes = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $stream.Dispose()
    $linesOut = @()
    foreach ($ln in $ocrRes.Lines) {
      $minX = 999999; $minY = 999999; $maxX = 0; $maxY = 0
      foreach ($w in $ln.Words) {
        $r = $w.BoundingRect
        if ($r.X -lt $minX) { $minX = $r.X }
        if ($r.Y -lt $minY) { $minY = $r.Y }
        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
      }
      if ($minX -eq 999999) { $minX = 0; $minY = 0 }
      $linesOut += [pscustomobject]@{
        text = $ln.Text
        bbox = @([int][math]::Round($minX), [int][math]::Round($minY), [int][math]::Round($maxX - $minX), [int][math]::Round($maxY - $minY))
      }
    }
    $out = [pscustomobject]@{ ok = $true; text = $ocrRes.Text; lines = $linesOut } | ConvertTo-Json -Depth 5 -Compress
    Write-Output $out
  } catch {
    $err = [pscustomobject]@{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress
    Write-Output $err
  }
  [Console]::Out.Flush()
}
"""


class WinRtOcrClient:
    """Thread-safe persistent WinRT OCR worker client."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS_WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        assert self._proc.stdout
        ready_line = self._proc.stdout.readline().strip()
        if '"ready":true' not in ready_line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"WinRT OCR worker failed to start: {ready_line} | {err[:300]}")

    def recognize(self, image_path: str | Path, offset_x: int = 0, offset_y: int = 0) -> dict:
        t0 = time.perf_counter()
        abs_path = str(Path(image_path).resolve())
        with self._lock:
            self._ensure_started()
            assert self._proc and self._proc.stdin and self._proc.stdout
            self._proc.stdin.write(json.dumps({"path": abs_path}, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
            resp_line = self._proc.stdout.readline().strip()
        data = json.loads(resp_line) if resp_line else {"ok": False, "error": "empty OCR response"}
        if data.get("ok"):
            lines = data.get("lines") or []
            if isinstance(lines, dict):
                lines = [lines]
            norm_lines = []
            for ln in lines:
                bx, by, bw, bh = ln.get("bbox", [0, 0, 0, 0])
                norm_lines.append({
                    "text": ln.get("text", ""),
                    "bbox_image": [bx, by, bw, bh],
                    "bbox_screen": [bx + offset_x, by + offset_y, bw, bh],
                })
            data["lines"] = norm_lines
        data["ocr_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return data

    def close(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.close()
                    self._proc.wait(timeout=3)
                except Exception:
                    self._proc.kill()
            self._proc = None
