"""Offline checks. No credentials, network or phone calls."""

import io
import json
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

import voice

CALL = "12345678-1234-1234-1234-123456789abc"
CONV = "CON-00000000-0000-0000-0000-000000000123"
MEDIA = "22222222-3333-4444-5555-666666666666"
PHONE = "12025550123"
ASSIGNED = "12025550124"
DONE = {"status": "completed", "conversation_uuid": CONV}
EVENTS = f"/v1/conversations/{CONV}/events?event_type=audio%3Arecord%3Adone"


def recording(url=f"https://api-us.nexmo.com/v1/files/{MEDIA}"):
    event = {"type": "audio:record:done", "body": {"destination_url": url}}
    return {"_embedded": {"events": [event]}}


def wav_fixture():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 1, "NONE", "NONE"))
        wav.writeframes(b"\0\0")
    return buf.getvalue()


class VoiceTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / "config"
        config.mkdir()
        (config / "application.json").write_text(
            json.dumps({"application_id": CALL, "from_number": ASSIGNED})
        )
        (config / "private.key").write_bytes(b"fixture")
        (config / "test-number.txt").write_text("+" + PHONE + "\n")
        for path in config.iterdir():
            path.chmod(0o600)
        self.enterContext(patch.object(voice, "CONFIG", config))
        self.enterContext(patch.object(voice, "STATE", root / "out"))
        self.enterContext(patch("voice.time.sleep"))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.conn = self.enterContext(patch("voice.http.client.HTTPSConnection"))
        self.api = Mock(app=CALL, number=ASSIGNED)

    def test_status_is_read_only(self):
        self.api.request.return_value = {"count": 0, "_embedded": {"calls": []}}
        voice.status(self.api)
        self.assertEqual(
            self.api.request.call_args_list,
            [
                call("/v1/calls?page_size=5"),
                call("/v1/conversations?page_size=1"),
                call(f"/v3/media?application_id={CALL}&page_size=1"),
            ],
        )
        self.assertNotIn(ASSIGNED, self.out.getvalue())

    def test_preview_offline(self):
        with patch("sys.argv", ["voice.py", "test"]):
            voice.main()
        self.conn.assert_not_called()
        self.assertIn("Preview only", self.out.getvalue())
        self.assertIn("assigned line ending in 0124", self.out.getvalue())
        self.assertIn("phone ending in 0123", self.out.getvalue())
        self.assertNotIn(PHONE, self.out.getvalue())
        self.assertNotIn(ASSIGNED, self.out.getvalue())

    def test_trial_requires_explicit_opt_in(self):
        paid = voice.voicemail_request("+" + ASSIGNED)
        trial = voice.voicemail_request(ASSIGNED, trial=True)
        self.assertEqual(paid["from"]["number"], ASSIGNED)
        self.assertEqual(trial["from"]["number"], voice.TRIAL_CALLER)
        self.assertEqual(paid["to"], trial["to"])
        with patch("sys.argv", ["voice.py", "test", "--trial"]):
            voice.main()
        self.conn.assert_not_called()
        self.assertIn("temporary trial ID", self.out.getvalue())

    def test_cancel(self):
        with patch("builtins.input", return_value=""):
            voice.test_voicemail(self.api, True)
        self.api.request.assert_not_called()

    def test_destinations(self):
        for value in (
            "",
            ASSIGNED,
            "+" + ASSIGNED,
            voice.TRIAL_CALLER,
            "+442071234567",
            "220",
            "1234567890a",
            PHONE + ",1",
            PHONE + "\n" + ASSIGNED,
        ):
            (voice.CONFIG / "test-number.txt").write_text(value)
            with self.subTest(value=value), self.assertRaises(voice.VoiceError):
                voice.voicemail_request(ASSIGNED)

    def test_invalid_caller_never_falls_back(self):
        for value in ("", None, voice.TRIAL_CALLER, "+442071234567", "123"):
            self.api.number = value
            with self.subTest(value=value), self.assertRaises(voice.VoiceError):
                voice.test_voicemail(self.api, True)
        self.api.request.assert_not_called()

    def test_insecure_test_number_blocks_call(self):
        (voice.CONFIG / "test-number.txt").chmod(0o644)
        with self.assertRaisesRegex(voice.VoiceError, "owner-only"):
            voice.test_voicemail(self.api, True)
        self.api.request.assert_not_called()

    def test_paid_rejection_never_retries_with_trial_id(self):
        self.api.request.side_effect = voice.APIError(403)
        with (
            patch("builtins.input", return_value="CALL"),
            self.assertRaises(voice.APIError),
        ):
            voice.test_voicemail(self.api, True)
        self.api.request.assert_called_once()
        self.assertEqual(
            self.api.request.call_args.kwargs["call"]["from"]["number"], ASSIGNED
        )

    def test_one_call_delayed_event_and_file(self):
        data = wav_fixture()
        self.api.request.side_effect = [
            {"uuid": CALL, "conversation_uuid": CONV},
            {"status": "answered"},
            DONE,
            {"_embedded": {"events": []}},
            recording(),
            voice.APIError(404),
            recording(),
            data,
        ]
        with patch("builtins.input", return_value="CALL"):
            voice.test_voicemail(self.api, True)
        requests = self.api.request.call_args_list
        self.assertEqual(requests[0].args, ("/v1/calls",))
        body = requests[0].kwargs["call"]
        self.assertEqual(body["from"], {"type": "phone", "number": ASSIGNED})
        self.assertEqual(body["to"], [{"type": "phone", "number": PHONE}])
        self.assertEqual(
            body["ncco"],
            [
                {
                    "action": "record",
                    "format": "wav",
                    "timeOut": 90,
                    "endOnSilence": 4,
                    "beepStart": False,
                }
            ],
        )
        self.assertEqual(body["length_timer"], 95)
        self.assertEqual(body["ringing_timer"], 45)
        self.assertTrue(all("call" not in r.kwargs for r in requests[1:]))
        self.assertEqual(
            requests[-2:], [call(EVENTS), call(f"/v3/media/{MEDIA}", audio=True)]
        )
        self.assertNotIn(PHONE, self.out.getvalue())
        path = voice.STATE / (CALL + ".wav")
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(voice.STATE.stat().st_mode & 0o777, 0o700)
        self.api.reset_mock()
        voice.fetch(self.api, CALL)
        self.api.request.assert_not_called()
        with self.assertRaises(FileExistsError):
            voice.save_wav(path, data)

    def test_ambiguous_submission_never_retried(self):
        api = voice.Vonage()
        conn = self.conn.return_value
        conn.getresponse.side_effect = TimeoutError
        with (
            patch.object(api, "token", return_value="fixture"),
            patch("builtins.input", return_value="CALL"),
            self.assertRaises(TimeoutError),
        ):
            voice.test_voicemail(api, True)
        conn.request.assert_called_once()
        self.assertEqual(conn.request.call_args.args, ("POST", "/v1/calls"))
        conn.close.assert_called_once()

    def test_terminal_failure(self):
        self.api.request.return_value = {"status": "busy"}
        with self.assertRaisesRegex(voice.VoiceError, "busy"):
            voice.fetch(self.api, CALL)
        self.api.request.assert_called_once_with(f"/v1/calls/{CALL}")

    def test_completed_without_recording(self):
        self.api.request.side_effect = [DONE, {"_embedded": {"events": []}}]
        with self.assertRaisesRegex(voice.VoiceError, f"fetch {CALL}"):
            voice.fetch(self.api, CALL, wait=0)
        self.assertFalse(list(voice.STATE.iterdir()))

    def test_recording_url_not_trusted(self):
        for url in (
            f"https://api-us.nexmo.com.evil.example/v1/files/{MEDIA}",
            f"http://api-us.vonage.com/v1/files/{MEDIA}",
            f"https://api-us.nexmo.com/v1/files/../{MEDIA}",
        ):
            self.api.request.side_effect = [DONE, recording(url)]
            with self.assertRaises(voice.VoiceError):
                voice.fetch(self.api, CALL)
        self.assertEqual(self.api.request.call_count, 6)

    def test_bad_audio_never_saved(self):
        for data in (b"bad", wav_fixture()[:-1]):
            self.api.request.side_effect = [DONE, recording(), data]
            with self.assertRaises((EOFError, wave.Error, voice.VoiceError)):
                voice.fetch(self.api, CALL)
        self.assertFalse(list(voice.STATE.iterdir()))

    def test_invalid_call_id(self):
        with self.assertRaises(voice.VoiceError):
            voice.fetch(self.api, "../private.key")
        self.api.request.assert_not_called()

    def test_exposed_key_blocks_access(self):
        (voice.CONFIG / "private.key").chmod(0o644)
        with self.assertRaisesRegex(voice.VoiceError, "owner-only"):
            voice.Vonage()
        self.conn.assert_not_called()

    def test_no_redirect_or_response_dump(self):
        api = voice.Vonage()
        conn = self.conn.return_value
        conn.getresponse.return_value.status = 302
        with (
            patch.object(api, "token", return_value="fixture"),
            self.assertRaisesRegex(voice.APIError, "HTTP 302"),
        ):
            api.request("/v1/calls")
        conn.request.assert_called_once()
        conn.getresponse.return_value.read.assert_not_called()
