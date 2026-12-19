# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""A small C64 for testing the relay manager (relaymgr.inc) on this PC.

A 6502 (the documented opcodes, binary mode), 64 KB of RAM, and just
enough of the hardware the manager touches:

  - the raster line ($D011 bit 7, $D012), counted from the CPU's cycles
    (PAL: 63 cycles a line, 312 lines);
  - the KERNAL's jiffy clock ($A0-$A2, 60 a second), kept as its interrupt
    would keep it for a program started from BASIC;
  - the keyboard matrix (CIA 1: $DC00 selects rows, $DC01 reads columns),
    held by press();
  - an Ultimate's command interface ($DF1C-$DF1F) with its DOS target ($01)
    on a dict of folders and files, and its network target ($03) with UDP
    sockets that really send to the relay.

Everything else reads and writes as RAM. No KERNAL: the program's last RTS
(to RETURN_TRAP) ends run().
"""
import socket
import time

RETURN_TRAP = 0xFFF0
CYCLES_PER_LINE, LINES = 63, 312
CYCLES_PER_SECOND = 985248
CYCLES_PER_JIFFY = CYCLES_PER_SECOND // 60

# the keyboard: key -> (row, column) in the matrix
MATRIX = {"DEL": (0, 0), "RETURN": (0, 1), "STOP": (7, 7), " ": (7, 4), "-": (5, 3)}
for r, keys in enumerate(["", "3WA4ZSE", "5RD6CFTX", "7YG8BHUV", "9IJ0MKON", "+PL-", "", "1  2  Q"]):
    for c, k in enumerate(keys):
        if k != " " and k != "+":
            MATRIX.setdefault(k, (r, c))


class UCI:
    """The command interface: commands written to $DF1D, pushed with $DF1C
    bit 0, done at once (or, for a network READ, after up to read_wait
    seconds of real time, 40 ms as on a C64U, counted as the C64's cycles);
    the reply and status read from $DF1E and $DF1F."""

    def __init__(self, files=None, read_wait=0.04):
        self.files = files if files is not None else {"/SD": {}}   # folder -> {name: bytes}
        self.home = "/Home"
        self.files.setdefault(self.home, {})
        self.cwd = self.home
        self.cmd = bytearray()
        self.data, self.status, self.state = bytearray(), bytearray(), 0
        self.open_file = None               # (folder, name, mode)
        self.sockets, self.next_socket = {}, 1
        self.read_wait = read_wait
        self.log = []

    def read(self, a):
        if a == 0xDF1D:
            return 0xC9
        if a == 0xDF1C:
            return (self.state | (0x80 if self.data else 0) | (0x40 if self.status else 0))
        if a == 0xDF1E:
            return self.data.pop(0) if self.data else 0
        if a == 0xDF1F:
            return self.status.pop(0) if self.status else 0
        return 0

    def write(self, a, v):
        if a == 0xDF1D:
            self.cmd.append(v)
        elif a == 0xDF1C:
            if v & 0x04:                    # abort
                self.cmd.clear()
                self.data.clear()
                self.status.clear()
                self.state = 0
            if v & 0x02:                    # data accepted
                self.data.clear()
                self.status.clear()
                self.state = 0
            if v & 0x01:                    # push
                cmd, self.cmd = bytes(self.cmd), bytearray()
                data, status = self.execute(cmd)
                self.data, self.status = bytearray(data), bytearray(status.encode())
                self.state = 0x20           # data last

    def execute(self, c):
        self.log.append(c)
        if len(c) < 2:
            return b"", "21,SYNTAX"
        target, op, arg = c[0], c[1], c[2:]
        if target == 0x01:
            return self.dos(op, arg)
        if target == 0x03:
            return self.net(op, arg)
        return b"", "21,UNKNOWN TARGET"

    def dos(self, op, arg):
        if op == 0x11:                      # change folder
            path = arg.decode()
            if path in self.files:
                self.cwd = path
                return b"", "00,OK"
            return b"", "83,NO SUCH DIRECTORY"
        if op == 0x17:                      # home
            self.cwd = self.home
            return b"", "00,OK"
        if op == 0x02:                      # open: mode, name
            mode, name = arg[0], arg[1:].decode()
            if mode & 0x02:
                self.files[self.cwd][name] = b""
            elif name not in self.files[self.cwd]:
                return b"", "62,FILE NOT FOUND"
            self.open_file = [self.cwd, name, 0]
            return b"", "00,OK"
        if op == 0x04:                      # read: length (2)
            if not self.open_file:
                return b"", "84,NO FILE OPEN"
            folder, name, pos = self.open_file
            n = arg[0] | arg[1] << 8
            chunk = self.files[folder][name][pos:pos + n]
            self.open_file[2] += len(chunk)
            return chunk, "00,OK"
        if op == 0x05:                      # write: 2 bytes, then the data
            if not self.open_file:
                return b"", "84,NO FILE OPEN"
            folder, name, _ = self.open_file
            self.files[folder][name] += bytes(arg[2:])
            return b"", "00,OK"
        if op == 0x03:                      # close
            self.open_file = None
            return b"", "00,OK"
        return b"", "21,UNKNOWN COMMAND"

    def net(self, op, arg):
        if op == 0x01:
            return b"NETWORK\x00", "00,OK"
        if op == 0x08:                      # UDP: port (2), host, 0
            port, host = arg[0] | arg[1] << 8, arg[2:].split(b"\0")[0].decode()
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((host, port))
            s.setblocking(False)
            sid, self.next_socket = self.next_socket, self.next_socket + 1
            self.sockets[sid] = s
            return bytes([sid]), "00,OK"
        if op == 0x09:
            s = self.sockets.pop(arg[0], None)
            if s:
                s.close()
            return b"", "00,OK"
        if op == 0x11:                      # write: socket, data
            self.sockets[arg[0]].send(bytes(arg[1:]))
            return b"", "00,OK"
        if op == 0x10:                      # read: socket, length (2)
            s, end = self.sockets[arg[0]], time.monotonic() + self.read_wait
            while True:
                try:
                    d = s.recv(arg[1] | arg[2] << 8)
                    return bytes([len(d) & 0xFF, len(d) >> 8]) + d, "00,OK"
                except (BlockingIOError, ConnectionResetError):
                    if time.monotonic() >= end:
                        return b"\0\0", "00,OK"
                    time.sleep(0.002)
        return b"", "21,UNKNOWN COMMAND"

    def close(self):
        for s in self.sockets.values():
            s.close()


class C64:
    def __init__(self, prg, uci=None):
        self.mem = bytearray(0x10000)
        load = prg[0] | prg[1] << 8
        self.mem[load:load + len(prg) - 2] = prg[2:]
        self.uci = uci or UCI()
        self.keys = set()                   # (row, column) held down
        self.cycles = 0
        self.next_jiffy = CYCLES_PER_JIFFY
        self.a = self.x = self.y = 0
        self.sp, self.p = 0xFD, 0x24
        self.pc = 0

    # --- the bus ---------------------------------------------------------------
    def line(self):
        return (self.cycles // CYCLES_PER_LINE) % LINES

    def read(self, a):
        if 0xD000 <= a < 0xE000:
            if a == 0xD012:
                return self.line() & 0xFF
            if a == 0xD011:
                return (self.mem[a] & 0x7F) | (0x80 if self.line() >= 256 else 0)
            if a == 0xDC01:
                sel, v = self.mem[0xDC00], 0xFF
                for r, c in self.keys:
                    if not sel & (1 << r):
                        v &= ~(1 << c)
                return v & 0xFF
            if 0xDF1C <= a <= 0xDF1F:
                return self.uci.read(a)
        return self.mem[a]

    def write(self, a, v):
        if 0xDF1C <= a <= 0xDF1F:
            t = time.monotonic()
            self.uci.write(a, v)
            if a == 0xDF1C and v & 0x01:    # the CPU waited out the command (a READ
                waited = time.monotonic() - t   # with nothing there): the raster went on
                self.cycles += int(waited * CYCLES_PER_SECOND)
                self.jiffies()
            return
        self.mem[a] = v

    def word(self, a):
        return self.read(a) | self.read((a + 1) & 0xFFFF) << 8

    # --- what tests look at ------------------------------------------------------
    def screen(self, base=0x0400):
        """The text screen as 25 lines of ASCII (screen codes: upper case)."""
        out = []
        for r in range(25):
            row = ""
            for c in self.mem[base + 40 * r:base + 40 * r + 40]:
                c &= 0x7F
                row += chr(c + 0x40) if 1 <= c <= 26 else chr(c) if 0x20 <= c < 0x40 else "@" if c == 0 else "#"
            out.append(row.rstrip())
        return out

    def text(self):
        return "\n".join(self.screen())

    # --- running -----------------------------------------------------------------
    def call(self, addr):
        """Prepare a JSR to addr whose RTS ends run()."""
        self.push((RETURN_TRAP - 1) >> 8)
        self.push((RETURN_TRAP - 1) & 0xFF)
        self.pc = addr

    def run(self, cycles=None, until=None, timeout=60.0):
        """Run until the program returns (True), until() is true (True), or
        cycles have passed / timeout seconds of real time (False)."""
        end = self.cycles + cycles if cycles else None
        deadline = time.monotonic() + timeout
        n = 0
        while True:
            if self.pc == RETURN_TRAP:
                return True
            self.step()
            n += 1
            if n & 0x3FF == 0:
                if until and until():
                    return True
                if time.monotonic() > deadline:
                    return False
            if end is not None and self.cycles >= end:
                return False

    def press(self, key, hold=40000, gap=40000):
        """Hold a key (a name of MATRIX) down for hold cycles, then up for gap."""
        self.keys.add(MATRIX[key])
        self.run(hold)
        self.keys.discard(MATRIX[key])
        self.run(gap)

    def type(self, text):
        for ch in text:
            self.press(ch)

    # --- the 6502 ---------------------------------------------------------------
    def push(self, v):
        self.mem[0x100 + self.sp] = v & 0xFF
        self.sp = (self.sp - 1) & 0xFF

    def pull(self):
        self.sp = (self.sp + 1) & 0xFF
        return self.mem[0x100 + self.sp]

    def nz(self, v):
        v &= 0xFF
        self.p = (self.p & 0x7D) | (v & 0x80) | (0 if v else 0x02)
        return v

    def addr(self, mode):
        """The operand's address (or None for implied/accumulator/immediate)."""
        pc = self.pc
        if mode == "imm":
            self.pc += 1
            return pc
        if mode == "zp":
            self.pc += 1
            return self.mem[pc]
        if mode == "zpx":
            self.pc += 1
            return (self.mem[pc] + self.x) & 0xFF
        if mode == "zpy":
            self.pc += 1
            return (self.mem[pc] + self.y) & 0xFF
        if mode == "abs":
            self.pc += 2
            return self.mem[pc] | self.mem[pc + 1] << 8
        if mode == "abx":
            self.pc += 2
            return ((self.mem[pc] | self.mem[pc + 1] << 8) + self.x) & 0xFFFF
        if mode == "aby":
            self.pc += 2
            return ((self.mem[pc] | self.mem[pc + 1] << 8) + self.y) & 0xFFFF
        if mode == "izx":
            self.pc += 1
            z = (self.mem[pc] + self.x) & 0xFF
            return self.mem[z] | self.mem[(z + 1) & 0xFF] << 8
        if mode == "izy":
            self.pc += 1
            z = self.mem[pc]
            return ((self.mem[z] | self.mem[(z + 1) & 0xFF] << 8) + self.y) & 0xFFFF
        if mode == "ind":
            self.pc += 2
            a = self.mem[pc] | self.mem[pc + 1] << 8
            return self.mem[a] | self.mem[(a & 0xFF00) | ((a + 1) & 0xFF)] << 8
        if mode == "rel":
            self.pc += 1
            o = self.mem[pc]
            return (self.pc + (o - 256 if o & 0x80 else o)) & 0xFFFF
        return None

    def step(self):
        op = self.mem[self.pc]
        entry = OPS.get(op)
        if entry is None:
            raise RuntimeError(f"opcode ${op:02X} at ${self.pc:04X}")
        name, mode, cyc = entry
        self.pc = (self.pc + 1) & 0xFFFF
        self.cycles += cyc
        a = self.addr(mode)
        getattr(self, "op_" + name)(a, mode)
        if self.cycles >= self.next_jiffy:
            self.jiffies()

    def jiffies(self):
        """The jiffy clock ($A0-$A2, high byte first) up to the cycles now."""
        while self.cycles >= self.next_jiffy:
            self.next_jiffy += CYCLES_PER_JIFFY
            for a in (0xA2, 0xA1, 0xA0):
                self.mem[a] = (self.mem[a] + 1) & 0xFF
                if self.mem[a]:
                    break

    def val(self, a, mode):
        return self.a if mode == "acc" else self.read(a)

    def put(self, a, mode, v):
        if mode == "acc":
            self.a = v & 0xFF
        else:
            self.write(a, v & 0xFF)

    # loads, stores, transfers
    def op_lda(self, a, m): self.a = self.nz(self.read(a))
    def op_ldx(self, a, m): self.x = self.nz(self.read(a))
    def op_ldy(self, a, m): self.y = self.nz(self.read(a))
    def op_sta(self, a, m): self.write(a, self.a)
    def op_stx(self, a, m): self.write(a, self.x)
    def op_sty(self, a, m): self.write(a, self.y)
    def op_tax(self, a, m): self.x = self.nz(self.a)
    def op_tay(self, a, m): self.y = self.nz(self.a)
    def op_txa(self, a, m): self.a = self.nz(self.x)
    def op_tya(self, a, m): self.a = self.nz(self.y)
    def op_tsx(self, a, m): self.x = self.nz(self.sp)
    def op_txs(self, a, m): self.sp = self.x
    def op_pha(self, a, m): self.push(self.a)
    def op_php(self, a, m): self.push(self.p | 0x30)
    def op_pla(self, a, m): self.a = self.nz(self.pull())
    def op_plp(self, a, m): self.p = (self.pull() & 0xEF) | 0x20

    # arithmetic and logic
    def op_adc(self, a, m):
        if self.p & 0x08:
            raise RuntimeError("decimal mode")
        v = self.read(a)
        r = self.a + v + (self.p & 1)
        self.p = (self.p & 0xBE) | (1 if r > 0xFF else 0) | (0x40 if (~(self.a ^ v) & (self.a ^ r) & 0x80) else 0)
        self.a = self.nz(r)

    def op_sbc(self, a, m):
        if self.p & 0x08:
            raise RuntimeError("decimal mode")
        v = self.read(a) ^ 0xFF
        r = self.a + v + (self.p & 1)
        self.p = (self.p & 0xBE) | (1 if r > 0xFF else 0) | (0x40 if (~(self.a ^ v) & (self.a ^ r) & 0x80) else 0)
        self.a = self.nz(r)

    def op_and(self, a, m): self.a = self.nz(self.a & self.read(a))
    def op_ora(self, a, m): self.a = self.nz(self.a | self.read(a))
    def op_eor(self, a, m): self.a = self.nz(self.a ^ self.read(a))

    def compare(self, r, v):
        self.p = (self.p & 0xFE) | (1 if r >= v else 0)
        self.nz(r - v)

    def op_cmp(self, a, m): self.compare(self.a, self.read(a))
    def op_cpx(self, a, m): self.compare(self.x, self.read(a))
    def op_cpy(self, a, m): self.compare(self.y, self.read(a))

    def op_bit(self, a, m):
        v = self.read(a)
        self.p = (self.p & 0x3D) | (v & 0xC0) | (0 if v & self.a else 0x02)

    def op_inc(self, a, m): self.write(a, self.nz(self.read(a) + 1))
    def op_dec(self, a, m): self.write(a, self.nz(self.read(a) - 1))
    def op_inx(self, a, m): self.x = self.nz(self.x + 1)
    def op_iny(self, a, m): self.y = self.nz(self.y + 1)
    def op_dex(self, a, m): self.x = self.nz(self.x - 1)
    def op_dey(self, a, m): self.y = self.nz(self.y - 1)

    def op_asl(self, a, m):
        v = self.val(a, m)
        self.p = (self.p & 0xFE) | (v >> 7)
        self.put(a, m, self.nz(v << 1))

    def op_lsr(self, a, m):
        v = self.val(a, m)
        self.p = (self.p & 0xFE) | (v & 1)
        self.put(a, m, self.nz(v >> 1))

    def op_rol(self, a, m):
        v = self.val(a, m)
        c = self.p & 1
        self.p = (self.p & 0xFE) | (v >> 7)
        self.put(a, m, self.nz((v << 1) | c))

    def op_ror(self, a, m):
        v = self.val(a, m)
        c = self.p & 1
        self.p = (self.p & 0xFE) | (v & 1)
        self.put(a, m, self.nz((v >> 1) | (c << 7)))

    # jumps and branches
    def op_jmp(self, a, m): self.pc = a

    def op_jsr(self, a, m):
        r = (self.pc - 1) & 0xFFFF
        self.push(r >> 8)
        self.push(r & 0xFF)
        self.pc = a

    def op_rts(self, a, m):
        lo = self.pull()
        self.pc = ((self.pull() << 8 | lo) + 1) & 0xFFFF

    def op_rti(self, a, m):
        self.p = (self.pull() & 0xEF) | 0x20
        lo = self.pull()
        self.pc = self.pull() << 8 | lo

    def op_brk(self, a, m):
        raise RuntimeError(f"BRK at ${(self.pc - 1) & 0xFFFF:04X}")

    def branch(self, a, cond):
        if cond:
            self.pc = a
            self.cycles += 1

    def op_bpl(self, a, m): self.branch(a, not self.p & 0x80)
    def op_bmi(self, a, m): self.branch(a, self.p & 0x80)
    def op_bvc(self, a, m): self.branch(a, not self.p & 0x40)
    def op_bvs(self, a, m): self.branch(a, self.p & 0x40)
    def op_bcc(self, a, m): self.branch(a, not self.p & 0x01)
    def op_bcs(self, a, m): self.branch(a, self.p & 0x01)
    def op_bne(self, a, m): self.branch(a, not self.p & 0x02)
    def op_beq(self, a, m): self.branch(a, self.p & 0x02)

    # flags
    def op_clc(self, a, m): self.p &= 0xFE
    def op_sec(self, a, m): self.p |= 0x01
    def op_cli(self, a, m): self.p &= 0xFB
    def op_sei(self, a, m): self.p |= 0x04
    def op_cld(self, a, m): self.p &= 0xF7
    def op_sed(self, a, m): self.p |= 0x08
    def op_clv(self, a, m): self.p &= 0xBF
    def op_nop(self, a, m): pass


def _ops():
    t = {}
    groups = {  # name: {mode: opcode}
        "adc": {"imm": 0x69, "zp": 0x65, "zpx": 0x75, "abs": 0x6D, "abx": 0x7D, "aby": 0x79, "izx": 0x61, "izy": 0x71},
        "and": {"imm": 0x29, "zp": 0x25, "zpx": 0x35, "abs": 0x2D, "abx": 0x3D, "aby": 0x39, "izx": 0x21, "izy": 0x31},
        "cmp": {"imm": 0xC9, "zp": 0xC5, "zpx": 0xD5, "abs": 0xCD, "abx": 0xDD, "aby": 0xD9, "izx": 0xC1, "izy": 0xD1},
        "eor": {"imm": 0x49, "zp": 0x45, "zpx": 0x55, "abs": 0x4D, "abx": 0x5D, "aby": 0x59, "izx": 0x41, "izy": 0x51},
        "lda": {"imm": 0xA9, "zp": 0xA5, "zpx": 0xB5, "abs": 0xAD, "abx": 0xBD, "aby": 0xB9, "izx": 0xA1, "izy": 0xB1},
        "ora": {"imm": 0x09, "zp": 0x05, "zpx": 0x15, "abs": 0x0D, "abx": 0x1D, "aby": 0x19, "izx": 0x01, "izy": 0x11},
        "sbc": {"imm": 0xE9, "zp": 0xE5, "zpx": 0xF5, "abs": 0xED, "abx": 0xFD, "aby": 0xF9, "izx": 0xE1, "izy": 0xF1},
        "sta": {"zp": 0x85, "zpx": 0x95, "abs": 0x8D, "abx": 0x9D, "aby": 0x99, "izx": 0x81, "izy": 0x91},
        "ldx": {"imm": 0xA2, "zp": 0xA6, "zpy": 0xB6, "abs": 0xAE, "aby": 0xBE},
        "ldy": {"imm": 0xA0, "zp": 0xA4, "zpx": 0xB4, "abs": 0xAC, "abx": 0xBC},
        "stx": {"zp": 0x86, "zpy": 0x96, "abs": 0x8E},
        "sty": {"zp": 0x84, "zpx": 0x94, "abs": 0x8C},
        "cpx": {"imm": 0xE0, "zp": 0xE4, "abs": 0xEC},
        "cpy": {"imm": 0xC0, "zp": 0xC4, "abs": 0xCC},
        "bit": {"zp": 0x24, "abs": 0x2C},
        "inc": {"zp": 0xE6, "zpx": 0xF6, "abs": 0xEE, "abx": 0xFE},
        "dec": {"zp": 0xC6, "zpx": 0xD6, "abs": 0xCE, "abx": 0xDE},
        "asl": {"acc": 0x0A, "zp": 0x06, "zpx": 0x16, "abs": 0x0E, "abx": 0x1E},
        "lsr": {"acc": 0x4A, "zp": 0x46, "zpx": 0x56, "abs": 0x4E, "abx": 0x5E},
        "rol": {"acc": 0x2A, "zp": 0x26, "zpx": 0x36, "abs": 0x2E, "abx": 0x3E},
        "ror": {"acc": 0x6A, "zp": 0x66, "zpx": 0x76, "abs": 0x6E, "abx": 0x7E},
        "jmp": {"abs": 0x4C, "ind": 0x6C},
        "jsr": {"abs": 0x20},
    }
    cyc = {"imm": 2, "zp": 3, "zpx": 4, "zpy": 4, "abs": 4, "abx": 4, "aby": 4, "izx": 6, "izy": 5, "acc": 2,
           "ind": 5}
    for name, modes in groups.items():
        for mode, code in modes.items():
            t[code] = (name, mode, cyc[mode] + (2 if name in ("inc", "dec", "asl", "lsr", "rol", "ror")
                                               and mode != "acc" else 0) - (1 if name == "jmp" else 0)
                       + (2 if name == "jsr" else 0))
    for name, code in (("bpl", 0x10), ("bmi", 0x30), ("bvc", 0x50), ("bvs", 0x70), ("bcc", 0x90),
                       ("bcs", 0xB0), ("bne", 0xD0), ("beq", 0xF0)):
        t[code] = (name, "rel", 2)
    for name, code, c in (("brk", 0x00, 7), ("rti", 0x40, 6), ("rts", 0x60, 6), ("php", 0x08, 3), ("plp", 0x28, 4),
                          ("pha", 0x48, 3), ("pla", 0x68, 4), ("dey", 0x88, 2), ("tay", 0xA8, 2), ("iny", 0xC8, 2),
                          ("inx", 0xE8, 2), ("clc", 0x18, 2), ("sec", 0x38, 2), ("cli", 0x58, 2), ("sei", 0x78, 2),
                          ("tya", 0x98, 2), ("clv", 0xB8, 2), ("cld", 0xD8, 2), ("sed", 0xF8, 2), ("txa", 0x8A, 2),
                          ("txs", 0x9A, 2), ("tax", 0xAA, 2), ("tsx", 0xBA, 2), ("dex", 0xCA, 2), ("nop", 0xEA, 2)):
        t[code] = (name, "imp", c)
    return t


OPS = _ops()
