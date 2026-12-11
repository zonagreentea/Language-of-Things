#!/usr/bin/env python3
"""Single-file LoT communication runtime for .l proxy files.

The parser uses the repository's block-oriented .L style. A proxy file is a
local/shared-filesystem mailbox and device profile; it is not executable LoT
source and does not provide cryptographic device identity.

Example proxy profile:

COMMUNICATION_PROXY node_a {
    DEVICE = "node_a"
    PEER = "node_b"
    MAILBOX = "node_b.l"
    DeviceAuthorized = true

    signal Out(t) ∈ {0,1}
    signal In(t)  ∈ {0,1}
    clock t = tick

    ConsentInput {
        UserID = "operator-1"
        ConnectionID = "a-b"
        Granted = true
        Scope = ["connection.connect", "tick.send", "tick.receive", "device.command"]
        ExpiresAt = "2026-12-31T23:59:59Z"
    }

    TICK {
        L = 1
        M = 0
    }
}

Create a matching profile for node_b whose PEER and MAILBOX point back to
node_a. The target .l file receives DELIVERY blocks. The two files must live
on a shared filesystem that supports advisory file locks.

Commands:
    python lot_communication.py init node_a.l --device node_a --peer node_b --mailbox node_b.l
    python lot_communication.py connect node_a.l
    python lot_communication.py send node_a.l
    python lot_communication.py receive node_b.l
    python lot_communication.py revoke node_a.l

Consent is explicit input in ConsentInput. Each operation rechecks grant,
identity, connection, expiry, revocation, scope, and device authorization.
L and M remain separate tick bits; M is only executable when L=1 and the
device.command scope is present. This script relays bits to files; it does
not drive physical hardware. A hardware runtime must independently enforce
device authorization at the device boundary.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

IDENTIFIER = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
PROFILE_RE = re.compile(
    r"(?m)^[ \t]*COMMUNICATION_PROXY[ \t]+([A-Za-z0-9_.-]+)[ \t]*\{"
)
ASSIGNMENT_RE = re.compile(
    r"^[ \t]*([A-Za-z][A-Za-z0-9_]*)[ \t]*=[ \t]*(.*?)[ \t]*$"
)


class CodecError(Exception):
    """Invalid proxy syntax or an unauthorized operation."""


def _matching_brace(text: str, opening: int) -> int:
    depth = 0
    quoted = False
    escaped = False
    in_comment = False
    for index in range(opening, len(text)):
        char = text[index]
        if in_comment:
            if char == "\n":
                in_comment = False
            continue
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
        elif char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            in_comment = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
    raise CodecError("Unclosed .L block")


def _extract_block(text: str, label: str, *, with_name: bool = False):
    if with_name:
        match = PROFILE_RE.search(text)
        if not match:
            raise CodecError("Missing COMMUNICATION_PROXY <device> block")
        name = match.group(1)
        opening = match.end() - 1
    else:
        match = re.search(r"(?m)^[ \t]*" + re.escape(label) + r"[ \t]*\{", text)
        if not match:
            raise CodecError("Missing " + label + " block")
        name = None
        opening = match.end() - 1
    closing = _matching_brace(text, opening)
    return name, text[opening + 1:closing], match.start(), closing + 1


def _extract_all_blocks(text: str, label: str) -> list[str]:
    found: list[str] = []
    pattern = re.compile(r"(?m)^[ \t]*" + re.escape(label) + r"[ \t]*\{")
    cursor = 0
    while True:
        match = pattern.search(text, cursor)
        if not match:
            return found
        opening = match.end() - 1
        closing = _matching_brace(text, opening)
        found.append(text[opening + 1:closing])
        cursor = closing + 1


def _without_nested_blocks(body: str) -> str:
    """Keep only scalar lines; nested DSL blocks are parsed separately."""
    output: list[str] = []
    skipping = False
    depth = 0
    quoted = False
    escaped = False
    for line in body.splitlines():
        if not skipping and re.match(r"^[ \t]*[A-Za-z][A-Za-z0-9_]*[ \t]*\{[ \t]*$", line):
            skipping = True
            depth = 1
            continue
        if skipping:
            for char in line:
                if quoted:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        quoted = False
                elif char == '"':
                    quoted = True
                elif char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
            if depth <= 0:
                skipping = False
            continue
        output.append(line)
    return "\n".join(output)


def _value(raw: str) -> Any:
    raw = raw.strip()
    if not raw:
        raise CodecError("Empty .L value")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        if raw.lower() == "true":
            return True
        if raw.lower() == "false":
            return False
        try:
            return int(raw)
        except ValueError:
            return raw


def _fields(body: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for line in _without_nested_blocks(body).splitlines():
        # Remove trailing // comments outside a quoted string.
        cleaned = []
        quoted = False
        escaped = False
        index = 0
        while index < len(line):
            char = line[index]
            if quoted:
                cleaned.append(char)
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
                cleaned.append(char)
            elif char == "/" and index + 1 < len(line) and line[index + 1] == "/":
                break
            else:
                cleaned.append(char)
            index += 1
        match = ASSIGNMENT_RE.match("".join(cleaned))
        if match:
            key = match.group(1).casefold()
            if key in result:
                raise CodecError("Duplicate .L field: " + match.group(1))
            result[key] = _value(match.group(2))
    return result


def _required(fields: dict[str, Any], key: str) -> Any:
    value = fields.get(key.casefold())
    if value is None or value == "":
        raise CodecError("Missing required .L field: " + key)
    return value


def _safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise CodecError(label + " must use letters, numbers, dot, underscore, or hyphen")
    return value


def _safe_ref(value: Any, label: str) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 256 or
        any(ord(char) < 32 for char in value)):
        raise CodecError(label + " must be a non-empty printable reference")
    return value.strip()


def _proxy_path(value: str, base: Path) -> Path:
    candidate = (base / value).resolve()
    if candidate.suffix.casefold() != ".l":
        raise CodecError("Proxy mailbox paths must end in .l")
    return candidate


def _parse_expiry(value: Any) -> datetime:
    if not isinstance(value, str):
        raise CodecError("ExpiresAt must be an ISO-8601 string")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        expiry = datetime.fromisoformat(normalized)
    except ValueError as error:
        raise CodecError("ExpiresAt must be an ISO-8601 timestamp") from error
    if expiry.tzinfo is None:
        raise CodecError("ExpiresAt must include a timezone")
    return expiry.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp() -> str:
    return _now().isoformat().replace("+00:00", "Z")


def _parse_proxy(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise CodecError("Cannot read proxy file " + str(path) + ": " + str(error)) from error
    device_from_block, body, _, _ = _extract_block(text, "COMMUNICATION_PROXY", with_name=True)
    outer = _fields(body)
    device = _safe_id(_required(outer, "device"), "DEVICE")
    if device != device_from_block:
        raise CodecError("COMMUNICATION_PROXY name must match DEVICE")
    peer = _safe_id(_required(outer, "peer"), "PEER")
    mailbox = _required(outer, "mailbox")
    if not isinstance(mailbox, str):
        raise CodecError("MAILBOX must be a quoted .l path")
    try:
        _, consent_body, _, _ = _extract_block(body, "ConsentInput")
        _, tick_body, _, _ = _extract_block(body, "TICK")
    except CodecError as error:
        raise CodecError(str(error) + " in " + str(path)) from error
    consent = _fields(consent_body)
    tick = _fields(tick_body)
    if not isinstance(outer.get("deviceauthorized"), bool):
        raise CodecError("DeviceAuthorized must be true or false")
    if tick.get("l") not in (0, 1) or isinstance(tick.get("l"), bool):
        raise CodecError("TICK.L must be 0 or 1")
    if tick.get("m") not in (0, 1) or isinstance(tick.get("m"), bool):
        raise CodecError("TICK.M must be 0 or 1")
    return {
        "path": path.resolve(),
        "text": text,
        "device": device,
        "peer": peer,
        "mailbox": _proxy_path(mailbox, path.resolve().parent),
        "device_authorized": outer["deviceauthorized"],
        "consent": consent,
        "tick": {"l": tick["l"], "m": tick["m"]},
    }


def _consent_fields(proxy: dict[str, Any]) -> dict[str, Any]:
    consent = proxy["consent"]
    user_id = _safe_ref(_required(consent, "userid"), "UserID")
    connection_id = _safe_id(_required(consent, "connectionid"), "ConnectionID")
    granted = _required(consent, "granted")
    scopes = _required(consent, "scope")
    expires_at = _required(consent, "expiresat")
    if not isinstance(granted, bool):
        raise CodecError("ConsentInput.Granted must be true or false")
    if not isinstance(scopes, list) or any(not isinstance(item, str) for item in scopes):
        raise CodecError("ConsentInput.Scope must be a list of strings")
    expiry = _parse_expiry(expires_at)
    return {
        "userid": user_id,
        "connectionid": connection_id,
        "granted": granted,
        "scope": sorted(set(scopes)),
        "expiresat": expiry.isoformat().replace("+00:00", "Z"),
        "expiry": expiry,
    }


def _active_consent(proxy: dict[str, Any], required_scopes: set[str]) -> dict[str, Any]:
    consent = _consent_fields(proxy)
    if not consent["granted"]:
        raise CodecError("ConsentInput.Granted is false")
    if consent["expiry"] <= _now():
        raise CodecError("Consent has expired")
    missing = required_scopes.difference(consent["scope"])
    if missing:
        raise CodecError("Consent scope is missing: " + ", ".join(sorted(missing)))
    if not proxy["device_authorized"]:
        raise CodecError("Device authorization is false")
    return consent


def _record_fields(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "connectionid": _safe_id(_required(record, "connectionid"), "ConnectionID"),
        "source": _safe_id(_required(record, "sourcedevice"), "SourceDevice"),
        "target": _safe_id(_required(record, "targetdevice"), "TargetDevice"),
        "userid": _safe_ref(_required(record, "userid"), "UserID"),
        "granted": _required(record, "granted"),
        "scope": _required(record, "scope"),
        "expiresat": _parse_expiry(_required(record, "expiresat")),
    }


def _assert_consent_matches_record(consent: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    record = _record_fields(raw)
    scopes = record["scope"]
    if not isinstance(scopes, list) or any(not isinstance(item, str) for item in scopes):
        raise CodecError("Established connection has invalid Scope")
    if (record["connectionid"] != consent["connectionid"] or
        record["userid"] != consent["userid"] or
        record["granted"] is not True or
        sorted(set(scopes)) != consent["scope"] or
        record["expiresat"] != consent["expiry"]):
        raise CodecError("Consent changed after connection; reconnect with fresh consent")
    return record


def _connection_records(proxy: dict[str, Any]) -> list[dict[str, Any]]:
    return [_fields(body) for body in _extract_all_blocks(proxy["text"], "CONNECTION_STATE")]


def _is_revoked(proxy: dict[str, Any], connection_id: str) -> bool:
    for body in _extract_all_blocks(proxy["text"], "REVOKE"):
        fields = _fields(body)
        if fields.get("connectionid") == connection_id:
            return True
    return False


def _require_connection(proxy: dict[str, Any], connection_id: str,
                        source: str, target: str, user_id: str) -> dict[str, Any]:
    if _is_revoked(proxy, connection_id):
        raise CodecError("Connection has been revoked")
    for raw in reversed(_connection_records(proxy)):
        record = _record_fields(raw)
        if (record["connectionid"] == connection_id and
            record["source"] == source and record["target"] == target and
            record["userid"] == user_id and record["granted"] is True and
            record["expiresat"] > _now()):
            return raw
    raise CodecError("No valid established connection record")


def _block(name: str, fields: dict[str, Any]) -> str:
    lines = [name + " {"]
    for key, value in fields.items():
        lines.append("    " + key + " = " + json.dumps(value, ensure_ascii=False))
    lines.append("}")
    return "\n".join(lines)


@contextmanager
def _append_locked(path: Path) -> Iterator[Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = path.open("a+", encoding="utf-8")
    except OSError as error:
        raise CodecError("Cannot open proxy mailbox " + str(path) + ": " + str(error)) from error
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0, os.SEEK_END)
        yield handle
        handle.flush()
        os.fsync(handle.fileno())
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _append(path: Path, block: str) -> None:
    if not path.exists():
        raise CodecError("Proxy mailbox does not exist: " + str(path))
    with _append_locked(path) as handle:
        handle.write("\n\n" + block + "\n")


def _audit(path: Path, event_type: str, connection_id: str,
           user_id: str, outcome: str) -> None:
    event = {
        "EventID": str(uuid.uuid4()),
        "UserReference": user_id,
        "ConnectionID": connection_id,
        "DeviceID": path.stem,
        "EventType": event_type,
        "Timestamp": _timestamp(),
        "AuthorizationState": outcome,
        "ExecutionOutcome": outcome,
    }
    try:
        _append(path, _block("AUDIT_EVENT", event))
    except CodecError:
        pass


def _peer_profile(proxy: dict[str, Any]) -> dict[str, Any]:
    peer_path = proxy["mailbox"]
    target = _parse_proxy(peer_path)
    if target["device"] != proxy["peer"]:
        raise CodecError("MAILBOX DEVICE does not match PEER")
    if target["peer"] != proxy["device"]:
        raise CodecError("Peer proxy must point back to the source DEVICE")
    if target["mailbox"] != proxy["path"]:
        raise CodecError("Peer MAILBOX must point back to the source proxy file")
    return target


def _connection_state(consent: dict[str, Any], source: str, target: str) -> str:
    values = {
        "ConnectionID": consent["connectionid"],
        "SourceDevice": source,
        "TargetDevice": target,
        "UserID": consent["userid"],
        "Granted": consent["granted"],
        "Scope": consent["scope"],
        "ExpiresAt": consent["expiresat"],
    }
    return _block("CONNECTION_STATE", values)


def command_init(args: argparse.Namespace) -> None:
    path = Path(args.path).resolve()
    if path.exists():
        raise CodecError("Refusing to overwrite existing proxy file")
    device = _safe_id(args.device, "DEVICE")
    peer = _safe_id(args.peer, "PEER")
    mailbox = Path(args.mailbox)
    if mailbox.suffix.casefold() != ".l":
        raise CodecError("--mailbox must end in .l")
    template = f'''// LoT / LTP™ v1.0
// Communication proxy profile

COMMUNICATION_PROXY {device} {{

    DEVICE = "{device}"
    PEER = "{peer}"
    MAILBOX = "{mailbox.as_posix()}"
    DeviceAuthorized = {str(args.device_authorized).lower()}

    signal Out(t) ∈ {{0,1}}
    signal In(t)  ∈ {{0,1}}
    clock t = tick

    ConsentInput {{
        UserID = ""
        ConnectionID = ""
        Granted = false
        Scope = []
        ExpiresAt = "1970-01-01T00:00:00Z"
    }}

    TICK {{
        L = 0
        M = 0
    }}

}}
'''
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(template, encoding="utf-8")
    print("Created " + str(path))


def command_connect(args: argparse.Namespace) -> None:
    source = _parse_proxy(Path(args.path).resolve())
    target = _peer_profile(source)
    consent = _active_consent(source, {"connection.connect"})
    if not target["device_authorized"]:
        _audit(source["path"], "CONNECT_DENIED", consent["connectionid"], consent["userid"], "DENIED")
        raise CodecError("Target device authorization is false")
    if consent["connectionid"] != _consent_fields(source)["connectionid"]:
        raise CodecError("ConnectionID mismatch")
    state = _connection_state(consent, source["device"], target["device"])
    _append(source["path"], state)
    _append(target["path"], state)
    _audit(source["path"], "CONNECT", consent["connectionid"], consent["userid"], "AUTHORIZED")
    _audit(target["path"], "CONNECT", consent["connectionid"], consent["userid"], "AUTHORIZED")
    print("Connected " + source["device"] + " -> " + target["device"])


def command_send(args: argparse.Namespace) -> None:
    source = _parse_proxy(Path(args.path).resolve())
    target = _peer_profile(source)
    consent = _active_consent(source, {"tick.send"})
    connection_id = consent["connectionid"]
    source_record = _require_connection(
        source, connection_id, source["device"], target["device"], consent["userid"])
    target_record = _require_connection(
        target, connection_id, source["device"], target["device"], consent["userid"])
    _assert_consent_matches_record(consent, source_record)
    _assert_consent_matches_record(consent, target_record)
    if not target["device_authorized"]:
        raise CodecError("Target device authorization is false")
    active_command = source["tick"]["l"] == 1 and source["tick"]["m"] == 1
    if active_command and "device.command" not in consent["scope"]:
        raise CodecError("Consent scope is missing: device.command")
    delivery = {
        "DeliveryID": str(uuid.uuid4()),
        "ConnectionID": connection_id,
        "SourceDevice": source["device"],
        "TargetDevice": target["device"],
        "UserID": consent["userid"],
        "Granted": True,
        "Scope": consent["scope"],
        "ExpiresAt": consent["expiresat"],
        "Timestamp": _timestamp(),
        "L": source["tick"]["l"],
        "M": source["tick"]["m"],
    }
    _append(target["path"], _block("DELIVERY", delivery))
    _audit(source["path"], "TICK_SEND", connection_id, consent["userid"], "AUTHORIZED")
    _audit(target["path"], "TICK_RECEIVE_PENDING", connection_id, consent["userid"], "AUTHORIZED")
    print("Delivered tick " + str(delivery["DeliveryID"]) + " to " + target["device"])


def command_receive(args: argparse.Namespace) -> None:
    target = _parse_proxy(Path(args.path).resolve())
    if not target["device_authorized"]:
        raise CodecError("Device authorization is false")
    deliveries = _extract_all_blocks(target["text"], "DELIVERY")
    count = 0
    for body in deliveries:
        delivery = _fields(body)
        try:
            connection_id = _safe_id(_required(delivery, "connectionid"), "ConnectionID")
            source = _safe_id(_required(delivery, "sourcedevice"), "SourceDevice")
            destination = _safe_id(_required(delivery, "targetdevice"), "TargetDevice")
            user_id = _safe_ref(_required(delivery, "userid"), "UserID")
            if destination != target["device"]:
                raise CodecError("Delivery target does not match this device")
            if delivery.get("granted") is not True:
                raise CodecError("Delivery consent is not granted")
            scopes = _required(delivery, "scope")
            if not isinstance(scopes, list) or "tick.receive" not in scopes:
                raise CodecError("Consent scope is missing: tick.receive")
            expiry = _parse_expiry(_required(delivery, "expiresat"))
            if expiry <= _now():
                raise CodecError("Consent has expired")
            raw_connection = _require_connection(target, connection_id, source, destination, user_id)
            connection = _record_fields(raw_connection)
            if (not isinstance(scopes, list) or any(not isinstance(item, str) for item in scopes) or
                sorted(set(scopes)) != sorted(set(connection["scope"])) or
                expiry != connection["expiresat"]):
                raise CodecError("Delivery consent does not match established connection")
            if (delivery.get("l") not in (0, 1) or isinstance(delivery.get("l"), bool) or
                delivery.get("m") not in (0, 1) or isinstance(delivery.get("m"), bool)):
                raise CodecError("Delivery L and M must each be 0 or 1")
            active = delivery["l"] == 1 and delivery["m"] == 1
            if active and "device.command" not in scopes:
                raise CodecError("Consent scope is missing: device.command")
            print("TICK from=" + source + " to=" + destination +
                  " L=" + str(delivery["l"]) + " M=" + str(delivery["m"]) +
                  " EFFECT_ENABLED=" + str(active).lower() +
                  " delivery=" + str(delivery.get("deliveryid", "unknown")))
            count += 1
        except CodecError as error:
            print("BLOCKED delivery: " + str(error), file=sys.stderr)
    if count == 0:
        print("No authorized deliveries")
    else:
        print("Read " + str(count) + " authorized delivery(s); mailbox retained")


def command_revoke(args: argparse.Namespace) -> None:
    source = _parse_proxy(Path(args.path).resolve())
    target = _peer_profile(source)
    raw_consent = source["consent"]
    connection_id = args.connection_id or raw_consent.get("connectionid")
    connection_id = _safe_id(connection_id, "ConnectionID")
    user_id = raw_consent.get("userid")
    if isinstance(user_id, str) and user_id.strip():
        user_id = _safe_ref(user_id, "UserID")
    else:
        user_id = "unknown"
        for raw_record in _connection_records(source):
            record = _record_fields(raw_record)
            if record["connectionid"] == connection_id:
                user_id = record["userid"]
                break
    revoke = _block("REVOKE", {
        "ConnectionID": connection_id,
        "UserReference": user_id,
        "Timestamp": _timestamp(),
    })
    _append(source["path"], revoke)
    _append(target["path"], revoke)
    _audit(source["path"], "REVOKE", connection_id, user_id, "REVOKED")
    _audit(target["path"], "REVOKE", connection_id, user_id, "REVOKED")
    print("Revoked " + connection_id + "; later sends and receives are blocked")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LoT .L file-backed communication codec")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write a proxy profile in repository .L style")
    init.add_argument("path")
    init.add_argument("--device", required=True)
    init.add_argument("--peer", required=True)
    init.add_argument("--mailbox", required=True)
    init.add_argument("--device-authorized", action="store_true",
                      help="set the independent local device gate true")
    init.set_defaults(run=command_init)

    for name, handler, help_text in (
        ("connect", command_connect, "validate consent and establish the connection"),
        ("send", command_send, "qualify and append the configured L/M tick"),
        ("receive", command_receive, "revalidate and display authorized deliveries"),
        ("revoke", command_revoke, "revoke the configured connection"),
    ):
        subcommand = sub.add_parser(name, help=help_text)
        subcommand.add_argument("path", help="source or receiving .l proxy file")
        if name == "revoke":
            subcommand.add_argument("--connection-id", help="connection to revoke if ConsentInput was cleared")
        subcommand.set_defaults(run=handler)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.run(args)
    except (CodecError, OSError, json.JSONDecodeError) as error:
        print("lot-communication: " + str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
