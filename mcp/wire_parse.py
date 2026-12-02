"""Incremental Open Connect message parsing for wire_collector.py.

tshark emits one line per TCP segment that carries payload:
    stream <TAB> srcport <TAB> seq_raw <TAB> len <TAB> payload-hex <TAB> epoch
StreamAssembler keeps a byte buffer per (stream, direction), drops segments it
has already seen (loopback retransmissions), and yields each complete top-level
JSON object as soon as its closing brace arrives. Nothing is ever re-read.

epoch is the packet's capture time (frame.time_epoch, Unix seconds, the clock
time.time() reads), taken by the capture driver: earlier and steadier than any
time this side of tshark's pipe. A message is stamped with the capture time of
the segment its first byte arrived in.
"""
import json

TSHARK_FIELDS = ["tcp.stream", "tcp.srcport", "tcp.seq_raw", "tcp.len", "tcp.payload",
                 "frame.time_epoch"]


def split_json_objects(text):
    """Scan text for complete top-level {"DeviceID"...} / {"Code"...} objects.
    Returns (objects, consumed): consumed is the index after the last complete
    object, or the start of an unfinished one, so the caller keeps the tail.

    Brace-depth scanner rather than a regex: Code 200/202 acks ("Player":null)
    close after a single '}', which a '}}' regex would swallow."""
    objects, i, n = [], 0, len(text)
    keep_from = None
    while i < n:
        start = text.find('{"', i)
        if start == -1:
            break
        if not (text.startswith('{"DeviceID"', start) or text.startswith('{"Code"', start)):
            # Could be the first bytes of a key that hasn't fully arrived yet
            if n - start < len('{"DeviceID"'):
                keep_from = start
                break
            i = start + 1
            continue
        depth, in_string, escape, j = 0, False, False, start
        closed = False
        while j < n:
            c = text[j]
            if in_string:
                if escape:
                    escape = False
                elif c == "\\":
                    escape = True
                elif c == '"':
                    in_string = False
            elif c == '"':
                in_string = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    objects.append(text[start:j + 1])
                    closed = True
                    break
            j += 1
        if not closed:
            keep_from = start
            break
        i = j + 1
    consumed = keep_from if keep_from is not None else (i if objects else n)
    return objects, consumed


class StreamAssembler:
    def __init__(self):
        self.buffers = {}   # (stream, srcport) -> str
        self.next_seq = {}  # (stream, srcport) -> seq_raw expected next
        self.tail_epoch = {}  # (stream, srcport) -> capture time of the buffered tail's first byte

    def feed_line(self, line):
        """Feed one tshark fields line; return the list of decoded messages it completed."""
        return [msg for msg, _ in self.feed_line_timed(line)]

    def feed_line_timed(self, line):
        """Like feed_line, as (message, capture epoch or None) pairs. The epoch
        is None for lines without the time field (an older field list)."""
        parts = line.rstrip("\r\n").split("\t")
        if len(parts) < 5 or not parts[4]:
            return []
        stream, srcport, seq, length, payload = parts[:5]
        try:
            seq, length = int(seq), int(length)
            data = bytes.fromhex(payload.replace(":", ""))
        except ValueError:
            return []
        try:
            epoch = float(parts[5]) if len(parts) > 5 and parts[5] else None
        except ValueError:
            epoch = None
        key = (stream, srcport)
        expected = self.next_seq.get(key)
        if expected is not None:
            if seq + length <= expected:
                return []                       # retransmission of bytes already seen
            if seq < expected:
                data = data[expected - seq:]    # partial overlap
        self.next_seq[key] = seq + length

        carried = self.buffers.get(key, "")
        text = carried + data.decode("utf-8", errors="replace")
        objects, consumed = split_json_objects(text)
        self.buffers[key] = text[consumed:]
        # The first object completed here began in an earlier segment if there
        # was a buffered tail; any later one began in this segment. Likewise a
        # tail left over is the earlier one still waiting, unless it starts here.
        first_epoch = self.tail_epoch.get(key, epoch) if carried else epoch
        if self.buffers[key]:
            self.tail_epoch[key] = first_epoch if (carried and not objects) else epoch
        else:
            self.tail_epoch.pop(key, None)
        out = []
        for i, obj in enumerate(objects):
            try:
                out.append((json.loads(obj), first_epoch if i == 0 else epoch))
            except json.JSONDecodeError:
                continue
        return out
