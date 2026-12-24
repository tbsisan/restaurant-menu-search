# One voicemail test with Vonage

This standalone experiment checks whether we can capture our own greeting for
later independent transcription. It has no restaurant list, scheduler, speech
generation, transcription service or connection to the menu scrapers.

## Check access

Run these commands from the repository root. `status` reads recent calls and
checks conversation and media access. `test` alone is an offline preview.

```sh
uv run tools/holiday_voice/voice.py status
uv run tools/holiday_voice/voice.py test
```

The local Voice app uses `~/.config/vonage/holiday-voice/` (mode 700).
Keep these three files private (mode 600).

- `application.json` contains `application_id` and `from_number` as strings.
  Use the assigned US Vonage Voice number as `from_number`.
- `private.key` is the matching RSA private key in PEM format.
- `test-number.txt` contains only your own US voicemail number with country
  code 1 (e.g. `+12025550123`). The test always uses this one destination.

The script signs short-lived tokens locally. It doesn't need the account
API secret or any incoming-call routing changes. The preview masks both
numbers and shows the last four digits so you can check them before dialing.

## One supervised test

Only use a phone you control that goes to your own voicemail. Anyone who
answers will be recorded immediately. There is no answering-machine detection
or announcement. A call can consume credit and leave a silent message.

```sh
uv run tools/holiday_voice/voice.py test --place-call
```

Check the last four digits of each number and type `CALL` once. Let voicemail
answer. Paid calls use the assigned caller ID by default. The script never
retries a call or switches caller IDs after an error.

For a trial account only, add `--trial` to the preview or live test. This
selects the [temporary trial caller ID](https://developer.vonage.com/en/voice/voice-api/getting-started)
and requires the personal phone registered at signup. It stops working
when the account is upgraded.

The phone rings for up to 45 seconds. The [record action](https://developer.vonage.com/en/voice/voice-api/ncco-reference)
stops after four seconds of silence or 90 seconds of recording. A separate
95-second limit applies after answer. Stopping the script only stops local
monitoring. Vonage can still finish the call.

## Recover the recording

The script follows the call's conversation events to find the recording and
downloads a WAV into `~/.local/state/holiday-voice/` with owner-only access.
It never guesses based on the newest recording. [Vonage keeps its own copy
for 30 days](https://developer.vonage.com/en/voice/voice-api/concepts/recording).
Remove the local copy when finished.

If submission times out, check `status` first. The call might have gone through.
For a delayed recording, replace `CALL_ID` with the ID from the output.

```sh
uv run tools/holiday_voice/voice.py status
uv run tools/holiday_voice/voice.py fetch CALL_ID
```

`fetch` never dials. A completed call alone doesn't establish that a
recording exists. In a December 2026 trial, Vonage's app-filtered media list
showed zero items even though the [conversation event](https://developer.vonage.com/en/api/voice)
led to a valid WAV. A second fetch into an empty directory returned identical
bytes. Check the conversation event before concluding a recording is missing.

Run the offline tests with Python 3.11 or newer.

```sh
python3 -m unittest discover -s tools/holiday_voice -v
```
