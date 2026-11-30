#!/usr/bin/env python3
"""rec-gate.py: a WAV from each box of a two-box Pi, each armed on its own box's transport (sidecar-firmware S8g Pi wiring).

A generic-engine kernel (sidecar-firmware generic-two-box) on raspi4b with usb-rytm and usb-a4 behind the high-speed board
hub, each on its own stublink.py (the Rytm's tone 1000 Hz on MAIN, the A4's 500 Hz; the A4 says hello with id 3), a fresh
FAT32 card. Each stub has a control socket (--ctl), so the gate sends a box's MIDI START (FA) and STOP (FC) on that box's
own USB MIDI when it wants.

Order, each step proving what the next one needs:
  1. /status says "engine":"generic"; the Rytm in slot 0 and the A4 in slot 1 (/status slots)
  2. /status "rec": both boxes ready (the kernel's rings, recstream::begin per box)
  3. rectest=0 and rectest=1 (POST /cmd): the UART says each box's gate block is placed
  4. the Rytm's START, 2 s later the A4's START: both record (/status rec: a stream recording in each box, each its own
     box's path); the Rytm's STOP: the Rytm's take finishes while the A4 still records (its own transport); the A4's STOP
  5. both takes done (/status rec), the transport counted per box (starts 1 each)
  6. QEMU stopped, the card read: /.rytm/rec/GATE/MAIN.wav and /.a4/rec/GATE/MAIN.wav, each a stereo 24-bit 48 kHz WAV
     whose sizes are patched (not the placeholder), whose frames are the frames /status counted for the take (the lost
     ones written as silence, so the file keeps the take's time line), whose length is no more than its box's
     START-to-STOP time (+20 %) and at least a fifth of it (the emulator renders slower than real time, so the length is
     recorded, not judged closer), and whose tone is its own box's (1000 Hz for the Rytm, 500 Hz for the A4, within 5 %,
     over the frames that are not silence); in its box's own folder (/status slots' folder: /.rytm/<uid>, /.a4/<uid>),
     the other box's folder holding no take of it; no panic/assert in the UART log

  sidecar/tools/rec-gate.py KERNEL OUTDIR
Environment: QEMU, CPUS as run-sidecar.sh; HTTP_PORT (default 18128 if free, else a free port); WEB_WAIT (default 300);
RYTM_SECS / A4_SECS (default 8 / 16: each box's START-to-STOP time, the A4's START 1 s after the Rytm's); DONE_WAIT
(default 180: seconds for both takes to reach the card after the last STOP; the emulated card writes slowly); HOLD_S
(default 60: how long a STOP may wait past its schedule for a look at /status that shows the overlap it proves). Several runs can share a host with their own OUTDIR and CPUS. Kills only what it started.
"""
import json, os, re, shutil, signal, socket, struct, subprocess, sys, tempfile, threading, time, urllib.parse, urllib.request

T = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, T)
from freeport import PortLock, pick, wait_bound

if len(sys.argv) != 3:
    sys.exit(__doc__)
KERNEL, OUT = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
WEB_WAIT = float(os.environ.get("WEB_WAIT", "300"))
SECS = {"rytm": float(os.environ.get("RYTM_SECS", "8")), "a4": float(os.environ.get("A4_SECS", "16"))}
DONE_WAIT = float(os.environ.get("DONE_WAIT", "180"))
HOLD_S = float(os.environ.get("HOLD_S", "60"))
BOX = {"rytm": dict(hello=0, env="LINK", folder="/.rytm", freq=1000.0, slot=0),
       "a4": dict(hello=3, env="A4_LINK", folder="/.a4", freq=500.0, slot=1)}
os.makedirs(OUT, exist_ok=True)
SOCKS = tempfile.mkdtemp(prefix="recgate-")
t0 = time.time()
log_f = open(os.path.join(OUT, "run.log"), "w")
fails, summary = [], {"kernel": KERNEL, "events": []}
procs = []


def log(*a):
    s = f"{time.time() - t0:7.1f} " + " ".join(str(x) for x in a)
    print(s, flush=True); log_f.write(s + "\n"); log_f.flush()


def check(what, ok, detail=""):
    log(("PASS " if ok else "FAIL ") + what, detail)
    if not ok:
        fails.append(f"{what} {detail}")
    return ok


def event(what):
    log(what); summary["events"].append([round(time.time() - t0, 1), what])


def status():
    r = urllib.request.Request(f"http://127.0.0.1:{HTTP}/status", headers={"Host": "10.0.2.15", "Origin": "http://10.0.2.15"})
    return json.loads(urllib.request.urlopen(r, timeout=5).read())


def cmd(c):
    body = urllib.parse.urlencode({"c": c}).encode()
    r = urllib.request.Request(f"http://127.0.0.1:{HTTP}/cmd", data=body, method="POST",
                               headers={"Host": "10.0.2.15", "Origin": "http://10.0.2.15",
                                        "Content-Type": "application/x-www-form-urlencoded"})
    return urllib.request.urlopen(r, timeout=5).read().decode()


def midi(box, hexbytes):
    s = socket.socket(socket.AF_UNIX); s.connect(os.path.join(SOCKS, box + ".ctl"))
    f = s.makefile("rw"); f.write(hexbytes + "\n"); f.flush(); a = f.readline().strip(); s.close()
    event(f"{box} MIDI {hexbytes}: {a}")
    return a == "ok"


def uart():
    p = os.path.join(OUT, "uart.log")
    return open(p, errors="replace").read() if os.path.exists(p) else ""


def wait_for(what, fn, secs, every=1.0):
    end, last = time.time() + secs, None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:
            last = None
        time.sleep(every)
    return last


def streams(st, box):
    r = st.get("rec") or []
    return r[BOX[box]["slot"]]["streams"] if len(r) > BOX[box]["slot"] else []


def wav_info(path):
    """(channels, rate, bits, data bytes, sizes patched, frames as tuples of L) from one of recstream's WAVs"""
    b = open(path, "rb").read()
    if len(b) < 512 or b[:4] != b"RIFF" or b[8:12] != b"WAVE":
        return None
    ch, rate = struct.unpack_from("<HI", b, 22)
    bits = struct.unpack_from("<H", b, 34)[0]
    data = struct.unpack_from("<I", b, 508)[0]   # recstream's header: 512 bytes, "data" and its size last
    riff = struct.unpack_from("<I", b, 4)[0]
    patched = data != 0xFFFFFFFF and riff != 0xFFFFFFFF and data == len(b) - 512 and riff == len(b) - 8
    fb = ch * bits // 8
    left = []
    for i in range(512, len(b) - fb + 1, fb):
        v = b[i] | b[i + 1] << 8 | b[i + 2] << 16
        left.append(v - 0x1000000 if v & 0x800000 else v)
    return ch, rate, bits, data, patched, left


def tone(left):
    """the tone's frequency inside the stretches that are not silence (a lost frame is written as silence; 16 zero frames
    in a row are a gap, as a tone's own samples touch 0 at its crossings), each stretch at least 10 ms; from the median
    time between two upward zero crossings in a stretch (each crossing placed between its two samples). The median, not
    a count of crossings: a host that runs QEMU slower than real time fills usb-rytm's ring of the stub's frames, which
    then keeps the newest (dev-rytm.c), so the tone the box sends has joins with no silence in them; a count over a
    stretch runs high by every frame cut out (530 Hz for 500 seen so), while a join moves only the one period it falls in"""
    runs, i0, zeros = [], None, 0
    for i, v in enumerate(left + [0] * 16):
        if v != 0:
            if i0 is None:
                i0 = i
            zeros = 0
        elif i0 is not None:
            zeros += 1
            if zeros == 16:
                runs.append((i0, i - 15)); i0 = None
    loud = sum(b - a for a, b in runs)
    periods = []
    for a, b in runs:
        if b - a >= 480:
            prev = None
            for i in range(a, b - 1):
                x, y = left[i], left[i + 1]
                if x < 0 <= y:
                    at = i + (-x) / float(y - x)
                    if prev is not None:
                        periods.append(at - prev)
                    prev = at
    if len(periods) < 50:
        return 0.0, loud
    periods.sort()
    return 48000.0 / periods[len(periods) // 2], loud


def main():
    global HTTP
    card = os.path.join(OUT, "card.img")
    subprocess.run([os.path.join(T, "mkcard.sh"), card], check=True, stdout=subprocess.DEVNULL)
    for b, d in BOX.items():   # the links first: each box attaches when QEMU connects to its link
        f = open(os.path.join(OUT, f"stublink-{b}.log"), "w")
        procs.append(subprocess.Popen([sys.executable, os.path.join(T, "stublink.py"), "unix:" + os.path.join(SOCKS, b + ".link"),
                                       "--hello", str(d["hello"]), "--freq", str(d["freq"]),
                                       "--ctl", "unix:" + os.path.join(SOCKS, b + ".ctl")],
                                      stdout=f, stderr=subprocess.STDOUT, start_new_session=True))
    time.sleep(1)
    env = dict(os.environ, CARD=card, UART=os.path.join(OUT, "uart.log"), GADGET_PORT="", WATCHDOG="off",
               LINK="unix:" + os.path.join(SOCKS, "rytm.link"), A4_LINK="unix:" + os.path.join(SOCKS, "a4.link"))
    with PortLock():
        HTTP = int(os.environ["HTTP_PORT"]) if os.environ.get("HTTP_PORT") else pick(18128)[0]
        q = subprocess.Popen([os.path.join(T, "..", "run-sidecar.sh"), KERNEL, "sdport=0 display=0 bench=0 paircode=0"],
                             env=dict(env, HTTP_PORT=str(HTTP)), stdout=open(os.path.join(OUT, "qemu.out"), "w"),
                             stderr=subprocess.STDOUT, start_new_session=True)
        procs.insert(0, q)
        event(f"qemu started (web on 127.0.0.1:{HTTP})")
        wait_bound(HTTP, 10, lambda: q.poll() is None)
    try:
        # 1. the generic engine, both boxes in their slots
        st = wait_for("web", status, WEB_WAIT, 2)
        if not check("/status answers", st is not None):
            return
        check("/status says engine generic", st.get("engine") == "generic", f"(engine: {st.get('engine')})")

        def slots_ok():
            s = status().get("slots") or []
            return s if len(s) >= 2 and "rytm" in (s[0].get("box") or "").lower() and "a4" in (s[1].get("box") or "").lower() else None
        s = wait_for("slots", slots_ok, 60, 2)
        if not check("/status slots: the Rytm in slot 0, the A4 in slot 1", s is not None, f"({json.dumps(status().get('slots'))})"):
            return
        # 2. each box's rings
        rec = status().get("rec")
        if not check("/status rec: both boxes ready", isinstance(rec, list) and len(rec) == 2 and all(r.get("ready") for r in rec),
                     f"({json.dumps(rec)[:300]})"):
            return
        # 3. the gate block in each box's last slot
        for b in BOX:
            log(f"POST /cmd rectest={BOX[b]['slot']}:", cmd(f"rectest={BOX[b]['slot']}").strip())
        placed = wait_for("placed", lambda: all(re.search(rf"rectest: box {k} slot \d placed", uart()) for k in (0, 1)), 15)
        check("UART: rectest placed in box 0 and box 1", bool(placed),
              "(" + "; ".join(l for l in uart().splitlines() if "rectest" in l)[-300:] + ")")
        # 4. each box's START and STOP on its own USB MIDI, overlapping, on a fixed schedule; /status rec followed by a
        # poller of its own (an emulated Pi's /status can take seconds while its card writes)
        seen, halt = [], threading.Event()

        def poller():
            while not halt.is_set():
                try:
                    s2 = status(); seen.append((time.time(), {b: streams(s2, b) for b in BOX}))
                except Exception:
                    pass
                halt.wait(0.5)
        th = threading.Thread(target=poller, daemon=True); th.start()
        start, stop = {}, {}
        def rec_both(v):
            return any(x[1] == 2 for x in v["rytm"]) and any(x[1] == 2 for x in v["a4"])

        def rytm_ended(v):
            return any(x[1] in (3, 4) for x in v["rytm"]) and any(x[1] == 2 for x in v["a4"])

        def hold(until, since, cond):
            """to the schedule's time, then on (at most HOLD_S more) until a look at /status taken after since shows
            cond: on a loaded host one /status can take seconds, and a fixed schedule then saw no overlap (3 looks in
            27 s). Each box's own START-to-STOP time is what the WAV is judged against, so a longer take is fine"""
            time.sleep(max(0.0, until - time.time()))
            end = time.time() + HOLD_S
            while time.time() < end and not any(t >= since and cond(v) for t, v in list(seen)):
                time.sleep(0.2)
        check("the Rytm's START sent", midi("rytm", "fa")); start["rytm"] = time.time()
        time.sleep(1)
        check("the A4's START sent", midi("a4", "fa")); start["a4"] = time.time()
        hold(start["rytm"] + SECS["rytm"], start["a4"], rec_both)
        check("the Rytm's STOP sent", midi("rytm", "fc")); stop["rytm"] = time.time()
        hold(start["a4"] + SECS["a4"], stop["rytm"], rytm_ended)
        check("the A4's STOP sent", midi("a4", "fc")); stop["a4"] = time.time()
        time.sleep(3)
        halt.set(); th.join(10)
        summary["play_s"] = {b: round(stop[b] - start[b], 2) for b in BOX}
        summary["polled"] = [[round(t - t0, 1), {b: [x[:2] for x in v[b]] for b in BOX}] for t, v in seen]
        both = [t for t, v in seen if start["a4"] <= t <= stop["rytm"] + 0.5
                and any(x[1] == 2 for x in v["rytm"]) and any(x[1] == 2 for x in v["a4"])]
        check("/status rec: both boxes record at once, each its own take", bool(both),
              f"({len(seen)} looks at /status)")
        apart = [t for t, v in seen if stop["rytm"] < t <= stop["a4"]
                 and any(x[1] in (3, 4) for x in v["rytm"]) and any(x[1] == 2 for x in v["a4"])]
        check("/status rec: the Rytm's take ends on its STOP while the A4 records on (its own transport)", bool(apart),
              f"({len(seen)} looks at /status)")
        # 5. both done, one start each
        def both_done():
            s2 = status()
            r = s2.get("rec") or []
            return r if len(r) == 2 and all(x.get("done") == 1 and x.get("opened") == 1 for x in r) else None
        r = wait_for("done", both_done, DONE_WAIT, 2)
        check("/status rec: one take opened and done in each box, starts 1 each",
              bool(r) and all(x.get("starts") == 1 and x.get("transport") == 0 for x in r), f"({json.dumps(r)[:600]})")
        summary["rec"] = r
        final = status()
        json.dump(final, open(os.path.join(OUT, "status.json"), "w"), indent=1)
        summary["folders"] = {b: final["slots"][BOX[b]["slot"]].get("folder") for b in BOX}
        summary["frames"] = {b: [x[5] for x in streams(final, b) if x[1] == 4] for b in BOX}
        summary["lost"] = {b: [x[6] for x in streams(final, b) if x[1] == 4] for b in BOX}
    finally:
        stop_all()
    # 6. the card: each box's take in its own folder (the slot's, /.rytm/<uid> or /.a4/<uid>), the other's not there
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    folders = summary.get("folders") or {b: d["folder"] for b, d in BOX.items()}
    listing = {}
    for b in BOX:
        d = f"{folders[b]}/rec/GATE"
        p = subprocess.run(["mdir", "-a", "-b", "-i", card + "@@1M", "::" + d], capture_output=True, text=True, env=env)
        listing[b] = sorted(os.path.basename(x) for x in p.stdout.split()) if p.returncode == 0 else None
    summary["card"] = listing
    for b in BOX:
        check(f"the card: {folders[b]}/rec/GATE holds one take, MAIN.wav", listing[b] is not None
              and [x.upper() for x in listing[b]] == ["MAIN.WAV"], f"({listing[b]})")
    other = {"rytm": "a4", "a4": "rytm"}
    summary["wav"] = {}
    for b, d in BOX.items():
        dst = os.path.join(OUT, f"{b}-MAIN.wav")
        subprocess.run(["mcopy", "-n", "-o", "-i", card + "@@1M", f"::{folders[b]}/rec/GATE/MAIN.wav", dst], env=env,
                       capture_output=True)
        w = wav_info(dst) if os.path.exists(dst) else None
        if not check(f"{b}: {folders[b]}/rec/GATE/MAIN.wav is a WAV", w is not None):
            continue
        ch, rate, bits, data, patched, left = w
        secs = len(left) / 48000.0
        hz, loud = tone(left)
        play = summary.get("play_s", {}).get(b, 0.0)
        frames = (summary.get("frames") or {}).get(b) or [None]
        summary["wav"][b] = dict(channels=ch, rate=rate, bits=bits, bytes=data, patched=patched, frames=len(left),
                                 status_frames=frames[0], secs=round(secs, 3), hz=round(hz, 1), loud_frames=loud,
                                 played_s=play)
        check(f"{b}: stereo 24-bit 48 kHz, sizes patched", (ch, rate, bits) == (2, 48000, 24) and patched,
              f"({ch} ch, {rate} Hz, {bits} bit, patched {patched})")
        check(f"{b}: {len(left)} frames, the frames /status counted for the take", frames[0] == len(left), f"(/status {frames[0]})")
        check(f"{b}: {secs:.2f} s for {play:.2f} s played (at most +20 %, at least a fifth)", 0.2 * play <= secs <= 1.2 * play)
        check(f"{b}: its own box's tone, {hz:.1f} Hz (want {d['freq']:.0f}, the other box's {BOX[other[b]]['freq']:.0f})",
              abs(hz - d["freq"]) <= 0.05 * d["freq"], f"({loud} of {len(left)} frames not silence)")
    bad = [l for l in uart().splitlines() if re.search(r"panic|assert", l, re.I)]
    check("no panic/assert in the UART log", not bad, bad[0][:200] if bad else "")
    open(os.path.join(OUT, "uart-picked.log"), "w").write(
        "\n".join(l for l in uart().splitlines() if re.search(r"rec|slot|hello|device: |version", l, re.I)) + "\n")


def stop_all():
    for p in procs:
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM); p.wait(timeout=20)
            except Exception:
                try:
                    os.killpg(p.pid, signal.SIGKILL); p.wait()
                except Exception:
                    pass


try:
    main()
finally:
    stop_all()
    shutil.rmtree(SOCKS, ignore_errors=True)
    summary["fails"] = fails
    json.dump(summary, open(os.path.join(OUT, "summary.json"), "w"), indent=1)
print("\n".join("FAIL " + f for f in fails))
print("REC GATE (emulator):", "PASS" if not fails else f"FAIL ({len(fails)})")
sys.exit(1 if fails else 0)
