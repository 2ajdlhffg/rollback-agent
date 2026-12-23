"""EvidenceLedger: JSONL 只追加证据账本。seq 连续性是自主性自证依据。"""
import hashlib
import json
import os
import time

EVENT_TYPES = ("plan", "retrieve", "edit", "tool", "test", "model_call", "budget", "error")


def _iso(ts=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts or time.time()))


class EvidenceLedger:
    def __init__(self, path):
        self.path = path
        self.seq = 0
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # 只追加：不截断已有账本；续写时从已有行数接续 seq
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.seq = sum(1 for line in f if line.strip())
        self._fh = open(path, "a", encoding="utf-8")

    def emit(self, type_, payload):
        if type_ not in EVENT_TYPES:
            raise ValueError(f"unknown ledger event type: {type_}")
        self.seq += 1
        rec = {"seq": self.seq, "ts": _iso(), "type": type_, "payload": payload}
        try:
            line = json.dumps(rec, ensure_ascii=False)
        except (TypeError, ValueError):
            rec = {"seq": self.seq, "ts": rec["ts"], "type": type_,
                   "payload": {"unserializable_payload_repr": repr(payload)[:2000]}}
            line = json.dumps(rec, ensure_ascii=False)
        self._fh.write(line + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())
        return rec

    def close(self):
        if not self._fh.closed:
            self._fh.close()


def digest(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
