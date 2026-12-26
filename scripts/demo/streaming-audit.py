#!/usr/bin/env python3
"""Streaming audit for the screen-reader use case.

For each voice, speaks a multi-sentence <mark>-tagged utterance through
sd_voicegarden-spd directly and measures:
  - TTFA: time from text-sent to first audio frame (cold and warm)
  - chunk spread: first->last audio frame arrival (streaming evidence)
  - word marks: count/order and their arrival spread
Then a STOP test: start a long utterance, STOP mid-flight, measure how
quickly output halts and whether the next utterance works cleanly.
"""
import os
import re
import subprocess
import sys
import time

MOD = os.environ.get(
    "VGSPD_MODULE",
    os.path.expanduser("~/.local/libexec/speech-dispatcher-modules/sd_voicegarden-spd"),
)

SENTENCES = [
    "First sentence arrives quickly.",
    "Second sentence follows right behind it.",
    "Third and final sentence brings the utterance to an end.",
]
TEXT = " ".join(SENTENCES)
WORDS = []
for s in SENTENCES:
    WORDS.extend(s.split())
parts = []
i = 0
for s in SENTENCES:
    for w in s.split():
        parts.append(f"<mark name=\"w{i}\"/>{w}")
        i += 1
    parts.append("<mark name=\"sep\"/>")
SSML = "<speak>" + " ".join(parts) + "</speak>"


class Module:
    def __init__(self):
        self.p = subprocess.Popen(
            [MOD], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(os.environ, HOME=os.path.expanduser("~")),
        )
        self.send("INIT")
        self.read_reply()

    def send(self, line):
        self.p.stdin.write(line.encode() + b"\n")
        self.p.stdin.flush()

    def read_reply(self):
        line = self.p.stdout.readline().decode(errors="replace").rstrip()
        while len(line) > 3 and line[3] == "-":
            nxt = self.p.stdout.readline().decode(errors="replace").rstrip()
            line += "\n" + nxt
            if not (len(nxt) > 3 and nxt[3] == "-"):
                break
        return line

    def set_voice(self, voice):
        self.send("SET")
        self.p.stdin.write(
            f"rate=0\npitch=0\nvolume=0\nlanguage=en\nsynthesis_voice={voice}\n.\n".encode()
        )
        self.p.stdin.flush()
        self.read_reply()
        self.read_reply()

    def speak(self, ssml, stop_after=None):
        """Speak; if stop_after (seconds after first audio), send STOP.
        Returns dict of timings."""
        self.send("SPEAK")
        ack = self.read_reply()
        t0 = time.time()
        self.p.stdin.write(ssml.encode() + b"\n.\n")
        self.p.stdin.flush()

        res = {"sent": t0, "ok200": None, "first_audio": None, "last_audio": None,
               "frames": 0, "bytes": 0, "marks": [], "end": None, "stop_sent": None,
               "stop_effective": None}
        mark_re = re.compile(r"^700-(\S+)$")
        word_idx = 0
        while True:
            if stop_after is not None and res["first_audio"] is not None \
                    and res["stop_sent"] is None \
                    and time.time() - res["first_audio"] >= stop_after:
                self.send("STOP")
                res["stop_sent"] = time.time()
            line = self.p.stdout.readline()
            if not line:
                break
            now = time.time()
            if line.startswith(b"705-"):
                if line.startswith(b"705-AUDIO"):
                    framed = line[len(b"705-AUDIO\x00"):-1]
                    res["bytes"] += len(framed)
                    res["frames"] += 1
                    if res["first_audio"] is None:
                        res["first_audio"] = now
                    res["last_audio"] = now
                    if res["stop_sent"] is not None and res["stop_effective"] is None:
                        # frame arrived after STOP: measure until frames stop
                        pass
                    self.p.stdout.readline()  # trailing "705 AUDIO"
                    continue
                continue
            s = line.decode(errors="replace").strip()
            if not s:
                continue
            if s == "200 OK SPEAKING":
                res["ok200"] = now
            elif s == "702 END" or s.startswith("703"):
                res["end"] = now
                break
            elif s.startswith("301"):
                res["error"] = s
                res["end"] = now
                break
            else:
                m = mark_re.match(s)
                if m and not s.endswith("INDEX MARK"):
                    name = m.group(1)
                    if name[1:].isdigit():
                        idx = int(name[1:])
                        res["marks"].append((now, WORDS[idx] if idx < len(WORDS) else name))
        if res["stop_sent"] is not None:
            res["stop_effective"] = (res["last_audio"] or res["end"] or res["stop_sent"]) - res["stop_sent"]
        return res

    def quit(self):
        try:
            self.send("QUIT")
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


def fmt_ts(t, t0):
    return f"{t - t0:5.2f}s" if t else "  -  "


def audit(voice, label):
    m = Module()
    m.set_voice(voice)
    rows = []
    for run in ("cold", "warm"):
        r = m.speak(SSML)
        t0 = r["sent"]
        ttfa = (r["first_audio"] - t0) if r["first_audio"] else None
        t200 = (r["ok200"] - t0) if r["ok200"] else None
        total = (r["end"] - t0) if r["end"] else None
        spread = (r["last_audio"] - r["first_audio"]) if r["first_audio"] and r["last_audio"] else 0
        got = [w for _, w in r["marks"]]
        ok_words = got == WORDS[:len(got)] and len(got) == len(WORDS)
        markspread = (r["marks"][-1][0] - r["marks"][0][0]) if len(r["marks"]) > 1 else 0
        print(f"  {label:22} {run:<4} TTFA={ttfa is not None and round(ttfa,2)}s "
              f"200@{t200 is not None and round(t200,2)}s frames={r['frames']} "
              f"stream={round(spread,2)}s total={total is not None and round(total,2)}s "
              f"audio={r['bytes']//1000}kB marks={len(got)}/{len(WORDS)} "
              f"{'OK' if ok_words else 'BAD:'+str(got)} markspread={round(markspread,2)}s"
              + (f" ERR={r.get('error')}" if r.get("error") else ""))

    # STOP test on a long utterance (repeat sentences)
    long_ssml = "<speak>" + " ".join(
        f"<mark name=\"w{i}\"/>{w}" for i, w in enumerate((WORDS * 4))) + "</speak>"
    r = m.speak(long_ssml, stop_after=0.8)
    if r["stop_sent"] is not None:
        print(f"  {label:22} STOP halted {r['stop_effective'] is not None and round(r['stop_effective'],2)}s after STOP "
              f"(frames after stop: streamed={r['frames']}, audio={r['bytes']//1000}kB, end={r.get('error') or '702'})")
    else:
        print(f"  {label:22} STOP test inconclusive (no first audio)")
    # module still usable after STOP?
    r2 = m.speak("<speak>after stop</speak>")
    print(f"  {label:22} post-STOP speak: {'OK' if r2['end'] and not r2.get('error') else 'FAIL'} "
          f"audio={r2['bytes']//1000}kB")
    m.quit()


def main():
    voices = [
        ("kokoro-en-v0_19#1", "kokoro (local)"),
        ("piper-en_US-amy-low#0", "piper low 16k (local)"),
        ("piper-en_GB-alan-medium-int8#0", "piper med (local)"),
        ("coqui-en-ljspeech#0", "coqui (local)"),
        ("edge/en-GB-MaisieNeural", "edge (cloud WS)"),
        ("azure/en-GB-SoniaNeural", "azure (cloud WS)"),
    ]
    only = sys.argv[1] if len(sys.argv) > 1 else None
    print(f"module: {MOD}")
    print(f"text: {TEXT!r}\n")
    for voice, label in voices:
        if only and only not in voice and only not in label:
            continue
        try:
            audit(voice, label)
        except Exception as e:
            print(f"  {label:22} ERROR: {e}")
        print()


if __name__ == "__main__":
    main()
