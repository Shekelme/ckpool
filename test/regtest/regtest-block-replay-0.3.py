#!/usr/bin/env python3
"""Independent recovery of CKPool's saved blocks, for isolated Regtest ONLY.

No external dependencies. Never uses mainnet RPC or the observer node C.
Pending blocks are retried until both nodes know them; active and side
branches are archived separately and continue to be observed. No archive
file alone is proof of current active-chain membership.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import select
import struct
import stat
import subprocess
import time
import tempfile

LAB = Path.home() / "btc-regtest-lab"
NODES = {"a": 18443, "b": 18453}
GENESIS = "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206"
POW_BITS = 0x207FFFFF
MAX_HEX = 8_000_000  # 4 MB serialized block, plus final newline
PATTERN = re.compile(r"pending-block-([1-9][0-9]{0,9})-([0-9a-f]{64})\.hex")
CANDIDATE = re.compile(r"(pending|confirmed|known)-block-([1-9][0-9]{0,9})-([0-9a-f]{64})\.hex")
LOG = logging.getLogger("block-replay")


class RPCError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def rpc(node, method, *args, stdin=None):
    cmd = [
        str(LAB / "bitcoin-32.1/bin/bitcoin-cli"),
        "-regtest", f"-datadir={LAB / ('node-' + node)}",
        "-rpcconnect=127.0.0.1", f"-rpcport={NODES[node]}",
        "-rpcclienttimeout=3",
    ]
    if stdin is not None:
        cmd.append("-stdin")
    cmd.extend((method, *map(str, args)))
    try:
        p = subprocess.run(cmd, input=stdin, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, timeout=5,
                           check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RPCError(type(e).__name__) from e
    if p.returncode:
        # CLI may print the RPC error code; avoid dumping configuration or
        # credentials from arbitrary stderr into the journal.
        match = re.search(r"error code:\s*(-?\d+)", p.stderr)
        code = int(match.group(1)) if match else None
        raise RPCError(f"RPC error {code}" if match else "RPC unavailable", code)
    output = p.stdout.strip()
    if not output:
        return None
    try:
        return json.loads(output)
    except ValueError:
        return output


def verify_node(node):
    info = rpc(node, "getblockchaininfo")
    if not isinstance(info, dict) or info.get("chain") != "regtest":
        raise RPCError("refusing non-Regtest node")
    if rpc(node, "getblockhash", 0) != GENESIS:
        raise RPCError("refusing unexpected genesis")


def read_candidate(path):
    match = CANDIDATE.fullmatch(path.name)
    if not match:
        raise ValueError("invalid filename")
    height, expected_hash = int(match.group(2)), match.group(3)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_HEX + 2:
            raise ValueError("invalid file type or size")
        raw = f.read(MAX_HEX + 3)
    if len(raw) > MAX_HEX + 2:
        raise ValueError("oversized file")
    raw = raw.rstrip(b"\r\n")
    if len(raw) < 162 or len(raw) > MAX_HEX or len(raw) % 2:
        raise ValueError("invalid hex length")
    if re.fullmatch(rb"[0-9a-fA-F]+", raw) is None:
        raise ValueError("invalid hex")
    block = bytes.fromhex(raw.decode("ascii"))
    header = block[:80]
    digest = hashlib.sha256(hashlib.sha256(header).digest()).digest()
    if digest[::-1].hex() != expected_hash:
        raise ValueError("header hash differs from filename")
    if int.from_bytes(header[72:76], "little") != POW_BITS:
        raise ValueError("unexpected Regtest target")
    if int.from_bytes(digest, "little") > (0x7FFFFF << 232):
        raise ValueError("invalid proof of work")
    parent = header[4:36][::-1].hex()
    return height, expected_hash, parent, raw.decode("ascii") + "\n"


def header_info(node, block_hash):
    try:
        h = rpc(node, "getblockheader", block_hash, "true")
    except RPCError as e:
        if e.code == -5:  # unknown block hash
            return None
        raise
    if not isinstance(h, dict) or h.get("hash") != block_hash:
        raise RPCError("unexpected getblockheader response")
    return h


def is_active(h, height):
    return (h is not None and h.get("height") == height
            and isinstance(h.get("confirmations"), int)
            and h["confirmations"] > 0)


def assess(node, candidate):
    """Distinguish active chain, stored side-block body, and header only."""
    height, block_hash, _, hex_data = candidate
    h = header_info(node, block_hash)
    if h is None:
        return "missing", None
    if h.get("height") != height:
        return "height_mismatch", None
    if is_active(h, height):
        return "active", h["confirmations"]
    if h.get("confirmations") != -1:
        return "unknown_status", None
    try:
        body = rpc(node, "getblock", block_hash, 0)
    except RPCError as e:
        if e.code in (-1, -5):
            return "header_only", -1
        raise
    if not isinstance(body, str) or body.lower() != hex_data.strip().lower():
        return "body_mismatch", -1
    # Known body outside active chain, not necessarily fully validated.
    return "side_known", -1


def deliver(node, candidate, pending):
    height, block_hash, parent, hex_data = candidate
    status, conf = assess(node, candidate)
    if not pending or status not in ("missing", "header_only"):
        return status, conf, "observed"
    ph = header_info(node, parent)
    if ph is None:
        return status, conf, "parent missing; retry later"
    if ph.get("height") != height - 1:
        return "height_mismatch", None, "parent height differs from filename"
    result = rpc(node, "submitblock", stdin=hex_data)
    status, conf = assess(node, candidate)
    return status, conf, "submitblock=" + str(result)[:120]


def archive(path, prefix):
    dest = path.with_name(path.name.replace("pending-", prefix + "-", 1))
    # Create an archive without overwriting an existing file. If we crash
    # after linking but before removing the pending name, the next pass
    # can safely finish the operation after verifying identical bytes.
    try:
        os.link(path, dest, follow_symlinks=False)
    except FileExistsError:
        if dest.is_symlink() or not dest.is_file() or dest.read_bytes() != path.read_bytes():
            raise ValueError("conflicting archive; pending file retained")
    fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
        # There must always be at least one durable copy.
        if dest.is_symlink() or not dest.is_file() or dest.read_bytes() != path.read_bytes():
            raise ValueError("archive differs from pending file")
        path.unlink()
        os.fsync(fd)
    finally:
        os.close(fd)
    return dest


def changed(state, key, message, level=logging.INFO):
    if state.get(key) != message:
        LOG.log(level, "%s: %s", key, message)
        state[key] = message


def deliver_node(node, candidates):
    try:
        verify_node(node)
    except RPCError as e:
        return str(e), {}
    results = {}
    for path, candidate in candidates:
        try:
            status, conf, detail = deliver(node, candidate, bool(PATTERN.fullmatch(path.name)))
        except RPCError as e:
            status, conf, detail = "unavailable", None, str(e)
        results[path] = {"state": status, "confirmations": conf, "detail": detail}
        if detail.startswith("submitblock="):
            LOG.info("SUBMIT %s / Core %s: %s (%s)", path.name, node.upper(), status, detail)
    return "Regtest RPC ready", results


def overall(nodes, ever_active):
    states = [nodes[n]["state"] for n in NODES]
    if all(s == "active" for s in states):
        return "active_on_both"
    if "active" in states:
        return "active_on_one"
    if all(s == "side_known" for s in states):
        return "reorged" if ever_active else "side_branch"
    if "body_mismatch" in states or "height_mismatch" in states:
        return "review_required"
    return "unresolved"


def pass_once(spool, state, history, known_active):
    files = sorted((p for p in spool.glob("*-block-*.hex")
                    if CANDIDATE.fullmatch(p.name)),
                   key=lambda p: (not bool(PATTERN.fullmatch(p.name)),
                                  int(CANDIDATE.fullmatch(p.name)[2]), p.name))
    by_hash = {}
    for path in files:
        try:
            candidate = read_candidate(path)
            h = candidate[1]
            if h in by_hash:
                if by_hash[h] is None or by_hash[h][1] != candidate:
                    changed(state, path.name, "conflicting candidate copies; retained", logging.ERROR)
                    by_hash[h] = None
                continue
            by_hash[h] = (path, candidate)
        except (ValueError, OSError, TypeError) as e:
            changed(state, path.name, f"invalid candidate; retained: {e}", logging.ERROR)
    candidates = [x for x in by_hash.values() if x is not None]
    for h, row in history.items():
        if h not in by_hash or by_hash[h] is None:
            row["status"] = "file_missing_or_conflicting"
            row["nodes"] = {n: {"state": "not_checked", "confirmations": None} for n in NODES}
    if not candidates:
        return sum(1 for _ in spool.glob("pending-block-*.hex"))
    observed = {p: {n: {"state": "unavailable", "confirmations": None}
                    for n in NODES} for p, _ in candidates}
    with ThreadPoolExecutor(max_workers=len(NODES), thread_name_prefix="replay") as pool:
        futures = {pool.submit(deliver_node, node, candidates): node for node in NODES}
        for f in as_completed(futures):
            node = futures[f]
            health, results = f.result()
            changed(state, f"Core {node.upper()}", health,
                    logging.INFO if health == "Regtest RPC ready" else logging.WARNING)
            for path, result in results.items():
                observed[path][node] = {"state": result["state"],
                                        "confirmations": result["confirmations"]}
                changed(state, f"{path.name} / Core {node.upper()}", result["state"],
                        logging.INFO if result["state"] in ("active", "side_known") else logging.WARNING)
    for path, candidate in candidates:
        height, h, _, _ = candidate
        nodes = observed[path]
        old = history.get(h, {})
        ever_active = (bool(old.get("ever_active")) or h in known_active
                       or path.name.startswith("confirmed-")
                       or any(v["state"] == "active" for v in nodes.values()))
        # A block may have entered and left the active chain while this
        # service was not observing it. Look for explicit verification
        # in CKPool's journal once when a new candidate is discovered.
        if not old and not ever_active and all(v["state"] == "side_known" for v in nodes.values()):
            known_active.update(read_verified_log(spool))
            ever_active = h in known_active
        status = overall(nodes, ever_active)
        if old.get("status") != status:
            LOG.log(logging.WARNING if status == "reorged" else logging.INFO,
                    "BLOCK %d %s: %s -> %s", height, h, old.get("status", "new"), status)
        if PATTERN.fullmatch(path.name) and all(v["state"] in ("active", "side_known")
                                               for v in nodes.values()):
            prefix = "confirmed" if status == "active_on_both" else "known"
            try:
                path = archive(path, prefix)
                LOG.info("ARCHIVED %s (%s)", path.name, status)
            except (OSError, ValueError) as e:
                changed(state, path.name, f"archive: {e}", logging.ERROR)
        history[h] = {"height": height, "hash": h, "file": path.name,
                      "ever_active": ever_active, "status": status, "nodes": nodes}
    return sum(1 for _ in spool.glob("pending-block-*.hex"))


def read_history(spool):
    path = spool / "block-status.json"
    if not path.exists():
        return {}
    with path.open() as f:
        data = json.load(f)
    if data.get("schema") != 1 or not isinstance(data.get("blocks"), dict):
        raise ValueError("unexpected block-status.json schema")
    return data["blocks"]


def read_verified_log(spool):
    # Only the new explicit active-chain evidence counts, never the older
    # "Solved and confirmed" message that was shown to be ambiguous.
    hashes = set()
    pattern = re.compile(r"Block [0-9]+ ([0-9a-f]{64}) verified in active chain on bitcoind ")
    try:
        with (spool / "ckpool-regtest.log").open(errors="replace") as f:
            for line in f:
                if match := pattern.search(line):
                    hashes.add(match[1])
    except OSError as e:
        LOG.warning("No historical CKPool chain evidence: %s", e)
    return hashes


def write_history(spool, history):
    fd, tmp = tempfile.mkstemp(prefix=".block-status-", dir=spool)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"schema": 1, "checked_at": time.time(), "blocks": history}, f,
                      indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, spool / "block-status.json")
        dirfd = os.open(spool, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class SpoolWatch:
    """Linux inotify wake-up on a fully written/renamed pending file.
    Polling remains a fallback for missed events and retries."""
    IN_CLOSE_WRITE = 0x00000008
    IN_MOVED_TO = 0x00000080
    IN_Q_OVERFLOW = 0x00004000
    IN_IGNORED = 0x00008000
    EVENT = struct.Struct("iIII")

    def __init__(self, path):
        self.fd = -1
        self.poller = None
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            init = libc.inotify_init1
            init.argtypes, init.restype = [ctypes.c_int], ctypes.c_int
            add = libc.inotify_add_watch
            add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            add.restype = ctypes.c_int
            self.fd = init(os.O_CLOEXEC | os.O_NONBLOCK)
            if self.fd < 0:
                raise OSError(ctypes.get_errno(), "inotify_init1")
            if add(self.fd, os.fsencode(path),
                   self.IN_MOVED_TO | self.IN_CLOSE_WRITE) < 0:
                raise OSError(ctypes.get_errno(), "inotify_add_watch")
            self.poller = select.poll()
            self.poller.register(self.fd, select.POLLIN)
            LOG.info("Spool watch active (inotify)")
        except (OSError, AttributeError) as e:
            self.close()
            LOG.warning("No inotify (%s); using periodic scan", e)

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self.poller = None

    def wait(self, interval):
        if self.poller is None:
            time.sleep(interval)
            return
        deadline = time.monotonic() + interval
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            events = self.poller.poll(max(1, int(left * 1000)))
            if not events:
                return
            if any(mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL)
                   for _, mask in events):
                self.close()
                return
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                continue
            off = 0
            while off + self.EVENT.size <= len(data):
                wd, mask, cookie, size = self.EVENT.unpack_from(data, off)
                off += self.EVENT.size
                name = data[off:off + size].split(b"\0", 1)[0]
                off += size
                if mask & self.IN_IGNORED:
                    self.close()
                    return
                if mask & self.IN_Q_OVERFLOW:
                    return
                if PATTERN.fullmatch(os.fsdecode(name)):
                    return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="retry continuously")
    parser.add_argument("--interval", type=float, default=5.0, help="seconds between passes")
    args = parser.parse_args()
    if not 1 <= args.interval <= 300:
        parser.error("--interval must be between 1 and 300 seconds")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    spool = LAB / "logs"
    if not spool.is_dir():
        parser.error(f"missing lab spool: {spool}")
    lockfd = os.open(spool / ".block-replay.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lockfd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("another replay process is already running")
        state = {}
        LOG.info("Replay 0.3 started, parallel Regtest A/B (%s)", spool)
        history = read_history(spool)
        known_active = read_verified_log(spool)
        watcher = SpoolWatch(spool) if args.watch else None
        try:
            while True:
                count = pass_once(spool, state, history, known_active)
                write_history(spool, history)
                changed(state, "queue", f"{count} pending file(s)")
                if not args.watch:
                    return 1 if count else 0
                watcher.wait(args.interval)
        except KeyboardInterrupt:
            return 0
        finally:
            if watcher is not None:
                watcher.close()


if __name__ == "__main__":
    raise SystemExit(main())
