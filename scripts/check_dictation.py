"""Smoke test Windows Mandarin SAPI against an in-memory silent stream and emulated text.

No microphone, keyboard injection, real desktop input, client startup or cloud model.
"""
from array import array
from pathlib import Path
import statistics
import sys
import threading
import time
from unittest.mock import patch


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import comtypes.client as client
    from src.safety.resources import available_mb, MIN_AVAILABLE_MB
    from src.ui.voice_input import listen

    def trial(mode):
        if available_mb() < MIN_AVAILABLE_MB:
            raise RuntimeError("Insufficient memory")
        start = time.perf_counter()
        stream = client.CreateObject("SAPI.SpMemoryStream")
        stream.Format.Type = 18  # SAFT16kHz16BitMono
        stream.SetData(array("B", [0]) * 64000)
        stream.Seek(0, 0)
        engine = client.CreateObject("SAPI.SpInprocRecognizer")
        stop = threading.Event()
        started = []

        def factory(name, *args, **kwargs):
            return {"SAPI.SpInprocRecognizer": engine, "SAPI.SpMMAudioIn": stream}[name]

        def ready():
            started.append((time.perf_counter() - start) * 1000)
            if mode == "cancel":
                stop.set()
            elif mode == "simulate":
                engine.EmulateRecognition("打开计算器")

        with patch.object(client, "CreateObject", new=factory):
            text, error = listen(stop, lambda: "" if available_mb() >= MIN_AVAILABLE_MB else "low_ram", ready)
        if (len(started) != 1 or text != ("打开计算器" if mode == "simulate" else "")
                or bool(error) != (mode != "simulate") or (mode == "cancel" and not stop.is_set())):
            raise RuntimeError(f"Failed SAPI {mode} check. {error}")
        return round(started[0], 2)

    samples = [trial("simulate") for _ in range(5)]
    trial("cancel")
    trial("silence")
    print("Windows SAPI simulation passed. No microphone used.")
    print("First stream ready (ms)", samples[0], "warm median (ms)", statistics.median(samples[1:]))


if __name__ == "__main__":
    main()
