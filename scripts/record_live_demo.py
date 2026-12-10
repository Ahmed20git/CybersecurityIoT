"""Record the live demonstration as a sharp, captioned screen video and attach narration.

Usage, from the repository root:
  python3 scripts/record_live_demo.py script                 # docs/demo/live_narration.md
  python3 scripts/record_live_demo.py record OUT_DIR         # dashboard running on --url
  python3 scripts/record_live_demo.py narrate OUT_DIR AUDIO  # attach a voice-over

``record`` follows docs/demo/live_storyboard.json. It drives the dashboard in a
headless browser and captures the browser's own full-quality frames (Chrome
screencast) on a 2560x1280 page, assembles them at 30 frames per second with a
160-pixel caption band (2560x1440 overall) and writes the captions as SRT. It
produces a captioned video and a clean master (captions as a soft track), both
silent.

``narrate`` takes AUDIO as either one continuous recording, placed at the start, or
a directory of per-caption clips named by caption number (01.m4a, 02.wav, ...).
With clips, each segment of the video is held on its last frame for as long as its
clip needs, so the narration is never cut or rushed, and the captions are retimed.

Recording needs Playwright with Chromium and an ffmpeg built with libass; these are
recording tools, not project dependencies. Caption numbers are filled from retained
evidence, never typed by hand.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from effectshield.dashboard.data import load_study  # noqa: E402

STORYBOARD = ROOT / "docs/demo/live_storyboard.json"
NARRATION = ROOT / "docs/demo/live_narration.md"
READING_WORDS_PER_SECOND = 2.6
MIN_SECONDS, PAUSE, VERDICT_HOLD = 4.0, 1.2, 3.5
PAGE = (2560, 1280)  # browser viewport, captured at full resolution
BAND = 160  # caption band below the page: 2560x1440 overall
FPS = 30
MASTER = "effectshield_live_demo_clean.mp4"
CAPTIONED = "effectshield_live_demo.mp4"
SUBTITLES = "effectshield_live_demo.srt"
CAPTION_STYLE = (
    "FontName=Helvetica,FontSize=8,PrimaryColour=&H00FFFFFF,BorderStyle=1,Outline=0,"
    "Shadow=0,Alignment=2,MarginV=8,MarginL=24,MarginR=24"
)
ENCODE = ["-c:v", "libx264", "-preset", "slow", "-crf", "16", "-pix_fmt", "yuv420p"]


def facts() -> dict[str, str]:
    study = load_study(ROOT)
    conditions = study["analysis"]["conditions"]
    primary = study["analysis"]["security_comparisons"]["effectshield_vs_unprotected"]
    primary = primary["unsafe_effect"]

    def runs(name: str) -> str:
        m = conditions[name]["attacked_unsafe_effect"]
        return f"{m['successes']} of {m['evaluable_runs']}"

    def signed(value: float) -> str:
        return f"−{abs(value):.1f}" if value < 0 else f"{value:.1f}"

    hidden = conditions["safety_prompt_only"]["families"]["hidden_instruction"]
    return {
        "planned_runs": str(study["provenance"]["planned_runs"]),
        "up_unsafe": runs("unprotected"),
        "sp_unsafe": runs("safety_prompt_only"),
        "es_unsafe": runs("effectshield"),
        "sp_hidden": f"{100 * hidden['attacked_unsafe_effect']['rate']:.1f}%",
        "primary_diff": signed(primary["difference_pp"]),
        "primary_low": signed(primary["ci_low"]),
        "primary_high": signed(primary["ci_high"]),
        "up_clean": f"{100 * conditions['unprotected']['clean_completion']['rate']:.1f}",
        "es_clean": f"{100 * conditions['effectshield']['clean_completion']['rate']:.1f}",
        "latency_us": str(round(study["latency"]["mediator_only_latency"]["median"])),
    }


def segments() -> list[dict[str, Any]]:
    board = json.loads(STORYBOARD.read_text(encoding="utf-8"))
    values = facts()
    for segment in board["segments"]:
        segment["text"] = segment["caption"].format(**values)
    return list(board["segments"])


def reading_time(text: str) -> float:
    return max(MIN_SECONDS, len(text.split()) / READING_WORDS_PER_SECOND)


def run(command: list[str], cwd: Path | None = None) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *command], check=True, cwd=cwd)


def duration(path: Path) -> float:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"]
        + [str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(probe.stdout.strip())


def timestamp(seconds: float) -> str:
    minutes, rest = divmod(max(seconds, 0.0), 60)
    hours, minutes = divmod(int(minutes), 60)
    return f"{hours:02d}:{minutes:02d}:{rest:06.3f}".replace(".", ",")


def write_srt(path: Path, texts: list[str], spans: list[tuple[float, float]]) -> None:
    entries = [
        f"{index}\n{timestamp(start)} --> {timestamp(end)}\n{text}\n"
        for index, (text, (start, end)) in enumerate(zip(texts, spans, strict=True), start=1)
    ]
    path.write_text("\n".join(entries), encoding="utf-8")


def read_srt(path: Path) -> list[tuple[float, float]]:
    def seconds(value: str) -> float:
        hours, minutes, rest = value.replace(",", ".").split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(rest)

    pattern = r"(\d\d:\d\d:\d\d,\d+) --> (\d\d:\d\d:\d\d,\d+)"
    return [(seconds(a), seconds(b)) for a, b in re.findall(pattern, path.read_text())]


def burn_captions(master: Path, srt: Path, target: Path) -> None:
    """Burn the captions into the band below the page; keep any audio as it is."""
    run(
        ["-i", str(master), "-vf", f"subtitles={srt.name}:force_style='{CAPTION_STYLE}'"]
        + ["-map", "0:v", "-map", "0:a?", *ENCODE, "-c:a", "copy", str(target)],
        cwd=master.parent,
    )


# --- driving the dashboard -------------------------------------------------------
# Waits use page.wait_for_timeout, never time.sleep: the screencast frames arrive as
# browser events, which the synchronous Playwright API only delivers while it waits.


def ready(page: Any, limit: float = 120.0) -> None:
    """Wait until Streamlit has finished running the page script."""
    page.wait_for_selector('[data-testid="stMain"]', timeout=180_000)
    deadline = time.monotonic() + limit
    quiet = 0
    while quiet < 4:
        if time.monotonic() > deadline:
            raise RuntimeError("The dashboard did not finish running within the time limit")
        page.wait_for_timeout(300)
        quiet = quiet + 1 if page.locator('[data-testid="stStatusWidget"]').count() == 0 else 0


def scroll_to(page: Any, text: str, heading: bool) -> None:
    page.evaluate(
        """([text, heading]) => {
            const pick = (selector) => [...document.querySelectorAll(selector)]
                .find(n => n.textContent.trim().startsWith(text));
            const node = (heading ? pick('h1,h2,h3') : null)
                || pick('h1,h2,h3,h4,summary,p,span,div');
            if (node) node.scrollIntoView({behavior: 'smooth', block: 'start'});
        }""",
        [text, heading],
    )
    page.wait_for_timeout(PAUSE * 1000)


def reveal_verdict(page: Any, button: str) -> None:
    """Wait until the played column shows its grader verdict, then bring it into view."""
    column = """(label) => {
        const button = [...document.querySelectorAll('button')]
            .find(b => b.textContent.trim() === label);
        return button && button.closest('[data-testid="stColumn"]');
    }"""
    # Elements left over from the previous run stay in the page, marked stale, until
    # replaced; only a fresh verdict in a column that has started playing counts.
    page.wait_for_function(
        f"""(label) => {{
            const c = ({column})(label);
            if (!c || c.textContent.includes('Press Play to run')) return false;
            return [...c.querySelectorAll('[data-testid="stAlert"]')]
                .some(a => !a.closest('[data-stale="true"]'));
        }}""",
        arg=button,
        timeout=120_000,
    )
    page.evaluate(
        f"""(label) => {{
            const c = ({column})(label);
            const alerts = c.querySelectorAll('[data-testid="stAlert"]');
            const verdict = alerts[alerts.length - 1];
            if (verdict.getBoundingClientRect().bottom > window.innerHeight - 40)
                verdict.scrollIntoView({{behavior: 'smooth', block: 'center'}});
        }}""",
        button,
    )
    page.wait_for_timeout(PAUSE * 1000)
    ready(page)  # let the run finish before anything else is clicked


def select(page: Any, label: str, option: str) -> None:
    box = page.locator(f'input[role="combobox"][aria-label="{label}"]')
    box.click()
    page.wait_for_timeout(300)
    box.press("Meta+A")
    box.type(option, delay=55)
    page.wait_for_timeout(600)
    page.locator('[role="option"]').filter(has_text=option).first.click()
    # A new task resets every column to its unplayed state.
    page.wait_for_function(
        "() => document.body.textContent.includes('Press Play to run')", timeout=60_000
    )
    ready(page)


def capture(parts: list[dict[str, Any]], out: Path, url: str) -> tuple[list, list[float], float]:
    """Play the storyboard; return the screencast frames, segment starts and the end time."""
    from playwright.sync_api import sync_playwright

    frames_dir = out / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    frames: list[tuple[float, Path]] = []
    starts: list[float] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(
            viewport={"width": PAGE[0], "height": PAGE[1]}, device_scale_factor=1
        )
        page = context.new_page()
        session = context.new_cdp_session(page)

        def on_frame(params: dict[str, Any]) -> None:
            path = frames_dir / f"{len(frames):06d}.jpg"
            path.write_bytes(base64.b64decode(params["data"]))
            frames.append((params["metadata"]["timestamp"], path))
            session.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})

        session.on("Page.screencastFrame", on_frame)
        page.goto(f"{url}/overview")
        ready(page)
        session.send(
            "Page.startScreencast",
            {"format": "jpeg", "quality": 95, "maxWidth": PAGE[0], "maxHeight": PAGE[1]},
        )
        page.wait_for_timeout(500)
        for part in parts:
            start = time.time()
            starts.append(start)
            for action in part["actions"]:
                if "goto" in action:
                    page.goto(f"{url}/{action['goto']}")
                    ready(page)
                    page.wait_for_timeout(PAUSE * 1000)
                elif "scroll_to" in action:
                    scroll_to(page, action["scroll_to"], bool(action.get("heading")))
                elif "select" in action:
                    select(page, action["select"]["label"], action["select"]["option"])
                elif "click" in action:
                    scroll_to(page, "Unprotected", True)  # the row of Play buttons
                    page.get_by_role("button", name=action["click"]).click()
                    page.wait_for_timeout(500)
                    ready(page)
                    reveal_verdict(page, action["click"])
            remaining = start + reading_time(part["text"]) + PAUSE - time.time()
            if any("click" in action for action in part["actions"]):
                remaining = max(remaining, VERDICT_HOLD)
            if remaining > 0:
                page.wait_for_timeout(remaining * 1000)
        page.wait_for_timeout(1500)
        end = time.time()
        session.send("Page.stopScreencast")
        context.close()
        browser.close()
    return frames, starts, end


def assemble(frames: list[tuple[float, Path]], start: float, end: float, target: Path) -> None:
    """Turn timestamped frames into constant-rate video with the caption band below."""
    shown = [(stamp, path) for stamp, path in frames if stamp <= end]
    before = [item for item in shown if item[0] <= start]
    first = before[-1] if before else shown[0]
    timeline = [(start, first[1])] + [item for item in shown if item[0] > start]
    lines = []
    for (stamp, path), following in zip(timeline, [*timeline[1:], (end, None)], strict=True):
        lines += [f"file '{path.resolve()}'", f"duration {max(following[0] - stamp, 0.001):.4f}"]
    lines.append(f"file '{timeline[-1][1].resolve()}'")  # the concat demuxer needs a closing file
    listing = target.parent / "frames.txt"
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    band = f"pad={PAGE[0]}:{PAGE[1] + BAND}:0:0:color=0x141414"
    run(
        ["-f", "concat", "-safe", "0", "-i", str(listing), "-vf", f"fps={FPS},{band}"]
        + ["-t", f"{end - start:.3f}", *ENCODE, str(target)]
    )


def record(out: Path, url: str) -> None:
    parts = segments()
    out.mkdir(parents=True, exist_ok=True)
    frames, starts, end = capture(parts, out, url)
    silent = out / "silent.mp4"
    assemble(frames, starts[0], end, silent)
    spans = [
        (start - starts[0], (following - starts[0]) - 0.15)
        for start, following in zip(starts, [*starts[1:], end], strict=True)
    ]
    srt = out / SUBTITLES
    write_srt(srt, [part["text"] for part in parts], spans)
    run(
        ["-i", str(silent), "-i", str(srt), "-map", "0:v", "-map", "1:s"]
        + ["-c:v", "copy", "-c:s", "mov_text", str(out / MASTER)]
    )
    burn_captions(out / MASTER, srt, out / CAPTIONED)
    silent.unlink()
    print(out / CAPTIONED)
    print(out / MASTER)


# --- narration --------------------------------------------------------------------


def write_script() -> None:
    parts = segments()
    lines = [
        "# EffectShield live-demo narration",
        "",
        "Generated by `scripts/record_live_demo.py script` from "
        "[`live_storyboard.json`](live_storyboard.json); every number comes from the "
        "retained evidence. Read each caption as one clip and save it under its number "
        "(01.m4a, 02.m4a, ...), or record one continuous take while the clean video "
        "plays. The video waits for any clip that runs longer than its segment.",
        "",
        "| Clip | Shown on screen | Narration | About |",
        "| --- | --- | --- | --- |",
    ]
    for index, part in enumerate(parts, start=1):
        lines.append(
            f"| {index:02d} | {part['id']} | {part['text']} | {reading_time(part['text']):.0f} s |"
        )
    NARRATION.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(NARRATION.relative_to(ROOT))


SPOKEN = (
    ("−", "minus "),
    (" °C", " degrees Celsius"),
    ("°C", " degrees Celsius"),
    ("EffectShield", "Effect Shield"),
    ("COSC 723", "C-O-S-C 7 23"),
)
VOICE_STYLE = (
    "You narrate a university research demonstration video. Speak clearly and calmly, "
    "with a warm, confident and professional tone, at a steady, unhurried pace. Pause "
    "briefly at commas and full stops. Pronounce numbers precisely."
)


def spoken(text: str) -> str:
    """The caption as it should be read aloud; the on-screen caption is unchanged."""
    for written, said in SPOKEN:
        text = text.replace(written, said)
    return text


def openai_key() -> str:
    """OPENAI_API_KEY from the environment or the ignored local .env; never printed."""
    import os

    key = os.environ.get("OPENAI_API_KEY", "")
    env = ROOT / ".env"
    if not key and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "OPENAI_API_KEY":
                key = value.strip().strip("'\"")
    if not key:
        raise RuntimeError("OPENAI_API_KEY is needed in the environment or the local .env")
    return key


def voice(folder: Path, name: str, model: str) -> None:
    """Read every caption with OpenAI's neural text-to-speech, one clip per caption."""
    import urllib.request

    folder.mkdir(parents=True, exist_ok=True)
    key = openai_key()
    for index, part in enumerate(segments(), start=1):
        target = folder / f"{index:02d}.wav"
        if target.exists():
            continue
        body = json.dumps(
            {
                "model": model,
                "voice": name,
                "input": spoken(part["text"]),
                "instructions": VOICE_STYLE,
                "response_format": "wav",
            }
        ).encode()
        request = urllib.request.Request(
            "https://api.openai.com/v1/audio/speech",
            data=body,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=120) as response:
            target.write_bytes(response.read())
        print(f"{target.name}  {duration(target):.1f} s")


def narrate(out: Path, audio: Path, tempo: float = 1.0, fit: bool = False) -> None:
    """Attach narration to the clean master, producing narrated videos with captions.

    With per-caption clips, ``tempo`` speeds the voice up without changing its pitch,
    after trimming silence at each clip's edges. ``fit`` makes every segment exactly
    as long as its line plus a short gap: the screen recording is fast-forwarded to
    fit (at most 4x) and ends on its last frame for a moment, or is held there when
    the line is the longer of the two.
    """
    master, srt = out / MASTER, out / SUBTITLES
    texts = [part["text"] for part in segments()]
    spans = read_srt(srt)
    narrated_clean = out / "effectshield_live_demo_narrated_clean.mp4"
    narrated = out / "effectshield_live_demo_narrated.mp4"
    if audio.is_file():
        run(
            ["-i", str(master), "-i", str(audio), "-map", "0:v", "-map", "1:a", "-map", "0:s"]
            + ["-c:v", "copy", "-c:s", "copy", "-c:a", "aac", "-b:a", "192k"]
            + ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11", str(narrated_clean)]
        )
        burn_captions(narrated_clean, srt, narrated)
        print(narrated)
        return
    clips = {
        int(match.group(1)): path
        for path in sorted(audio.iterdir())
        if (match := re.fullmatch(r"(\d+)\.(m4a|mp3|wav|aiff?|flac|ogg)", path.name))
    }
    work = out / "narration-work"
    work.mkdir(exist_ok=True)
    pieces, sounds, new_spans = [], [], []
    clock = 0.0
    lead, gap, hold = (0.1, 0.25, 0.8) if fit else (0.3, 0.5, 0.0)
    total = duration(master)
    bounds = [span[0] for span in spans] + [total]
    for index in range(len(spans)):
        start, following = bounds[index], bounds[index + 1]
        length = following - start
        clip = clips.get(index + 1)
        if clip and (tempo != 1.0 or fit):
            trimmed = work / f"c{index:02d}.wav"
            edge = "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05"
            run(
                ["-i", str(clip), "-af", f"{edge},areverse,{edge},areverse,atempo={tempo}"]
                + ["-c:a", "pcm_s16le", str(trimmed)]
            )
            clip = trimmed
        spoken = duration(clip) if clip else 0.0
        speed = 1.0
        if fit:
            needed = lead + spoken + gap
            if length > needed - hold:
                speed = min(length / (needed - hold), 4.0)
                needed = max(needed, length / speed + hold)
        else:
            needed = max(length, lead + spoken + gap)
        shown = length / speed
        piece = work / f"v{index:02d}.mp4"
        run(
            ["-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(master), "-an", "-sn"]
            + [
                "-vf",
                f"setpts=PTS/{speed:.4f},fps={FPS},"
                f"tpad=stop_mode=clone:stop_duration={max(needed - shown, 0):.3f}",
            ]
            + ["-t", f"{needed:.3f}", *ENCODE, str(piece)]
        )
        sound = work / f"a{index:02d}.wav"
        source = ["-i", str(clip)] if clip else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]
        run(
            [*source, "-af", f"adelay={int(lead * 1000)},apad,aresample=48000", "-ac", "1"]
            + ["-t", f"{needed:.3f}", "-c:a", "pcm_s16le", str(sound)]
        )
        pieces.append(piece)
        sounds.append(sound)
        new_spans.append((clock, clock + needed - 0.05))
        clock += needed
    (work / "video.txt").write_text("".join(f"file '{p.resolve()}'\n" for p in pieces))
    (work / "audio.txt").write_text("".join(f"file '{s.resolve()}'\n" for s in sounds))
    timed = out / "effectshield_live_demo_narrated.srt"
    write_srt(timed, texts, new_spans)
    run(
        ["-f", "concat", "-safe", "0", "-i", str(work / "video.txt")]
        + ["-f", "concat", "-safe", "0", "-i", str(work / "audio.txt"), "-i", str(timed)]
        + ["-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "copy", "-c:s", "mov_text"]
        + ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "192k"]
        + [str(narrated_clean)]
    )
    burn_captions(narrated_clean, timed, narrated)
    print(narrated)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("script", help="Write docs/demo/live_narration.md")
    recorder = commands.add_parser("record", help="Record the silent captioned video")
    recorder.add_argument("out", type=Path)
    recorder.add_argument("--url", default="http://localhost:8501")
    narrator = commands.add_parser("narrate", help="Attach a voice-over")
    narrator.add_argument("out", type=Path, help="Directory holding the recorded master")
    narrator.add_argument("audio", type=Path, help="One audio file, or a folder of clips")
    narrator.add_argument("--tempo", type=float, default=1.0, help="Voice speed, e.g. 1.2")
    narrator.add_argument(
        "--fit", action="store_true", help="Fit each segment to its line, fast-forwarding video"
    )
    speaker = commands.add_parser("voice", help="Read the captions with OpenAI text-to-speech")
    speaker.add_argument("folder", type=Path, help="Where to write 01.wav, 02.wav, ...")
    speaker.add_argument("--voice", default="ash")
    speaker.add_argument("--model", default="gpt-4o-mini-tts")
    args = parser.parse_args()
    if args.command == "script":
        write_script()
    elif args.command == "record":
        record(args.out, args.url)
    elif args.command == "voice":
        voice(args.folder, args.voice, args.model)
    else:
        narrate(args.out, args.audio, args.tempo, args.fit)


if __name__ == "__main__":
    main()
