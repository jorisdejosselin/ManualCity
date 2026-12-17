"""Records docs/demo/demo.gif: an AI assistant that uses a real ManualCity with made-up manuals.
Run docs/demo/record.sh.

The conversation is in chat.json. With --ask, Claude Code answers each of the QUESTIONS anew through the app's
MCP server, and what it looked up and answered replaces chat.json: read that before publishing it.

Every step is a screenshot with the time it stays on screen, so the text stays sharp and the file small.
"""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
CHAT = ROOT / "docs/demo/chat.json"
QUESTIONS = ("My dishwasher stopped and shows E15. What now?", "Can I descale the coffee machine with vinegar?")
SIZE = {"width": 1000, "height": 680}
FRAME = 0.04  # 25 frames a second: a GIF counts in hundredths, so every frame lasts exactly as long as the next
POINTER = """() => {
  const p = document.createElement("div");
  p.id = "demo-pointer"; p.popover = "manual";
  p.style.cssText = "position:fixed;inset:0 auto auto 0;margin:0;padding:0;border:0;background:none;pointer-events:none;overflow:visible";
  p.innerHTML = `<i style="position:absolute;left:-22px;top:-22px;width:44px;height:44px;border-radius:50%;background:#c2410c"></i>
    <svg width="22" height="28" viewBox="0 0 22 28" style="position:absolute;left:-2px;top:-2px;transform-origin:2px 2px">
    <path d="M2 2v20l5-5 4 9 4-2-4-8h7z" fill="#111" stroke="#fff" stroke-width="1.6"/></svg>`;
  document.body.append(p);
}"""
# Shown again for every frame, to stay above a dialog that has opened since.
DRAW = """([x, y, opacity, scale, ring]) => {
  const p = document.getElementById("demo-pointer"), [dot, arrow] = p.children;
  if (p.matches(":popover-open")) p.hidePopover();
  if (!opacity && !ring) return;
  p.style.transform = `translate(${x}px, ${y}px)`;
  arrow.style.opacity = opacity; arrow.style.transform = `scale(${scale})`;
  dot.style.opacity = ring ? 0.45 * (1 - ring) : 0; dot.style.transform = `scale(${0.25 + 0.75 * ring})`;
  p.showPopover();
}"""
SCROLLER = """(el) => {
  let s = el.parentElement;
  while (s && !(s.scrollHeight > s.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(s).overflowY))) s = s.parentElement;
  window.demoScroller = s || document.scrollingElement;
  return window.demoScroller.scrollTop;
}"""

MANUALS = [
    ("Dishwasher", "Nordvik", "DW 600", "Kitchen", "#33658a", {
        "Safety": "Connect the appliance to an earthed socket only. Keep children away from the open door.",
        "Loading the baskets": "Place large pans in the lower basket. Make sure the spray arms can turn freely.",
        "Descaling": "Descale the dishwasher every three months, or when the scale light is on. Pour 250 ml of descaler "
                     "into the empty machine and run the 65 °C programme.",
        "Error codes": "E15: water in the base tray. Close the tap, unplug the appliance and check the supply hose for leaks. "
                       "If the hose is dry, call service. E24: the water does not drain. Clean the filter and the drain pump."}),
    ("Coffee machine", "Brontë", "Barista 3", "Kitchen", "#7b4b2a", {
        "First use": "Fill the water tank and rinse the system twice before you make coffee.",
        "Milk frother": "Rinse the milk frother after every use. Take it apart once a week.",
        "Descaling": "The orange light means it is time to descale the machine. Never use vinegar: it damages the seals. "
                     "Pour 125 ml of liquid descaler and 1 litre of water into the tank, place a bowl under the spout "
                     "and hold the Rinse button for three seconds. This takes about 20 minutes."}),
    ("Washing machine", "Nordvik", "WM 8 Eco", "Utility room", "#2f6f5e", {
        "Programmes": "Eco 40-60 cleans normally soiled cotton and uses the least energy.",
        "Cleaning the filter": "Open the flap at the bottom right, drain the water into a tray and unscrew the filter.",
        "Error codes": "F21: the pump is blocked. Clean the filter and start the programme again."}),
    ("Heat pump", "Aerona", "HP 5", "Utility room", "#8a3b4a", {
        "Display": "The display shows the outdoor temperature and the heating mode.",
        "Reset the filter light": "Hold the Filter button for five seconds to reset the light after cleaning."}),
]


def make_pdf(page: Page, title: str, brand: str, model: str, colour: str, chapters: dict[str, str]) -> bytes:
    body = "".join(f"<section><h1>{h}</h1><p>{t}</p></section>" for h, t in chapters.items())
    page.set_content(f"""<style>
      body {{ font: 17px/1.6 Helvetica, Arial, sans-serif; margin: 0 }} section {{ break-before: page; padding: 60px }}
      .cover {{ background: {colour}; color: #fff; height: 100vh; padding: 70px; box-sizing: border-box }}
      .cover p {{ font-size: 64px; font-weight: 700; margin: 120px 0 10px }}</style>
      <div class="cover">{brand}<p>{title}</p>{model} · User manual</div>{body}""")
    return page.pdf(format="A5", print_background=True, outline=True, tagged=True)


def ease(f: float) -> float:
    """Starts and stops without a jolt, like a hand does (minimum jerk)."""
    return f ** 3 * (10 - 15 * f + 6 * f * f)


class Recorder:
    """The pointer is only there while it has something to do: it fades in, moves, clicks and fades out."""

    def __init__(self, page: Page, folder: Path):
        self.page, self.folder, self.frames = page, folder, []
        self.at, self.opacity = (640.0, 330.0), 0.0

    def hold(self, seconds: float) -> None:
        path = self.folder / f"{len(self.frames):04}.png"
        self.page.screenshot(path=path)
        self.frames.append((path, max(1, round(seconds / FRAME)) * FRAME))

    def draw(self, scale: float = 1, ring: float = 0) -> None:
        self.page.evaluate(DRAW, [*self.at, self.opacity, scale, ring])
        self.hold(FRAME)

    def reveal(self, selector: str) -> None:
        target = self.page.locator(selector).first
        start = target.evaluate(SCROLLER)
        target.scroll_into_view_if_needed()
        end = self.page.evaluate("window.demoScroller.scrollTop")
        steps = 12 if abs(end - start) > 2 else 0
        for i in range(1, steps + 1):
            self.page.evaluate("(top) => window.demoScroller.scrollTo({top, behavior: 'instant'})",
                               start + (end - start) * ease(i / steps))
            self.hold(FRAME)

    def point(self, selector: str) -> None:
        self.reveal(selector)
        box = self.page.locator(selector).first.bounding_box()
        start, to = self.at, (box["x"] + min(box["width"] / 2, 120), box["y"] + box["height"] / 2)
        dx, dy = to[0] - start[0], to[1] - start[1]
        distance = math.hypot(dx, dy)
        steps = round(10 + distance / 45)  # 0.4 s for a small move, 1 s across the page
        for i in range(1, steps + 1):
            f = ease(i / steps)
            bend = math.sin(math.pi * f) * 0.06  # a slight arc
            self.at = (start[0] + dx * f - dy * bend, start[1] + dy * f + dx * bend)
            self.opacity = min(1.0, self.opacity + 0.25)
            self.page.mouse.move(*self.at)
            self.draw()

    def click(self, selector: str) -> None:
        self.point(selector)
        self.hold(0.12)
        for scale in (0.92, 0.84):
            self.draw(scale)
        self.page.mouse.click(*self.at)
        for i in range(1, 9):
            if i > 4:
                self.opacity = max(0.0, self.opacity - 0.25)
            self.draw(min(1, 0.84 + 0.04 * i), i / 8)

    def type(self, text: str, pause: float = 0.08) -> None:
        for c in text:
            self.page.keyboard.type(c)
            self.hold(pause)

    def save(self, target: Path) -> None:
        listing = self.folder / "frames.txt"
        listing.write_text("".join(f"file '{p}'\nduration {s}\n" for p, s in self.frames) + f"file '{self.frames[-1][0]}'\n")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", listing, "-vf",
                        "fps=25,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle",
                        target], check=True)


def ask(url: str, folder: Path) -> None:
    """Every question is a conversation of its own, with no tools but the app's."""
    empty = folder / "empty"
    empty.mkdir()
    servers = {"mcpServers": {"manualcity": {"type": "http", "url": f"{url}/mcp"}}}
    chat = []
    for question in QUESTIONS:
        out = subprocess.run(
            ["claude", "-p", question, "--model", "sonnet", "--restricted", "--strict-mcp-config", "--mcp-config",
             json.dumps(servers), "--tools", "", "--allowedTools", "mcp__manualcity", "--no-session-persistence",
             "--system-prompt", "You are the assistant in a chat app. Say only what the user's manuals say, in at most "
             "50 words of Markdown, and end with a link to the page.", "--output-format", "stream-json", "--verbose"],
            cwd=empty, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=120).stdout
        events = [json.loads(line) for line in out.splitlines()]
        calls = [{"tool": c["name"].removeprefix("mcp__manualcity__"), "input": c["input"]}
                 for e in events if e["type"] == "assistant" for c in e["message"]["content"] if c["type"] == "tool_use"]
        chat.append({"question": question, "calls": calls, "answer": events[-1]["result"].replace(url, "{url}")})
    CHAT.write_text(json.dumps(chat, indent=2, ensure_ascii=False) + "\n")


def describe(call: dict) -> str:
    """What the assistant looked up, in words instead of a tool call."""
    given = call["input"]
    if call["tool"] == "search_manuals":
        return f"Search your manuals: “{given['query']}”"
    if call["tool"] == "read_manual_pages":
        first, last = given["start_page"], given.get("end_page") or given["start_page"]
        return f"Read {MANUALS[given['manual_id'] - 1][0]}, page {first}" + (f" to {last}" if last != first else "")
    return call["tool"].replace("_", " ").capitalize()


def talk(page: Page, rec: Recorder, url: str, turn: dict) -> None:
    for i in range(1, len(turn["question"]) + 1):
        page.evaluate("(t) => { composer.textContent = t; }", turn["question"][:i])
        rec.hold(FRAME)
    rec.hold(0.4)
    page.evaluate("send()")
    for call in turn["calls"]:
        page.evaluate("(text) => call(text)", describe(call))
        for i in range(20):
            page.evaluate("(angle) => { spin(angle); follow(); }", i * 24)
            rec.hold(FRAME)
        page.evaluate("done()")
        rec.hold(0.2)
    left = page.evaluate("(text) => answer(text)", turn["answer"].replace("{url}", url))
    while left:
        left = page.evaluate("() => { const left = reveal(1); follow(); return left; }")
        rec.hold(FRAME)
    while not page.evaluate("follow()"):
        rec.hold(FRAME)


def record(page: Page, rec: Recorder, url: str) -> None:
    page.goto((ROOT / "docs/demo/chat.html").as_uri())
    page.evaluate(POINTER)
    rec.hold(0.8)
    chat = json.loads(CHAT.read_text())
    for i, turn in enumerate(chat):
        talk(page, rec, url, turn)
        rec.hold(2 if i == 0 else 3.2)
        if i == 0:  # follow the link to the page in the manual
            with page.expect_popup() as popup:
                rec.click(".answer a")
            pdf = popup.value
            pdf.set_viewport_size(SIZE)
            pdf.wait_for_timeout(2000)  # Chrome's PDF viewer does not say when it has drawn the page
            rec.page = pdf
            rec.hold(2.4)
            pdf.close()
            rec.page = page
            rec.hold(0.5)

    # The library behind it.
    page.goto(url)
    page.wait_for_function("document.querySelectorAll('.manual img').length === 4 && "
                           "[...document.querySelectorAll('.manual img')].every((i) => i.complete && i.naturalWidth)")
    page.evaluate(POINTER)
    rec.hold(1.6)
    rec.click("#q")
    rec.type("descale")
    page.wait_for_function("document.querySelectorAll('.hit mark').length > 1")
    rec.hold(2.6)


def main() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    python = os.environ.get("APP_PYTHON", str(ROOT / ".venv/bin/python"))
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        folder = Path(tmp)
        env = {"PATH": os.environ["PATH"], "DATA_DIR": str(folder / "data"), "PUBLIC_URL": url}
        server = subprocess.Popen([python, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
                                  cwd=ROOT, env=env)
        try:
            for _ in range(100):
                try:
                    if httpx.get(f"{url}/healthz").is_success:
                        break
                except httpx.TransportError:
                    time.sleep(0.2)
            else:
                sys.exit("The app did not start.")
            browser = pw.chromium.launch(channel="chrome")
            printer = browser.new_page()
            for title, brand, model, category, colour, chapters in MANUALS:
                pdf = make_pdf(printer, title, brand, model, colour, chapters)
                httpx.post(f"{url}/api/manuals", files={"file": (f"{title}.pdf", pdf, "application/pdf")}, timeout=30,
                           data={"title": title, "brand": brand, "model": model, "category": category}).raise_for_status()
            if "--ask" in sys.argv:
                ask(url, folder)
            page = browser.new_page(viewport=SIZE, color_scheme="light", locale="en-GB")
            page.set_default_timeout(8000)
            rec = Recorder(page, folder)
            record(page, rec, url)
            browser.close()
            rec.save(ROOT / "docs/demo/demo.gif")
        finally:
            server.terminate()
            server.wait(10)


if __name__ == "__main__":
    main()
