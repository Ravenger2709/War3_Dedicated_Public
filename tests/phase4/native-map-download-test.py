#!/usr/bin/env python3
"""Real GHost++ W3GS map download integration test (unmodified 1.26a wire protocol)."""
import hashlib
import importlib.util
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location('map_presets_test', ROOT / 'tests/phase3/test_map_presets.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def w3gs_frame(kind, body=b''):
    return struct.pack('<BBH', 0xf7, kind, len(body) + 4) + body


def wait_for(predicate, timeout=15.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class W3GSDownloader:
    """Synthetic Warcraft III 1.26a client exercising W3GS map download."""

    def __init__(self, port, host_counter, name, expected_size, expected_sha256, *, inject_notok=False):
        self.port = port
        self.host_counter = host_counter
        self.name = name
        self.expected_size = expected_size
        self.expected_sha256 = expected_sha256
        self.inject_notok = inject_notok
        self.notok_sent = False
        self.pid = None
        self.host_pid = None
        self.download_started = False
        self.done = False
        self.error = None
        self.buf = bytearray(expected_size)
        self.contiguous = 0
        self.received_chunks = {}
        self.chunks_seen = 0
        self.retransmits_seen = 0
        self.last_pct_sent = -1
        self.started_at = None
        self.finished_at = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def join(self, timeout=20.0):
        self.thread.join(timeout)

    def _run(self):
        sock = None
        try:
            sock = socket.create_connection(('127.0.0.1', self.port), timeout=5)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(0.5)
            # W3GS_REQJOIN (0x1E)
            counter = self.host_counter | 0xf0000000
            body = (
                struct.pack('<IIBHI', counter, 0, 0, 6112, 0)
                + self.name.encode('ascii') + b'\0'
                + b'\0' * 6
                + socket.inet_aton('127.0.0.1')
            )
            sock.sendall(w3gs_frame(0x1e, body))

            pending = bytearray()
            deadline = time.monotonic() + 25.0
            while not self.done and time.monotonic() < deadline:
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    self.error = 'connection closed prematurely'
                    break
                pending.extend(data)
                while len(pending) >= 4:
                    if pending[0] != 0xf7:
                        self.error = f'bad header 0x{pending[0]:02x}'
                        return
                    length = struct.unpack_from('<H', pending, 2)[0]
                    if len(pending) < length:
                        break
                    pkt = bytes(pending[:length])
                    del pending[:length]
                    pid = pkt[1]
                    if pid == 0x04:  # W3GS_SLOTINFOJOIN
                        slot_len = struct.unpack_from('<H', pkt, 4)[0]
                        self.pid = pkt[6 + slot_len]
                    elif pid == 0x01:  # W3GS_PING_FROM_HOST
                        sock.sendall(w3gs_frame(0x46, pkt[4:]))
                    elif pid == 0x3d:  # W3GS_MAPCHECK
                        # Client does not have map -> report SizeFlag=1, MapSize=0
                        sock.sendall(w3gs_frame(0x42, struct.pack('<IBI', 1, 1, 0)))
                    elif pid == 0x3f:  # W3GS_STARTDOWNLOAD
                        self.host_pid = pkt[8]
                        self.download_started = True
                        self.started_at = time.monotonic()
                        sock.sendall(w3gs_frame(0x42, struct.pack('<IBI', 1, 3, 0)))
                    elif pid == 0x43:  # W3GS_MAPPART
                        to_pid = pkt[4]
                        from_pid = pkt[5]
                        start_off, wire_crc = struct.unpack_from('<II', pkt, 10)
                        chunk = pkt[18:]
                        if self.pid is not None and to_pid != self.pid:
                            self.error = f'wrong toPID {to_pid} != {self.pid}'
                            return
                        calc_crc = zlib.crc32(chunk) & 0xffffffff
                        if calc_crc != wire_crc:
                            self.error = f'CRC mismatch at offset {start_off}: {calc_crc:#x} != {wire_crc:#x}'
                            return
                        self.chunks_seen += 1
                        if self.inject_notok and not self.notok_sent and start_off >= self.expected_size // 3:
                            # Deliberately reject this chunk and request retransmit via 0x45.
                            self.notok_sent = True
                            sock.sendall(w3gs_frame(0x45, struct.pack('<BBI', from_pid, to_pid, 1)))
                            continue
                        if start_off in self.received_chunks:
                            self.retransmits_seen += 1
                        self.received_chunks[start_off] = len(chunk)
                        self.buf[start_off:start_off + len(chunk)] = chunk
                        while self.contiguous in self.received_chunks:
                            self.contiguous += self.received_chunks[self.contiguous]
                        # Send W3GS_MAPPARTOK (0x44) acknowledging chunk offset.
                        sock.sendall(w3gs_frame(0x44, struct.pack('<BBII', from_pid, to_pid, 1, start_off)))
                        pct = (self.contiguous * 100) // self.expected_size
                        if pct > self.last_pct_sent and self.contiguous < self.expected_size:
                            self.last_pct_sent = pct
                            sock.sendall(w3gs_frame(0x42, struct.pack('<IBI', 1, 3, self.contiguous)))
                        if self.contiguous == self.expected_size:
                            digest = hashlib.sha256(self.buf).hexdigest()
                            if digest != self.expected_sha256:
                                self.error = f'SHA-256 mismatch: {digest} != {self.expected_sha256}'
                                return
                            sock.sendall(w3gs_frame(0x42, struct.pack('<IBI', 1, 1, self.expected_size)))
                            self.finished_at = time.monotonic()
                            self.done = True
                            break
            if not self.done and self.error is None:
                self.error = f'timeout at {self.contiguous}/{self.expected_size}'
        except Exception as exc:
            self.error = f'{type(exc).__name__}: {exc}'
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


class NativeMapDownloadTests(unittest.TestCase):
    def _build_map(self, root, payload_bytes=4 * 1024 * 1024):
        import ctypes as C
        maps_dir = root / 'maps'
        maps_dir.mkdir(mode=0o700, exist_ok=True)
        mpq_path = maps_dir / 'fasttest.w3x'
        blob = hashlib.shake_128(b'war3-fast-download-test').digest(payload_bytes)
        w3i = fixture.info_fixture(title=b'Fast Download Test', statuses=[1, 1, 1, 1, 1, 1])
        members = {
            'war3map.w3i': w3i,
            'war3map.j': fixture.PLAIN_SCRIPT,
            'payload.bin': blob,
        }
        storm_path = os.environ.get('WAR3_STORM_LIBRARY', str(ROOT / 'build/ghost/lib/libStorm.so'))
        lib = C.CDLL(storm_path)
        create = getattr(lib, 'SFileCreateArchive', None)
        create_flags = 0 if create else 2
        if create is None:
            create = getattr(lib, 'SFileCreateArchiveEx', None) or getattr(lib, '_Z20SFileCreateArchiveExPKcjjPPv')
        create.argtypes = [C.c_char_p, C.c_uint32, C.c_uint32, C.POINTER(C.c_void_p)]
        create.restype = C.c_bool
        add = getattr(lib, 'SFileAddFileEx', None) or getattr(lib, '_Z14SFileAddFileExPvPKcS1_jji')
        add.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_uint32, C.c_uint32, C.c_int]
        add.restype = C.c_bool
        close_fn = getattr(lib, 'SFileCloseArchive')
        close_fn.argtypes = [C.c_void_p]
        close_fn.restype = C.c_bool
        archive = C.c_void_p()
        self.assertTrue(create(os.fsencode(mpq_path), create_flags, 32, C.byref(archive)))
        try:
            for idx, (member, content) in enumerate(members.items()):
                local = root / f'member-{idx}.bin'
                local.write_bytes(content)
                self.assertTrue(add(archive, os.fsencode(local), member.encode('ascii'), 0, 0, 0))
        finally:
            close_fn(archive)
        return mpq_path

    def _free_port(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            return s.getsockname()[1]

    def _start_ghost(self, root, mpq_path, port, extra_cfg=None):
        cfg_dir = root / 'mapcfg'
        cfg_dir.mkdir(mode=0o700, exist_ok=True)
        (cfg_dir / 'common.j').write_text('// synthetic common.j\n', encoding='utf-8')
        (cfg_dir / 'blizzard.j').write_text('// synthetic blizzard.j\n', encoding='utf-8')
        (root / 'replays').mkdir(mode=0o700, exist_ok=True)
        (root / 'warcraft').mkdir(mode=0o700, exist_ok=True)
        bridge_dir = root / 'bridge'
        bridge_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        (cfg_dir / 'fasttest.cfg').write_text(
            'map_path = Maps\\Download\\fasttest.w3x\n'
            'map_localpath = fasttest.w3x\n'
            'map_speed = 3\n'
            'map_visibility = 4\n'
            'map_observers = 1\n'
            'map_flags = 3\n'
            'map_loadInGame = 0\n',
            encoding='utf-8',
        )
        ghost_cfg = root / 'ghost.cfg'
        lines = [
            'bot_log =',
            f'bot_language = {ROOT / "build/ghost/share/language.cfg"}',
            'bot_tft = 1',
            f'bot_hostport = {port}',
            'bot_bindaddress = 127.0.0.1',
            f'bot_war3path = {root / "warcraft"}/',
            f'bot_mappath = {mpq_path.parent}/',
            f'bot_mapcfgpath = {cfg_dir}/',
            'bot_defaultmap = fasttest.cfg',
            'bot_maxgames = 1',
            'bot_countdownseconds = 5',
            'bot_virtualhostname = FastBot',
            'bot_savereplays = 0',
            f'bot_replaypath = {root / "replays"}/',
            'bot_spoofchecks = 0',
            'bot_requirespoofchecks = 0',
            'bot_checkmultipleipusage = 0',
            'bot_hideipaddresses = 1',
            'bot_localadminmessages = 0',
            'bot_allowdownloads = 1',
            'bot_maxdownloaders = 12',
            'bot_maxdownloadspeed = 8192',
            'tcp_nodelay = 1',
            'bot_pingduringdownloads = 1',
            'bot_reconnect = 0',
            'bot_lobbytimelimit = 10',
            'lan_war3version = 26',
            'udp_broadcasttarget = 127.0.0.1',
            'udp_dontroute = 0',
            'autohost_maxgames = 1',
            'autohost_startplayers = 6',
            'autohost_gamename = Fast Download Lobby',
            'autohost_owner = FastAdmin',
            'db_type = sqlite3',
            f'db_sqlite3_file = {root / "ghost.dbs"}',
            f'bot_externalpublishpath = {bridge_dir / "native-intent.json"}',
            'bot_externalpublishrealm = iccup.com',
            'bot_externalpublishhostname = FastHost',
            'admingame_create = 0',
            'bnet_server =',
        ]
        if extra_cfg:
            lines.extend(extra_cfg)
        ghost_cfg.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        env = dict(os.environ)
        env['LD_LIBRARY_PATH'] = str(ROOT / 'build/ghost/lib') + (
            ':' + env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else ''
        )
        proc = subprocess.Popen(
            [str(ROOT / 'build/ghost/ghost++'), str(ghost_cfg)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            env=env,
        )
        logs = []
        ready = threading.Event()
        lobby = threading.Event()

        def reader():
            for line in proc.stdout:
                logs.append(line)
                if '[GHOST] offline initialization complete' in line:
                    ready.set()
                if '[GAME: Fast Download Lobby] listening on port' in line or 'creating public game' in line or 'autohost' in line.lower() and 'Fast Download Lobby' in line:
                    lobby.set()
                if '[HOSTBOT_STATE]' in line and '"phase":"LOBBY"' in line:
                    lobby.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        self.assertTrue(ready.wait(10.0), 'ghost++ failed to initialize:\n' + ''.join(logs[-40:]))
        # Wait until autohost creates the lobby (GHost++ initializes m_LastAutoHostTime = GetTime(), 30s cadence).
        self.assertTrue(
            wait_for(lambda: lobby.is_set(), timeout=40.0),
            'ghost++ did not open lobby:\n' + ''.join(logs[-40:]),
        )
        return proc, logs, t

    @staticmethod
    def _port_open(port):
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.1):
                return True
        except OSError:
            return False

    def test_four_concurrent_w3gs_downloaders_with_mappartok_and_notok_retransmit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mpq_path = self._build_map(root, payload_bytes=4 * 1024 * 1024)
            raw = mpq_path.read_bytes()
            expected_size = len(raw)
            expected_sha = hashlib.sha256(raw).hexdigest()
            self.assertGreater(expected_size, 4 * 1024 * 1024)
            port = self._free_port()
            proc, logs, reader = self._start_ghost(root, mpq_path, port)
            try:
                # Wait briefly for [HOSTBOT_STATE] LOBBY so autohost lobby is guaranteed active.
                self.assertTrue(
                    wait_for(lambda: any('"phase":"LOBBY"' in ln for ln in logs), timeout=10.0),
                    'no LOBBY state:\n' + ''.join(logs[-30:]),
                )
                clients = [
                    W3GSDownloader(port, 1, f'Player{i+1}', expected_size, expected_sha, inject_notok=(i == 3))
                    for i in range(4)
                ]
                t0 = time.monotonic()
                for c in clients:
                    c.start()
                for c in clients:
                    c.join(timeout=20.0)
                elapsed = time.monotonic() - t0
                for c in clients:
                    self.assertIsNone(c.error, f'{c.name} error: {c.error}\n' + ''.join(logs[-30:]))
                    self.assertTrue(c.done, f'{c.name} did not finish: {c.contiguous}/{expected_size}')
                # Peer4 injected W3GS_MAPPARTNOTOK and must have received retransmitted chunks.
                self.assertTrue(clients[3].notok_sent)
                self.assertGreater(clients[3].retransmits_seen, 0)
                total_mib = (4 * expected_size) / (1024 * 1024)
                mib_s = total_mib / max(elapsed, 0.001)
                print(
                    f'\n[BENCH] 4 concurrent W3GS downloaders: {total_mib:.2f} MiB total in {elapsed:.2f}s '
                    f'({mib_s:.2f} MiB/s aggregate; Peer4 retransmits={clients[3].retransmits_seen})',
                    flush=True,
                )
                # Under old 100 KiB/s + 3-downloader default, 16 MiB took >165s.
                self.assertLess(elapsed, 15.0)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                reader.join(timeout=2)
                if proc.stdout is not None:
                    proc.stdout.close()


if __name__ == '__main__':
    unittest.main()
