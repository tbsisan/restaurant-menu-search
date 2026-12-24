# /// script
# requires-python = ">=3.11"
# dependencies = ["PyJWT[crypto]>=2.10.1,<3"]
# ///
"""One supervised Vonage call to the owner's voicemail, or read-only checks."""

import argparse
import http.client
import io
import json
import os
import re
import sys
import tempfile
import time
import uuid
import wave
from pathlib import Path
from urllib.parse import urlsplit

CONFIG = Path.home() / ".config/vonage/holiday-voice"
STATE = Path.home() / ".local/state/holiday-voice"
HOST = "api-us.vonage.com"
TRIAL_CALLER = "12345678901"  # Vonage substitutes a temporary outbound caller ID.
FAILED = {"busy", "timeout", "cancelled", "failed", "rejected"}
RING_SECONDS = 45
RECORD_SECONDS = 90
SILENCE_SECONDS = 4


class VoiceError(Exception):
    pass


class APIError(VoiceError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Vonage returned HTTP {status}.")


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", value
    ):
        raise VoiceError("Expected a Vonage UUID.")
    return value


def private_file(name):
    path = CONFIG / name
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise VoiceError(f"Use an owner-only file with mode 600 for {name}.")
    return path.read_bytes()


class Vonage:
    def __init__(self):
        config = json.loads(private_file("application.json"))
        self.app = identifier(config["application_id"])
        self.number = config["from_number"]
        self.key = private_file("private.key")

    def token(self):
        import jwt

        now = int(time.time())
        claims = {
            "application_id": self.app,
            "iat": now,
            "exp": now + 180,
            "jti": str(uuid.uuid4()),
        }
        return jwt.encode(claims, self.key, algorithm="RS256")

    def request(self, path, *, call=None, audio=False):
        # The only write is a single call creation. No redirects or retries.
        method = "GET" if call is None else "POST"
        if call is not None and path != "/v1/calls":
            raise VoiceError("Unexpected write.")
        headers = {"Authorization": "Bearer " + self.token()}
        body = None
        if call is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(call)
        conn = http.client.HTTPSConnection(HOST, timeout=12)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != (200 if call is None else 201):
                raise APIError(response.status)
            limit = (8 if audio else 1) * 1024 * 1024
            data = response.read(limit + 1)
            if len(data) > limit:
                raise VoiceError("Oversized Vonage response.")
            return data if audio else json.loads(data)
        finally:
            conn.close()


def status(api):
    calls = api.request("/v1/calls?page_size=5")
    api.request("/v1/conversations?page_size=1")
    api.request(f"/v3/media?application_id={api.app}&page_size=1")
    print("Read access OK for calls, conversations and media.")
    print(f"Configured Vonage number ends in {api.number[-4:]}.")
    print(f"Calls in this application so far: {calls['count']}")
    for leg in calls["_embedded"]["calls"]:
        print(identifier(leg["uuid"]), leg["status"])


def phone_number(value, field):
    value = value.strip().removeprefix("+") if isinstance(value, str) else ""
    if not re.fullmatch(r"1[2-9][0-9]{2}[2-9][0-9]{6}", value) or value == TRIAL_CALLER:
        raise VoiceError(f"Use a US number including country code 1 for {field}.")
    return value


def voicemail_request(assigned, *, trial=False):
    assigned = phone_number(assigned, "from_number")
    # Paid accounts no longer have Vonage's signup-number restriction.
    # Keep the test destination fixed, outside the repository and command line.
    number = phone_number(private_file("test-number.txt").decode(), "test-number.txt")
    if number == assigned:
        raise VoiceError("The test destination cannot be the Vonage caller ID.")
    return {
        "from": {"type": "phone", "number": TRIAL_CALLER if trial else assigned},
        "to": [{"type": "phone", "number": number}],
        "ringing_timer": RING_SECONDS,
        "length_timer": RECORD_SECONDS + 5,
        "ncco": [
            {
                "action": "record",
                "format": "wav",
                "timeOut": RECORD_SECONDS,
                "endOnSilence": SILENCE_SECONDS,
                "beepStart": False,
            }
        ],
    }


def media_id(events):
    for event in events:
        if event["type"] != "audio:record:done":
            continue
        url = urlsplit(event["body"]["destination_url"])
        if (
            url.scheme != "https"
            or not re.fullmatch(
                r"api(?:-us(?:-3)?)?\.(?:nexmo|vonage)\.com", url.netloc
            )
            or not url.path.startswith(("/v1/files/", "/v3/media/"))
        ):
            raise VoiceError("Unexpected recording URL.")
        # Use only the verified ID. Never send a bearer token to a returned URL.
        return identifier(url.path.split("/", 3)[-1])
    return None


def save_wav(path, data):
    with wave.open(io.BytesIO(data), "rb") as wav:
        size = wav.getnframes() * wav.getnchannels() * wav.getsampwidth()
        if not size or len(wav.readframes(wav.getnframes())) != size:
            raise VoiceError("Recording is empty or truncated.")
    # Publish only the complete, owner-only file. Never replace an existing copy.
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(data)
        temp.flush()
        os.link(temp.name, path)


def prepare_state():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = STATE.lstat()
    if STATE.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise VoiceError("The holiday-voice output directory must be private (700).")


def fetch(api, call_id, *, wait=45):
    prepare_state()
    path = STATE / (identifier(call_id) + ".wav")
    if path.exists():
        print(f"Already downloaded to {path}")
        return
    deadline = time.monotonic() + wait
    events_path = None
    while True:
        if not events_path:
            leg = api.request(f"/v1/calls/{call_id}")
            if leg["status"] in FAILED:
                raise VoiceError(f"Call ended with status {leg['status']}.")
            if leg["status"] == "completed":
                conv = leg["conversation_uuid"]
                if not conv.startswith("CON-"):
                    raise VoiceError("Missing conversation ID.")
                identifier(conv[4:])
                events_path = (
                    f"/v1/conversations/{conv}/events?event_type=audio%3Arecord%3Adone"
                )
        if events_path:
            try:
                events = api.request(events_path)["_embedded"]["events"]
                media = media_id(events)
                if media:
                    save_wav(path, api.request(f"/v3/media/{media}", audio=True))
                    print(f"Saved {path}")
                    return
            except APIError as exc:
                if exc.status != 404:
                    raise
        if time.monotonic() >= deadline:
            raise VoiceError(f"No recording yet. Retry with 'fetch {call_id}'.")
        time.sleep(3)


def test_voicemail(api, place_call, *, trial=False):
    payload = voicemail_request(api.number, trial=trial)
    caller = (
        "temporary trial ID" if trial else f"assigned line ending in {api.number[-4:]}"
    )
    last_four = payload["to"][0]["number"][-4:]
    print(
        f"One call from {caller} to your phone ending in {last_four}. "
        f"Ring up to {RING_SECONDS}s. "
        f"Record on answer until {SILENCE_SECONDS}s of silence or {RECORD_SECONDS}s."
    )
    if not place_call:
        print("Preview only. No call placed.")
        return
    prepare_state()
    confirm = input("Type CALL to spend credit and record your own voicemail: ")
    if confirm != "CALL":
        print("Cancelled. No call placed.")
        return
    print(
        "Submitting once. If interrupted, check 'status' before trying again.",
        flush=True,
    )
    result = api.request("/v1/calls", call=payload)
    call_id = identifier(result["uuid"])
    print(f"To resume download use 'fetch {call_id}'.", flush=True)
    fetch(api, call_id, wait=RING_SECONDS + RECORD_SECONDS + 60)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="check read access and show recent call IDs")
    test = sub.add_parser(
        "test",
        help="preview a voicemail test from the assigned number",
        allow_abbrev=False,
    )
    test.add_argument(
        "--trial", action="store_true", help="use the trial-only caller ID"
    )
    test.add_argument(
        "--place-call", action="store_true", help="prompt for one real test"
    )
    download = sub.add_parser(
        "fetch", help="retry a recording download without dialing"
    )
    download.add_argument("call_id")
    args = parser.parse_args()
    api = Vonage()
    if args.command == "test":
        test_voicemail(api, args.place_call, trial=args.trial)
    elif args.command == "fetch":
        fetch(api, args.call_id)
    else:
        status(api)


if __name__ == "__main__":
    try:
        main()
    except VoiceError as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        sys.exit("Stopped locally. A submitted call may continue until its time limit.")
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        KeyError,
        TypeError,
        EOFError,
        wave.Error,
    ) as exc:
        sys.exit(f"{type(exc).__name__}. Check local configuration and run 'status'.")
