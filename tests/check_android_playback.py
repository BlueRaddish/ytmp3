"""Real Media3 recovery checks on an isolated emulator with the APK installed.

Requires adb, ffmpeg and websocket-client. Never accepts a physical phone.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET

import websocket

parser = argparse.ArgumentParser()
parser.add_argument("--serial", required=True)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
if not args.serial.startswith("emulator-"):
    parser.error("Use an isolated, disposable emulator; this changes its playback queue.")
args.output.mkdir(parents=True, exist_ok=True)
(args.output / "PASS.txt").unlink(missing_ok=True)
package = "io.github.blueraddish.ytmp3"
flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
results = []
socket = None
forward = None


def run(*command):
    return subprocess.run(command, check=True, capture_output=True, timeout=30,
                          creationflags=flags).stdout


def adb(*command):
    return run("adb", "-s", args.serial, *command).decode(errors="replace")


sequence = 0


def evaluate(expression):
    global sequence
    sequence += 1
    socket.send(json.dumps({"id": sequence, "method": "Runtime.evaluate", "params": {
        "expression": expression, "returnByValue": True, "awaitPromise": True}}))
    while True:
        reply = json.loads(socket.recv())
        if reply.get("id") == sequence:
            if "error" in reply or "exceptionDetails" in reply.get("result", {}):
                raise RuntimeError(reply)
            return reply["result"]["result"].get("value")


def wait_for(expression):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if evaluate(expression):
            return
        time.sleep(.2)
    raise AssertionError((expression, snapshot()))


def snapshot():
    return evaluate("({playback:JSON.parse(Ytmp3Android.playback()),"
                    "queue:state.queue,current:state.current,"
                    "elapsed:document.querySelector('#elapsed').textContent,"
                    "duration:document.querySelector('#duration').textContent})")


def note(name):
    value = snapshot()
    results.append({"check": name, "value": value})
    (args.output / "results.json").write_text(json.dumps(results, indent=2))
    print(name, json.dumps(value), flush=True)
    return value


def events():
    xml = adb("exec-out", "run-as", package, "cat", "shared_prefs/playback-trace.xml")
    return json.loads(ET.fromstring(xml).find("string[@name='events']").text)


prefix = "__recovery_check_" + uuid.uuid4().hex
names = [prefix + suffix + ".mp3" for suffix in ["_good_a", "_bad", "_good_b"]]
folder = "/sdcard/Android/data/" + package + "/files/Music/ytmp3/"
try:
    adb("shell", "am", "start", "-n", package + "/.MainActivity")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            pid = adb("shell", "pidof", package).strip()
            if forward is None:
                forward = adb("forward", "tcp:0", "localabstract:webview_devtools_remote_" + pid).strip()
            pages = json.load(urllib.request.urlopen(f"http://127.0.0.1:{forward}/json", timeout=3))
            page = next(p for p in pages if p["url"].startswith("https://appassets.androidplatform.net/"))
            socket = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=15, suppress_origin=True)
            break
        except (OSError, StopIteration, subprocess.CalledProcessError):
            time.sleep(.25)
    if socket is None:
        raise RuntimeError("The installed app's trusted WebView did not become ready")
    wait_for("typeof state !== 'undefined' && typeof togglePlay === 'function'")
    with tempfile.TemporaryDirectory(prefix="ytmp3-native-recovery-") as temp:
        tone = Path(temp) / "tone.mp3"
        broken = Path(temp) / "broken.mp3"
        run("ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
            "-t", "120", "-c:a", "libmp3lame", "-b:a", "32k", str(tone))
        broken.write_bytes(b"Not an MP3: deliberate unreadable-media fixture.\n")
        adb("shell", "mkdir", "-p", folder)
        for i, name in enumerate(names):
            adb("push", str(broken if i == 1 else tone), folder + name)
    evaluate("Ytmp3Android.refreshTracks()")
    wait_for("state.tracks.some(t => t.id === " + json.dumps(names[2]) + ")")
    evaluate("state.queue=" + json.dumps(names) + ";playTrack(state.queue[0],0);setShuffle(true);setRepeat('all')")
    wait_for("state.nativePlayback.playing && state.nativePlayback.position > 1000")
    note("normal-mix-loop")
    evaluate("Ytmp3Android.command('seek',15000);Ytmp3Android.command('pause',0)")
    wait_for("!state.nativePlayback.playing && state.nativePlayback.position >= 15000")
    # Drive the same controls as the listener and wait for Media3 to acknowledge
    # each change. A local button update alone cannot establish native state.
    def click_control(selector):
        wait_for(f"document.querySelector('{selector}').getBoundingClientRect().width > 0")
        evaluate(f"document.querySelector('{selector}').click()")

    click_control("#expand-player")
    wait_for("state.playerOpen && !document.body.classList.contains('player-peek')")
    click_control("#queue-loop")
    wait_for("state.nativePlayback.repeat === 1")
    click_control("#queue-mix")
    wait_for("state.nativePlayback.shuffle === false")
    click_control("#show-song")
    assert evaluate("document.querySelector('#repeat .mode-label').textContent") == "Loop one"
    click_control("#shuffle")
    wait_for("state.nativePlayback.shuffle === true")
    assert evaluate("state.nativePlayback.index === 0 && !state.nativePlayback.playing")
    note("paused-loop-one")
    adb("shell", "input", "keyevent", "KEYCODE_HOME")
    time.sleep(.5)
    adb("shell", "am", "start", "-n", package + "/.MainActivity")
    wait_for("document.visibilityState === 'visible' && state.nativePlayback.position >= 15000")
    assert evaluate("state.nativePlayback.repeat === 1 && state.nativePlayback.shuffle")
    assert evaluate("document.querySelector('#repeat .mode-label').textContent") == "Loop one"
    click_control("#repeat")
    wait_for("state.nativePlayback.repeat === 0")
    click_control("#back-to-queue")
    assert evaluate("document.querySelector('#queue-loop .mode-label').textContent") == "Repeat off"
    click_control("#queue-loop")
    wait_for("state.nativePlayback.repeat === 2")
    assert evaluate("document.querySelector('#queue-loop .mode-label').textContent") == "Loop queue"
    click_control("#close-player")
    wait_for("!state.playerOpen")
    assert evaluate("state.nativePlayback.index === 0 && !state.nativePlayback.playing")
    note("restored-loop-queue")
    evaluate("document.querySelector('#play').click()")
    wait_for("state.nativePlayback.playing && state.nativePlayback.position > 15500")
    note("pause-reopen-resume")

    # A selected healthy item can also be idle without a decoder error.
    # Play should load that same selection, even after a user pause.
    click_control("#play")
    wait_for("!state.nativePlayback.playing")
    evaluate("Ytmp3Android.command('stop',0)")
    wait_for("state.nativePlayback.needsPrepare && document.querySelector('#play').title === 'Retry playback'")
    assert evaluate("document.querySelector('#player-subtitle').textContent") == "Press Play to retry"
    note("idle-retry-prompt")
    click_control("#play")
    wait_for("state.nativePlayback.playing && !state.nativePlayback.needsPrepare && state.nativePlayback.position > 15500")
    assert evaluate("state.nativePlayback.index === 0 && document.querySelector('#play').title === 'Pause'")
    note("idle-same-item-recovered")

    for direction in ["next", "previous"]:
        evaluate("playTrack(state.queue[1],1)")
        wait_for("state.nativePlayback.index === 1 && !state.nativePlayback.playing && state.nativePlayback.duration === 0")
        wait_for("document.querySelector('#elapsed').textContent === '0:00' && document.querySelector('#duration').textContent === '0:00'")
        wait_for("state.nativePlayback.needsPrepare && document.querySelector('#play').title === 'Retry playback'")
        note(direction + "-before-recovery")
        assert any(event["event"] == "error" for event in events()), "No real native player error"
        evaluate("document.querySelector('#" + direction + "').click()")
        wait_for("state.nativePlayback.index !== 1 && state.nativePlayback.playing && state.nativePlayback.position > 500")
        result = note(direction + "-recovered")
        assert result["queue"] == names
        assert result["playback"]["shuffle"] and result["playback"]["repeat"] == 2
        assert result["playback"]["id"] in [names[0], names[2]]
        assert result["current"] == result["playback"]["index"]

    # A user pause following an error must also survive the recovery seek.
    evaluate("playTrack(state.queue[1],1)")
    wait_for("state.nativePlayback.index === 1 && !state.nativePlayback.playing && state.nativePlayback.duration === 0")
    wait_for("state.nativePlayback.needsPrepare")
    evaluate("Ytmp3Android.command('pause',0)")
    time.sleep(.7)
    evaluate("document.querySelector('#next').click()")
    wait_for("state.nativePlayback.index !== 1 && state.nativePlayback.duration > 0")
    time.sleep(1)
    assert not note("error-then-user-pause-then-next")["playback"]["playing"]
    evaluate("document.querySelector('#play').click()")
    wait_for("state.nativePlayback.playing && state.nativePlayback.position > 500")
    evaluate("document.querySelector('#play').click()")
    wait_for("!state.nativePlayback.playing")
    previous_index = snapshot()["playback"]["index"]
    evaluate("document.querySelector('#previous').click()")
    wait_for("state.nativePlayback.index !== " + str(previous_index))
    time.sleep(1)
    assert not note("ordinary-paused-skip")["playback"]["playing"]
    (args.output / "trace.json").write_text(json.dumps(events(), indent=2))
finally:
    if socket is not None:
        try:
            (args.output / "final-trace.json").write_text(json.dumps(events(), indent=2))
            evaluate("Ytmp3Android.command('stop',0)")
        finally:
            socket.close()
    for name in names:
        adb("shell", "rm", "-f", folder + name)
    if forward is not None:
        adb("forward", "--remove", "tcp:" + forward)

(args.output / "PASS.txt").write_text("PASS: Media3 errors, idle retry, next/previous recovery, pause intent, reopen, shuffle, repeat labels and queue preservation\n")
print((args.output / "PASS.txt").read_text().strip(), flush=True)
