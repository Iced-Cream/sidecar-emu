# A stand-in for rytm-emu's Overbridge link server (oblink.rs protocol), for testing usb-rytm without firmware.
import os, socket, struct, sys, time, threading, math
# usage: stublink.py [port|unix:PATH] [--hello ID]: listens on 127.0.0.1:port (default 7301), or on a unix socket at PATH
# (run-sidecar.sh LINK=unix:PATH; a path per run lets runs share a host). ID is the box id the stub says hello with 6 s after the host connects
# (sidecar-firmware core/device: 3 = Analog Four MKII, 2 = Digitakt; default 7, an id with no profile); 0 = no hello,
# as a stock Rytm.
# --route SRC:DST (sidecar-firmware core/route, 51 20 ROUTE): the stub puts a 440 Hz tone at -6 dBFS on its IN channel SRC,
# asks the host for a route point SRC -> DST (owner 0x5D) 10 s after it connects and every 5 s until answered, prints
# "ROUTED <point>" or "REFUSED <code>", and once a second "OUTPEAK" with the host's OUT peak on each of the 12 channels
# (the last second's), so a gate can see what the host's route added on each box's OUT.
args = [a for a in sys.argv[1:]]
hello_id = 7
route = None
if '--hello' in args:
    i = args.index('--hello'); hello_id = int(args[i + 1]); del args[i:i + 2]
if '--route' in args:
    i = args.index('--route'); route = tuple(int(x) for x in args[i + 1].split(':')); del args[i:i + 2]
where = args[0] if args else '7301'
if where.startswith('unix:'):
    path = where[5:]
    if os.path.exists(path): os.unlink(path)    # a stale socket from an earlier stub on this path
    srv = socket.socket(socket.AF_UNIX); srv.bind(path)
else:
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); srv.bind(('127.0.0.1', int(where)))
srv.listen(1)
st = dict(A=0, M=0, H=None, Mbytes=b'', Rbytes=b'', peak=[0] * 12, routed=None)
def reader(c):
    buf = b''
    def need(n):
        nonlocal buf
        while len(buf) < n:
            d = c.recv(65536)
            if not d: raise EOFError
            buf += d
        r, buf = buf[:n], buf[n:]; return r
    try:
        while True:
            k = need(1)
            if k == b'H': st['H'] = need(2); c.sendall(b'H\x01' + bytes([st['H'][1] & 1]))
            elif k == b'A':
                n = struct.unpack('<I', need(4))[0]; fr = need(n * 48); st['A'] += n
                if route:
                    for i in range(0, n * 48, 48):
                        for ch, v in enumerate(struct.unpack_from('<12i', fr, i)):
                            if abs(v) > st['peak'][ch]: st['peak'][ch] = abs(v)
            elif k == b'M':
                n = struct.unpack('<H', need(2))[0]; d = need(n); st['M'] += n; st['Mbytes'] += d
                if route:
                    st['Rbytes'] += d
                    while True:   # a 51 ROUTED / REFUSED for our owner: F0 7D 52 54 51 01 60|61 seq 5D value F7
                        j = st['Rbytes'].find(bytes([0xf0, 0x7d, 0x52, 0x54, 0x51, 0x01]))
                        if j < 0: st['Rbytes'] = st['Rbytes'][-6:]; break
                        m = st['Rbytes'][j:j + 11]
                        if len(m) < 11: st['Rbytes'] = st['Rbytes'][j:]; break
                        if m[6] in (0x60, 0x61) and m[8] == 0x5d:
                            st['routed'] = m[9] if m[6] == 0x60 else -m[9]
                            print(('ROUTED %d' if m[6] == 0x60 else 'REFUSED %d') % m[9], flush=True)
                        st['Rbytes'] = st['Rbytes'][j + 6:]
                if b'\xf0\x7d\x52\x54\x4f' in st['Mbytes']: print('HELLO ANSWER', st['Mbytes'].hex(), flush=True); st['Mbytes'] = b''
                if b'\xf0\x7e\x7f\x06\x01\xf7' in st['Mbytes']:   # identity request -> a reply with a long SysEx
                    st['Mbytes'] = b''
                    rep = bytes([0xf0, 0x7e, 0x00, 0x06, 0x02, 0x00, 0x20, 0x3c] + [i % 128 for i in range(40)] + [0xf7])
                    c.sendall(b'M' + struct.pack('<H', len(rep)) + rep)
            else: print('bad', k); return
    except EOFError: pass
while True:
    c, a = srv.accept(); print('host connected', a, flush=True)
    threading.Thread(target=reader, args=(c,), daemon=True).start()
    c.sendall(b'N' + struct.pack('<I', 512))
    t0 = time.time(); sent = 0; ph = 0
    try:
        while True:
            time.sleep(0.01)
            due = int((time.time() - t0) * 48000) - sent
            if due > 0:
                def frame(i):
                    v = [int(1e9 * math.sin(2 * math.pi * 1000 * (sent + i) / 48000))] * 2 + [0] * 10
                    if route: v[route[0]] = int(2 ** 30 * math.sin(2 * math.pi * 440 * (sent + i) / 48000))
                    return struct.pack('<12i', *v)
                fr = b''.join(frame(i) for i in range(due))
                c.sendall(b'R' + struct.pack('<I', due) + fr + b'N' + struct.pack('<I', due)); sent += due
            if hello_id and 'h' not in st and time.time() - t0 > 6:
                st['h'] = 1
                hel = bytes([0xf8, 0xf0, 0x7d, 0x52, 0x54, 0x4f, 0x01, hello_id >> 7, hello_id & 0x7f, 0x01, 0xf7, 0xfe])   # clock, the device hello, active sensing
                c.sendall(b'M' + struct.pack('<H', 4) + hel[:4] + b'M' + struct.pack('<H', len(hel) - 4) + hel[4:])
                print('sent hello', flush=True)
            if route and st['routed'] is None and time.time() - t0 > 10 and time.time() - st.get('rt', 0) > 5:
                st['rt'] = time.time(); st['seq'] = (st.get('seq', 0) + 1) & 0x7f
                m = bytes([0xf0, 0x7d, 0x52, 0x54, 0x51, 0x01, 0x20, st['seq'], 0x5d, route[0], route[1], 0x40, 0x00, 0xf7])
                c.sendall(b'M' + struct.pack('<H', len(m)) + m)
                print('sent route %d:%d' % route, flush=True)
            if int(time.time() - t0) != int(time.time() - t0 - 0.01):
                if route: print('OUTPEAK ' + ' '.join(str(x) for x in st['peak']), flush=True); st['peak'] = [0] * 12
                print('t=%d A=%d M=%d hello=%s' % (time.time() - t0, st['A'], st['M'], st['H']), flush=True)
    except OSError: print('host gone', flush=True)
