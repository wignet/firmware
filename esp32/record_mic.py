#!/usr/bin/env python3
"""Record a Wignet's microphones over the USB bench console (`rec`).

    python record_mic.py out.wav --seconds 5

Writes out.wav (all channels) and out.mic1.wav, out.mic2.wav... (one each),
and prints the board's levels. Needs pyserial and a build with
WIGNET_HAS_MIC (the round 1.85B, docs/lcd_185.md).
"""

import argparse
import base64
import glob
import struct
import sys
import time
import wave

import serial


def first_port():
    ports = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/cu.usbmodem*"))
    if not ports:
        sys.exit("no USB serial port found")
    return ports[0]


def write_wav(path, frames, rate, channels):
    with wave.open(path, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(frames)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", help="WAV file to write")
    parser.add_argument("--seconds", type=int, default=5, help="1-10 (default 5)")
    parser.add_argument("--port", help="serial port (default: the first USB modem)")
    args = parser.parse_args()

    port = serial.Serial(args.port or first_port(), 115200, timeout=1)
    time.sleep(0.3)
    port.reset_input_buffer()
    port.write(f"rec {args.seconds}\n".encode())

    chunks, length, rate, channels = {}, None, None, 2
    deadline = time.time() + args.seconds + 60
    while time.time() < deadline:
        line = port.readline().decode(errors="replace").rstrip("\r\n")
        if not line:
            continue
        if line.startswith("[bench]"):
            print(line)
            if "error" in line:
                sys.exit(1)
        elif line.startswith("[rec] begin"):
            _, _, size, rate, channels = line.split()
            length, rate, channels = int(size), int(rate), int(channels)
        elif line == "[rec] end":
            break
        elif line.startswith("[rec] ") and length is not None:
            # "[rec] <offset> <base64>": a log line from another task may cut one.
            try:
                offset, text = line[6:].split(" ", 1)
                chunks[int(offset)] = base64.b64decode(text, validate=True)
            except ValueError:
                pass
    else:
        sys.exit("timed out waiting for the recording")

    if length is None:
        sys.exit("no recording received")
    data = bytearray(length)
    missing = 0
    for at in range(0, length, 3000):
        chunk = chunks.get(at)
        if chunk is None or len(chunk) != min(3000, length - at):
            missing += min(3000, length - at)
        else:
            data[at:at + len(chunk)] = chunk
    if missing:
        print(f"warning: {missing} bytes lost in transfer, left silent")
    data = bytes(data)
    write_wav(args.out, data, rate, channels)
    samples = struct.unpack(f"<{len(data) // 2}h", data)
    stem = args.out[:-4] if args.out.lower().endswith(".wav") else args.out
    for ch in range(channels):
        mono = struct.pack(f"<{len(samples) // channels}h", *samples[ch::channels])
        write_wav(f"{stem}.mic{ch + 1}.wav", mono, rate, 1)
    step = rate // 2
    for ch in range(channels):
        levels = []
        own = samples[ch::channels]
        for i in range(0, len(own) - step + 1, step):
            part = own[i:i + step]
            levels.append(int((sum(v * v for v in part) / len(part)) ** 0.5))
        print(f"mic{ch + 1} rms per 0.5 s: {levels}")
    print(f"wrote {args.out} and {stem}.mic1-{channels}.wav "
          f"({len(data) // (2 * channels) / rate:.1f} s at {rate} Hz)")


if __name__ == "__main__":
    main()
