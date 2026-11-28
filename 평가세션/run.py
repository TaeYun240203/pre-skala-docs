#!/usr/bin/env python3
"""AOM 평가세션 러너.

시나리오마다 새 유저로 로그인해 채팅으로 컨텍스트를 넣고, scenarios.json의 녹음과 위치를
AOM 웹소켓 v1에 실제 속도로 넣는다. AOM이 돌려준 것, Navi가 채팅에 쓴 말, 기대 반응을
시간순으로 찍는다. 녹음이 없는 시나리오는 전사문을 주입 입구에 넣는다. 쓰는 법은 README.md에 있다.
웹소켓 형식은 볼트의 `계약/AOM 웹소켓 스펙.md`, 나머지 입구는 배포된 `team14`의 것을 따른다.
"""
import argparse
import asyncio
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import websockets

HERE = Path(__file__).resolve().parent
DEFAULT_URL = "wss://hack2026-team14.pre-skala.com/aom/v1/stream"  # 판교캠퍼스 망에서만 열린다
LOCAL = {"chat": 18000, "account": 18001, "harness": 18002, "app": 18080, "db": 55440}  # local.py가 띄우는 포트
FRAME = 3200  # 0.1초. 16kHz 모노 s16le는 1초에 32,000바이트다
BPS = 32000
HOME = [37.5665, 126.9780]  # 시나리오가 위치를 정하지 않았을 때 보내는 자리
CLOSE_WAIT = 60  # stop 뒤 AOM은 STT 10초, 감지 5초, 트리거 30초까지 마무리한 다음에 닫는다
AUDIO = {"encoding": "pcm_s16le", "sample_rate": 16000, "channels": 1}
START_KEYS = ("v", "token", "user_id", "device_id", "session_id", "started_at", "audio")
STEP_KEYS = ("say", "pause", "location", "route", "restart", "chat", "expect")
ASSERTS = ("silent", "proactive", "has", "not", "within", "state")  # expect에 붙이는 자동 판정 조건
MARK = {"say": "▶", "aom": "◀", "agent": "◆", "loc": "⌖", "chat": "⌨", "expect": "◎", "info": "·", "error": "✗",
        "pass": "✔", "fail": "✘"}


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def clip_path(cid):
    return HERE / "clips" / f"{cid}.wav"


def load_clip(cid):
    with wave.open(str(clip_path(cid)), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 16000):
            sys.exit(f"{cid}.wav가 16kHz 모노 16비트가 아니다. README의 변환 명령으로 바꾼다.")
        return w.readframes(w.getnframes())


def meters(a, b):
    return math.hypot((b[0] - a[0]) * 110540, (b[1] - a[1]) * 111320 * math.cos(math.radians(a[0])))


def along(pts, f):
    """꺾은선 pts의 전체 길이 중 f(0~1)만큼 간 자리."""
    segs = list(zip(pts, pts[1:]))
    d = f * sum(meters(a, b) for a, b in segs)
    for i, (a, b) in enumerate(segs):
        s = meters(a, b)
        if d <= s or i == len(segs) - 1:
            k = min(d / s, 1) if s else 0
            return [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k]
        d -= s


def request(method, url, body, headers):
    """JSON을 보내고 JSON을 받는다. 2xx가 아니면 RuntimeError."""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json", **headers}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        hint = " 판교캠퍼스 망인지 본다." if e.code == 403 else ""
        detail = e.read()[:200].decode(errors="replace")
        raise RuntimeError(f"{method} {urlsplit(url).path} → {e.code} {detail}{hint}") from None


def judge(st, msgs, states=()):
    """expect의 조건으로 통과('p')와 실패('f')를 가린다. 조건이 없으면 None이고 사람이 판정한다.
    조건은 최소한이다. 통과여도 기대 문장과 실제 글을 견줘 본다.
    silent: 선톡이 없어야 한다. proactive: 선톡이 있어야 하고, 낱말은 선톡에서만 찾는다.
    has: 묶음마다 낱말 하나는 들어 있어야 한다. not: 하나도 들어 있으면 안 된다.
    within: 마지막 대사가 끝난 뒤 그 초 안에 선톡이 와야 한다. 전사문 주입에서는 잴 수 없어 보지 않는다.
    state: AOM이 잡은 상태(◀ 상태)에 묶음마다 낱말 하나는 들어 있어야 한다. 부르지 않아도 감지는 했는지 본다."""
    if not any(k in st for k in ASSERTS):
        return None
    pro = [m for m in msgs if m.get("kind") == "proactive"]
    text = "\n".join(m["text"] for m in (pro if st.get("proactive") else msgs))
    ok = not (st.get("silent") and pro) and not (st.get("proactive") and not pro)
    ok = ok and all(any(w in text for w in group) for group in st.get("has", []))
    ok = ok and not any(w in text for w in st.get("not", []))
    ok = ok and all(any(w in "\n".join(states) for w in group) for group in st.get("state", []))
    lags = [m["lag"] for m in pro if m.get("lag") is not None]
    if "within" in st and lags:
        ok = ok and min(lags) <= st["within"]
    return "p" if ok else "f"


def batched(steps, clips):
    """전사문 주입용. 구간(restart 사이)의 대사를 첫 대사 자리에 한 묶음으로 모은다.
    주입 입구는 부를 때마다 새 세션이라, 대사를 나눠 넣으면 AOM이 앞 대사를 잊는다."""
    out, batch, t = [], None, 0.0
    for st in steps:
        if "say" not in st:
            t += st.get("pause", 0)
            if "restart" in st:
                batch, t = None, 0.0
            out.append(st)
            continue
        if batch is None:
            batch = []
            out.append({"inject": batch})
        dur = 1 + len(clips[st["say"]]["text"]) * 0.12  # 말하는 데 걸리는 시간 어림
        batch.append((t, t + dur, st["say"]))
        t += dur + st.get("gap", 0.8)
    return out


class Run:
    """시나리오 한 번. 유저를 만들고, 채팅으로 컨텍스트를 넣고, 대사를 넣는다.
    mode는 audio(웹소켓에 음성), text(전사문 주입), speaker(스피커로 틀어 실제 폰이 듣게 한다)다."""

    def __init__(self, cfg, speed=1.0, mode="audio"):
        self.cfg, self.speed, self.mode = cfg, speed, mode
        self.text, self.kept = mode == "text", None
        self.t0 = time.monotonic()
        self.events, self.checks, self.sessions = [], [], []
        self.tasks, self.bg, self.poller = [], [], None
        self.pos, self.said, self.ws = HOME, None, None
        self.user_id = None
        self.headers = {"X-AOM-Token": cfg["token"], "X-App-Token": cfg["token"]}
        self.inbox, self.last_id, self.lock = [], 0, asyncio.Lock()
        self.states = []  # 앞 expect 뒤로 AOM이 잡은 상태

    def log(self, kind, text, **extra):
        t = round(time.monotonic() - self.t0, 2)
        self.events.append({"t": t, "kind": kind, "text": text, **extra})
        print(f"[{t:7.1f}s] {MARK[kind]} {text}", flush=True)

    async def wait(self, sec):
        await asyncio.sleep(sec / self.speed)

    async def http(self, method, path, body=None):
        # 배포에서는 한 주소가 경로로 서비스를 가른다. 로컬에서는 서비스마다 포트가 달라 경로 앞머리로 고른다
        base = next((b for prefix, b in self.cfg.get("bases", {}).items() if path.startswith(prefix)), self.cfg["http"])
        return await asyncio.to_thread(request, method, base + path, body, self.headers)

    async def login(self):
        """이름 로그인으로 새 유저를 만든다. 시나리오끼리 일정, 기억, AOM의 30분 중복 막기가 섞이지 않는다.
        이 유저는 워크스페이스 자리를 쓰지 않는다. 자리는 앱이 /workspace/v1/seat를 불러야 생긴다.
        AOM_ACCESS_TOKEN이 있으면 유저를 만들지 않고 그 계정(시연 계정)으로 돈다."""
        if self.cfg.get("access_token"):
            self.headers["Authorization"] = "Bearer " + self.cfg["access_token"]
            self.user_id = (await self.http("GET", "/api/me"))["user_id"]
            if self.cfg.get("reset"):  # 같은 계정으로 대본을 되풀이할 수 있게 처음 상태로 돌린다
                got = await self.http("POST", "/chat/v1/reset", {"confirm": self.user_id})
                wiped = ", ".join(f"{k} {v}줄" for k, v in got["deleted"].items() if v) or "지울 것이 없었다"
                self.log("info", f"계정을 처음 상태로 돌렸다: {wiped}")
            last = (await self.http("GET", "/chat/v1/messages?limit=1"))["messages"]
            self.last_id = last[-1]["id"] if last else 0  # 예전 대화는 읽지 않는다
            self.kept = {x["schedule_id"] for x in (await self.http("GET", "/harness/v1/schedules"))["schedules"]}
            self.log("info", f"받은 계정 {self.user_id}로 돈다. 새 유저를 만들지 않는다")
        else:
            # 로컬의 계정 서비스(SQLite)는 같은 이름이면 같은 유저를 돌려준다. 시나리오마다 다른 유저가 되게 이름에 꼬리를 단다
            tail = f" {uuid.uuid4().hex[:6]}" if self.cfg.get("local") else ""
            got = await self.http("POST", "/api/auth/dev", {"name": self.cfg["user_name"] + tail})
            self.user_id = got["user"]["user_id"]
            self.headers["Authorization"] = "Bearer " + got["access_token"]
            self.log("info", f"새 유저 {self.user_id} ({self.cfg['user_name']})")
        self.poller = asyncio.create_task(self._poll())

    async def tidy(self):
        """받은 계정으로 돌았으면 이번 실행이 만든 알람을 지운다. 리허설이 시연 계정에 알람을 쌓지 않게 한다."""
        if self.kept is None:
            return
        for x in (await self.http("GET", "/harness/v1/schedules"))["schedules"]:
            if x["schedule_id"] not in self.kept:
                await self.http("DELETE", f"/harness/v1/schedules/{x['schedule_id']}")
                self.log("info", f"이번 실행이 만든 알람을 지웠다: {x.get('title')}")

    async def fetch(self):
        """채팅에 새로 온 말을 읽어 찍는다."""
        async with self.lock:
            got = await self.http("GET", f"/chat/v1/messages?after={self.last_id}&limit=100")
            for m in got["messages"]:
                self.last_id = max(self.last_id, m["id"])
                if m["role"] != "agent":
                    continue
                kind = "선톡" if m.get("kind") == "proactive" else "답"
                buttons = f" [버튼: {' / '.join(map(str, m['buttons']))}]" if m.get("buttons") else ""
                m["lag"] = round(time.monotonic() - self.said, 1) if self.said else None  # 읽는 간격만큼 길게 재진다
                lag = f" (발화 끝 +{m['lag']}초)" if kind == "선톡" and self.said else ""
                self.log("agent", f"Navi {kind}: {m['text']}{buttons}{lag}", msg=m)
                self.inbox.append(m)

    async def _poll(self):
        while True:
            try:
                await self.fetch()
            except (OSError, RuntimeError) as e:
                self.log("error", f"채팅 읽기 실패: {e}")
                await self.wait(10)
            await self.wait(0.5)

    async def chat(self, text, reply=0):
        """채팅에 한 줄 넣는다. reply가 있으면 그 초까지 Navi의 답을 기다린다 (컨텍스트용)."""
        self.log("chat", f"채팅: {text}")
        n = len(self.inbox)
        await self.http("POST", "/chat/v1/messages", {"text": text, "client_id": uuid.uuid4().hex})
        end = time.monotonic() + reply / self.speed
        while len(self.inbox) == n and time.monotonic() < end:
            await self.wait(0.5)
        if reply and len(self.inbox) == n:
            self.log("error", f"{reply}초 안에 Navi의 답이 없다")
        while reply and len(self.inbox) > n:  # 답이 여러 번에 나눠 오기도 한다. 6초 동안 더 오지 않아야 넘어간다
            n = len(self.inbox)
            await self.wait(6)

    async def _json(self, obj):
        if self.ws is None:  # 전사문 주입과 스피커 방식에는 웹소켓이 없다
            return
        try:
            await self.ws.send(json.dumps(obj, ensure_ascii=False))
        except websockets.ConnectionClosed:
            pass  # 끊김은 _recv가 알리고 단계를 멈춘다

    async def locate(self, lat, lng, mps=0.0, quiet=False):
        self.pos, self.loc_at = [lat, lng], time.monotonic()
        await self._json({"type": "location", "at": now_iso(), "lat": round(lat, 6), "lng": round(lng, 6),
                          "accuracy_m": 10.0, "speed_mps": round(mps, 1)})
        if not quiet:
            self.log("loc", f"위치 {lat:.4f}, {lng:.4f} ({mps:.0f} m/s)")

    async def open(self):
        c = self.cfg
        self.ws = await websockets.connect(c["url"], open_timeout=10)
        self.sid = str(uuid.uuid4())
        start = {"type": "start", "v": 1, "token": c["token"], "user_id": self.user_id, "device_id": c["device_id"],
                 "session_id": self.sid, "started_at": now_iso(), "audio": AUDIO, "user_name": c["user_name"]}
        await self.ws.send(json.dumps(start, ensure_ascii=False))
        msg = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
        if msg.get("type") != "ready":
            raise RuntimeError(f"ready가 아니라 {msg}가 왔다")
        self.log("info", f"세션 열림 {self.sid[:8]}")
        self.buf, self.sent, self.stopping = bytearray(), 0, False
        self.idle = asyncio.Event()
        self.idle.set()
        await self.locate(*self.pos)  # 스펙 4.3: ready 직후 현재 위치를 한 번 보낸다
        self.tasks = [asyncio.create_task(f()) for f in (self._pump, self._recv, self._beat)]

    async def _pump(self):
        base, n = time.monotonic(), 0
        try:
            while not self.stopping:
                chunk = bytes(self.buf[:FRAME])
                del self.buf[:FRAME]
                await self.ws.send(chunk.ljust(FRAME, b"\0"))  # 빈 구간 없이, 조용할 때는 무음을 보낸다
                self.sent += FRAME
                if not self.buf:
                    self.idle.set()
                n += 1
                await asyncio.sleep(max(0, base + n * 0.1 / self.speed - time.monotonic()))
        except websockets.ConnectionClosed:
            pass

    async def _recv(self):
        try:
            async for m in self.ws:
                if isinstance(m, bytes):
                    continue
                try:
                    msg = json.loads(m)
                except ValueError:
                    msg = {"type": "?", "raw": m}
                kind = msg.get("type")
                if kind == "transcript":
                    lag = f" (발화 끝 +{time.monotonic() - self.said:.1f}초)" if self.said else ""
                    self.log("aom", f"전사: {msg.get('text')}{lag}", msg=msg)
                elif kind == "state":
                    self.states.append(msg.get("summary") or "")
                    self.log("aom", f"상태: {msg.get('summary')}", msg=msg)
                else:
                    self.log("error" if kind == "error" else "aom", json.dumps(msg, ensure_ascii=False), msg=msg)
        except websockets.ConnectionClosed:
            pass
        if not self.stopping:
            self.log("error", f"AOM이 연결을 닫았다 (코드 {self.ws.close_code} {self.ws.close_reason})")
            self.steps.cancel()

    async def _beat(self):
        while True:  # 스펙 4.3: 움직이지 않아도 30초에 한 번은 보낸다
            await self.wait(30)
            if time.monotonic() - self.loc_at >= 29 / self.speed:
                await self.locate(*self.pos, quiet=True)

    async def _route(self, pts, seconds):
        mps = sum(meters(a, b) for a, b in zip(pts, pts[1:])) / seconds
        n = max(1, round(seconds / 5))
        for i in range(1, n + 1):
            await self.wait(seconds / n)
            await self.locate(*along(pts, i / n), mps)

    async def close(self):
        self.stopping = True
        self.tasks[2].cancel()
        await self.tasks[0]  # stop 뒤에는 아무것도 보내지 않도록 음성부터 멈춘다
        await self._json({"type": "stop"})
        try:
            await asyncio.wait_for(self.ws.wait_closed(), CLOSE_WAIT)
        except asyncio.TimeoutError:
            self.log("error", f"stop 뒤 {CLOSE_WAIT}초 안에 AOM이 닫지 않아 러너가 닫았다")
            await self.ws.close()
        await self.tasks[1]
        self.sessions.append({"session_id": self.sid, "sent": self.sent, "close_code": self.ws.close_code})
        self.log("info", f"세션 닫힘 (코드 {self.ws.close_code}, 보낸 음성 {self.sent / BPS:.1f}초)")

    async def inject(self, batch, clips):
        """구간의 대사를 전사문으로 한 번에 넣고, AOM이 낸 변화를 찍는다. 마지막 대사가 지금 끝난 것으로 시각을 맞춘다."""
        t0 = datetime.now().astimezone() - timedelta(seconds=batch[-1][1])

        def at(sec):
            return (t0 + timedelta(seconds=sec)).isoformat(timespec="milliseconds")

        who, sentences = {}, []
        for a, b, cid in batch:
            c = clips[cid]
            said = re.sub(r"\([^)]*\)", "", c["text"]).strip()  # 괄호 안은 녹음하는 사람에게 주는 지시다
            self.log("say", f"{c['who']}: {said or c['text'] + ' → 글로 옮길 수 없어 뺀다'} (전사문)", clip=cid)
            if said:  # 실제 STT처럼 화자를 이름이 아니라 번호로 준다
                sentences.append({"speaker": str(who.setdefault(c["who"], len(who) + 1)), "text": said,
                                  "start": at(a), "end": at(b)})
        got = await self.http("POST", "/aom/v1/inject", {
            "user_id": self.user_id, "user_name": self.cfg["user_name"], "sentences": sentences,
            "location": {"at": at(batch[-1][1]), "lat": self.pos[0], "lng": self.pos[1]}})
        for ch in got["changes"]:
            if ch.get("kind") == "state":
                self.states.append(ch.get("current_state") or "")
            called = "불렀다" if ch.get("called") else f"부르지 않았다: {ch.get('reason')}"
            trig = f", 트리거 {ch['trigger_status']}" if ch.get("trigger_status") else ""
            self.log("aom", f"대사 {ch.get('after')} 뒤 {ch.get('kind')}/{ch.get('category')} "
                            f"\"{ch.get('what')}\" → {called}{trig}", msg=ch)
        if not got["changes"]:
            self.log("aom", "변화 없음: AOM이 아무 일도 내지 않았다")
        if got.get("failures"):
            self.log("error", f"AOM의 변화 감지가 {got['failures']}번 실패했다")

    async def step(self, st, clips, ask):
        if "say" in st:
            c = clips[st["say"]]
            self.log("say", f"{c['who']}: {c['text']}", clip=st["say"])
            self.said = None  # 재생 중에 온 것에는 앞 대사 기준의 지연을 붙이지 않는다
            if self.mode == "speaker":  # 실제 폰이 듣도록 이 컴퓨터의 스피커로 튼다 (macOS)
                await asyncio.to_thread(subprocess.run, ["afplay", str(clip_path(st["say"]))], check=True)
            else:
                self.buf.extend(load_clip(st["say"]))
                self.idle.clear()
                await self.idle.wait()
            self.said = time.monotonic()
            await self.wait(st.get("gap", 0.8))
        elif "inject" in st:
            await self.inject(st["inject"], clips)
        elif "pause" in st:
            await self.wait(st["pause"])
        elif "location" in st:
            await self.locate(*st["location"])
        elif "route" in st:  # 뒤 단계와 겹쳐서 움직인다
            self.bg.append(asyncio.create_task(self._route(st["route"], st["seconds"])))
        elif "restart" in st:  # 앱을 껐다 켠다: 새 연결, 새 session_id. 전사문 주입에서는 구간만 나뉜다
            if self.mode == "audio":
                await self.close()
            if self.mode == "speaker":
                self.log("info", "지금 폰에서 앱을 껐다 켠다")
                if ask:
                    await ask("껐다 켰으면 Enter ")
            await self.wait(st["restart"])
            if self.mode == "audio":
                await self.open()
        elif "chat" in st:
            await self.chat(st["chat"])
        elif "expect" in st:
            self.log("expect", f"기대: {st['expect']}")
            await self.wait(st.get("wait", 30))
            if self.poller:
                await self.fetch()
            msgs, self.inbox = self.inbox, []  # 앞 expect 뒤로 Navi가 쓴 말
            states, self.states = self.states, []
            verdict = judge(st, msgs, states)
            if verdict:
                self.log("pass" if verdict == "p" else "fail", "통과" if verdict == "p" else "실패")
            elif ask:
                verdict = await ask("판정 [p 통과 / f 실패 / s 건너뜀] 뒤에 메모: ")
            self.checks.append({"expect": st["expect"], "got": [m["text"] for m in msgs], "states": states,
                                "verdict": verdict})

    async def run(self, sc, clips, seeds, ask):
        self.steps = asyncio.current_task()
        try:
            await self.login()
            for line in seeds:
                await self.chat(line, reply=60)
            self.inbox = []  # 컨텍스트에 한 답은 판정에 넣지 않는다
            if self.mode == "audio":
                await self.open()
            for st in batched(sc["steps"], clips) if self.text else sc["steps"]:
                await self.step(st, clips, ask)
            if self.mode == "audio":
                await self.close()
        except asyncio.CancelledError:
            pass  # _recv가 까닭을 이미 찍었다
        except (OSError, RuntimeError, asyncio.TimeoutError, websockets.WebSocketException,
                subprocess.SubprocessError) as e:
            self.log("error", f"{type(e).__name__}: {e}")
        finally:
            try:
                await self.tidy()
            except (OSError, RuntimeError) as e:
                self.log("error", f"알람 정리 실패: {e}")
            for t in self.bg + self.tasks + [self.poller]:
                if t:
                    t.cancel()


async def fake_aom(ws, seen, verbose=False):
    """스펙 10절의 가짜 AOM. start를 검사해 ready를 주고, 받은 것을 세기만 한다."""
    rec = {"start": None, "texts": [], "frames": []}
    seen.append(rec)

    async def refuse(code, close, message):
        await ws.send(json.dumps({"type": "error", "code": code, "message": message}, ensure_ascii=False))
        await ws.close(close)

    try:
        start = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert start["type"] == "start" and all(k in start for k in START_KEYS)
    except Exception:
        return await refuse("bad_start", 1008, "첫 메시지가 start가 아니거나 필수 필드가 없다")
    if start["audio"] != AUDIO:
        return await refuse("unsupported_audio", 1003, "audio 값이 v1 형식과 다르다")
    rec["start"] = start
    await ws.send(json.dumps({"type": "ready", "session_id": start["session_id"]}))
    async for m in ws:
        if isinstance(m, bytes):
            rec["frames"].append(len(m))
            continue
        msg = json.loads(m)
        rec["texts"].append(msg)
        if verbose:
            print(f"음성 {sum(rec['frames']) / BPS:6.1f}초 | {m}", flush=True)
        if msg.get("type") == "stop":
            break
    await ws.close(1000)


class FakeHttp(BaseHTTPRequestHandler):
    """자체 점검용 가짜 계정, 채팅, 주입, 알람 입구. 채팅은 유저의 말마다 답을 하나 달고, "알람"이 든 말에는 알람을 하나 만든다."""

    posts, msgs, alarms = [], [], []

    def reply(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/api/me":
            return self.reply({"user_id": "u_9"})
        if url.path == "/harness/v1/schedules":
            return self.reply({"schedules": self.alarms})
        if "after" not in query:
            return self.reply({"messages": self.msgs[-int(query["limit"][0]):]})
        self.reply({"messages": [m for m in self.msgs if m["id"] > int(query["after"][0])]})

    def do_DELETE(self):
        self.alarms[:] = [x for x in self.alarms if x["schedule_id"] != self.path.rsplit("/", 1)[-1]]
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.posts.append((self.path, body, self.headers.get("X-AOM-Token"), self.headers.get("Authorization")))
        if self.path == "/api/auth/dev":
            return self.reply({"user": {"user_id": "u_1"}, "access_token": "s"})
        if self.path == "/aom/v1/inject":
            return self.reply({"changes": [], "failures": 0})
        if self.path == "/chat/v1/reset":
            wiped = {"chat.messages": len(self.msgs), "harness.schedules": len(self.alarms)}
            self.msgs[:], self.alarms[:] = [], []
            return self.reply({"deleted": wiped, "message": None})
        if "알람" in body["text"]:
            self.alarms.append({"schedule_id": f"s_{len(self.alarms) + 1}", "title": body["text"]})
        for role, text in (("user", body["text"]), ("agent", "받았다: " + body["text"])):
            self.msgs.append({"id": len(self.msgs) + 1, "role": role, "kind": "reply", "text": text, "buttons": []})
        self.reply({"message": self.msgs[-2]}, 201)

    def log_message(self, *args):
        pass


async def serve_fake(port):
    async with websockets.serve(lambda ws: fake_aom(ws, [], verbose=True), "127.0.0.1", port):
        print(f"가짜 AOM: ws://127.0.0.1:{port}", flush=True)
        await asyncio.Future()


def blocked(sc):
    return sorted({s["say"] for s in sc["steps"] if "say" in s and not clip_path(s["say"]).exists()})


def check_data(data):
    ids = [sc["id"] for sc in data["scenarios"]]
    assert len(ids) == len(set(ids)), "시나리오 ID가 겹친다"
    tagged = {i for c in data["criteria"] for i in c["scenarios"]}
    assert tagged == set(ids), f"criteria와 scenarios의 ID가 어긋난다: {sorted(tagged ^ set(ids))}"
    for sc in data["scenarios"]:
        assert all(n in data["seeds"] for n in sc.get("seed", [])), f"{sc['id']}: 모르는 seed"
        for st in sc["steps"]:
            assert sum(k in st for k in STEP_KEYS) == 1, f"{sc['id']}: 모르는 단계 {st}"
            assert "say" not in st or st["say"] in data["clips"], f"{sc['id']}: clips에 없는 {st}"
            assert "expect" in st or not any(k in st for k in ASSERTS), f"{sc['id']}: 판정 조건은 expect에만 붙인다"
            assert not (st.get("silent") and st.get("proactive")), f"{sc['id']}: silent와 proactive를 함께 쓸 수 없다"
            assert all(isinstance(g, list) and g for g in st.get("has", []) + st.get("state", [])), \
                f"{sc['id']}: has와 state는 낱말 묶음의 목록이다"
            assert "within" not in st or st.get("proactive"), f"{sc['id']}: within은 proactive와 함께 쓴다"


async def selfcheck(data):
    """가짜 AOM, 계정, 채팅, 주입 입구에 20배속으로 넣어, 러너가 스펙 v1과 배포된 입구대로 보내는지 확인한다."""
    check_data(data)
    pro = {"kind": "proactive", "text": "알람을 취소할까요?"}
    assert judge({"proactive": True, "has": [["알람", "알림"], ["취소"]]}, [pro]) == "p"
    assert judge({"proactive": True, "has": [["취소"]]}, [{"kind": "reply", "text": "취소"}]) == "f", "선톡이어야 한다"
    assert judge({"silent": True}, [pro]) == "f" and judge({"silent": True}, [{"kind": "reply", "text": ""}]) == "p"
    assert judge({"not": ["취소"]}, [pro]) == "f" and judge({"not": ["취소"]}, []) == "p" and judge({}, [pro]) is None
    assert judge({"state": [["강의", "수업"]]}, [], ["강의를 듣는 중"]) == "p" and judge({"state": [["강의"]]}, []) == "f"
    late = dict(pro, lag=8.0)
    assert judge({"proactive": True, "within": 5}, [late]) == "f" and judge({"proactive": True, "within": 10}, [late]) == "p"
    assert judge({"proactive": True, "within": 5}, [pro]) == "p", "지연을 재지 못했으면 지연 조건은 보지 않는다"
    cid = next(c for c in sorted(data["clips"]) if clip_path(c).exists())
    sc = {"id": "selfcheck", "steps": [
        {"route": [[37.4979, 127.0276], [37.5006, 127.0364]], "seconds": 20}, {"say": cid},
        {"chat": "응"}, {"expect": "답이 온다", "wait": 3, "has": [["받았다"]]}, {"expect": "선톡은 없다", "wait": 1, "proactive": True},
        {"pause": 25},
        {"restart": 1}, {"say": cid}, {"pause": 35}]}
    seen = []
    FakeHttp.posts, FakeHttp.msgs, FakeHttp.alarms = [], [], [{"schedule_id": "s_0", "title": "원래 있던 알람"}]
    web = ThreadingHTTPServer(("127.0.0.1", 0), FakeHttp)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    async with websockets.serve(lambda ws: fake_aom(ws, seen), "127.0.0.1", 0) as server:
        cfg = {"url": f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
               "http": f"http://127.0.0.1:{web.server_port}",
               "token": "t", "access_token": None, "user_name": "평가", "device_id": "eval-runner"}
        run = Run(cfg, speed=20)
        await run.run(sc, data["clips"], ["씨앗"], None)
        text = Run(cfg, speed=20, mode="text")
        await text.run({"steps": [{"say": cid}, {"say": cid}, {"restart": 1}, {"say": cid}]}, data["clips"], [], None)
        own = Run(dict(cfg, access_token="mine"), speed=20, mode="text")  # 받은 계정으로 돌기
        await own.run({"steps": [{"chat": "알람 맞춰 줘"}, {"expect": "답이 온다", "wait": 2}]}, data["clips"], [], None)
        kept = [x["schedule_id"] for x in FakeHttp.alarms]
        again = Run(dict(cfg, access_token="mine", reset=True), speed=20, mode="text")  # 초기화하고 돌기
        await again.run({"steps": [{"pause": 1}]}, data["clips"], [], None)
    web.shutdown()
    assert not [e for e in run.events + text.events + own.events + again.events if e["kind"] == "error"], "러너가 오류를 찍었다"
    assert own.user_id == "u_9" and own.checks[0]["got"] == ["받았다: 알람 맞춰 줘"], "받은 계정으로 돌고, 예전 대화는 읽지 않아야 한다"
    assert sum(path == "/api/auth/dev" for path, *_ in FakeHttp.posts) == 2, "받은 계정으로 돌 때는 유저를 만들지 않아야 한다"
    assert kept == ["s_0"], "이번 실행이 만든 알람만 지워야 한다"
    assert FakeHttp.posts[-1][:2] == ("/chat/v1/reset", {"confirm": "u_9"}), "초기화는 자기 user_id를 적어 불러야 한다"
    assert FakeHttp.alarms == [] and FakeHttp.msgs == [], "초기화하면 그 계정의 대화와 알람이 비어야 한다"
    assert len(seen) == len(run.sessions) == 2, "음성 세션이 둘이어야 하고, 전사문 주입은 웹소켓을 열지 않아야 한다"
    assert seen[0]["start"]["session_id"] != seen[1]["start"]["session_id"], "세션마다 session_id가 달라야 한다"
    assert seen[0]["start"]["user_id"] == "u_1", "로그인으로 받은 user_id를 start에 실어야 한다"
    for rec, mine in zip(seen, run.sessions):
        assert rec["frames"] and all(n == FRAME for n in rec["frames"]), "프레임은 3,200바이트여야 한다"
        assert sum(rec["frames"]) == mine["sent"], "보낸 바이트와 받은 바이트가 다르다"
        assert rec["texts"][0]["type"] == "location", "ready 직후 위치를 보내야 한다"
        assert rec["texts"][-1]["type"] == "stop" and mine["close_code"] == 1000, "stop 뒤 1000으로 닫혀야 한다"
    assert sum(seen[0]["frames"]) >= len(load_clip(cid)), "녹음이 다 가지 않았다"
    assert len({(m["lat"], m["lng"]) for m in seen[0]["texts"] if m["type"] == "location"}) >= 4, "경로를 따라 위치가 바뀌어야 한다"
    assert sum(m["type"] == "location" for m in seen[1]["texts"]) >= 2, "30초마다 위치를 다시 보내야 한다"
    chats = [(body["text"], auth) for path, body, _, auth in FakeHttp.posts if path == "/chat/v1/messages"]
    assert chats == [("씨앗", "Bearer s"), ("응", "Bearer s"), ("알람 맞춰 줘", "Bearer mine")], \
        "컨텍스트와 chat 단계를 로그인한 유저로, 받은 계정으로 돌 때는 그 계정의 토큰으로 채팅에 넣어야 한다"
    assert run.checks[0]["got"] == ["받았다: 응"], "expect에는 컨텍스트의 답을 뺀, 그 사이에 온 말만 담아야 한다"
    assert [c["verdict"] for c in run.checks] == ["p", "f"], "조건이 맞으면 통과, 선톡이 없으면 실패여야 한다"
    injects = [(body, token) for path, body, token, _ in FakeHttp.posts if path == "/aom/v1/inject"]
    assert [len(body["sentences"]) for body, _ in injects] == [2, 1], "전사문은 구간마다 한 번에 넣어야 한다"
    assert all(token == "t" and body["user_id"] == "u_1" for body, token in injects), "주입에는 토큰과 user_id가 있어야 한다"
    print("자체 점검 통과")


def criteria_of(data, sid):
    return [c for c in data["criteria"] if sid in c["scenarios"]]


def show_list(data):
    for sc in data["scenarios"]:
        miss = blocked(sc)
        keys = ",".join(c["key"] for c in criteria_of(data, sc["id"]))
        print(f"{sc['id']:5} {keys:8} {'전사문 (녹음 없음 ' + ','.join(miss) + ')' if miss else '녹음':24} {sc['title']}")
    ok = {sc["id"] for sc in data["scenarios"] if not blocked(sc)}
    print("\n심사 기준마다 녹음으로 도는 수 / 전체 (위 목록의 둘째 칸이 기준이다). 나머지는 전사문으로 돈다:")
    for c in data["criteria"]:
        print(f"  {c['key']:4} {len(ok & set(c['scenarios'])):2}/{len(c['scenarios']):2}  {c['name']}: {c['ask']}")
    need = sorted({m for sc in data["scenarios"] for m in blocked(sc)})
    if need:
        print("\n더 받으면 녹음으로 돌릴 수 있는 대사 (clips/에 이 이름으로 넣는다):")
        for cid in need:
            print(f"  {cid}.wav  {data['clips'][cid]['who']}: {data['clips'][cid]['text']}")


def config(local=False):
    env = Path.home() / ".aom-eval" / "env"  # 토큰이 드니 볼트 밖에 둔다. 볼트는 GitHub와 동기화 폴더에 올라간다
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and not k.strip().startswith("#"):
                os.environ.setdefault(k.strip(), v.strip())
    cfg = {"url": os.environ.get("AOM_WS_URL") or DEFAULT_URL, "token": os.environ.get("AOM_WS_TOKEN"),
           "access_token": os.environ.get("AOM_ACCESS_TOKEN") or None,
           "user_name": os.environ.get("AOM_USER_NAME") or "평가",
           "device_id": os.environ.get("AOM_DEVICE_ID", "eval-runner")}
    if local:  # local.py가 띄운 서버. 토큰은 local로 고정이고, 서비스마다 포트가 다르다
        cfg.update(url=f"ws://127.0.0.1:{LOCAL['app']}/aom/v1/stream", token="local", access_token=None, local=True,
                   bases={f"/{name}/": f"http://127.0.0.1:{LOCAL[svc]}"
                          for name, svc in (("api", "account"), ("chat", "chat"), ("harness", "harness"))})
    if not cfg["token"]:
        sys.exit(f"AOM_WS_TOKEN이 없다. README의 설치 3번대로 {env}를 만든다.")
    u = urlsplit(cfg["url"])
    cfg["http"] = f"{'https' if u.scheme == 'wss' else 'http'}://{u.netloc}"  # 계정, 채팅, 주입 입구는 같은 호스트에 있다
    return cfg


async def play(sc, data, cfg, ask, speed, mode):
    print(f"\n=== {sc['id']} {sc['title']} ===")
    crit = criteria_of(data, sc["id"])
    for c in crit:
        print(f"심사 기준 {c['key']} {c['name']}: {c['ask']}")
    if mode == "audio" and blocked(sc):
        mode = "text"
    moves = any("route" in st or "location" in st for st in sc["steps"])
    if mode == "text":
        print("전사문 주입으로 돈다. 구간의 대사를 한 번에 넣으므로 대사 사이의 시간과 지연은 볼 수 없다.")
        if moves:
            print("위치 이동은 주입으로 보낼 수 없다. 이 장면은 녹음이 있어야 제대로 본다.")
    if mode == "speaker":
        print("스피커로 튼다. 폰에서 앱을 켜 두고 이 컴퓨터의 스피커 가까이에 둔다.")
        if moves:
            print("위치는 폰이 스스로 보낸다. 이 장면의 위치 단계는 아무것도 보내지 않는다.")
    seeds = [line for name in sc.get("seed", []) for line in data["seeds"][name]]
    run = Run(cfg, speed, mode)
    await run.run(sc, data["clips"], seeds, ask)
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    path = out / f"{datetime.now():%Y%m%d-%H%M%S}_{sc['id']}.json"
    path.write_text(json.dumps({"scenario": sc["id"], "title": sc["title"], "criteria": [c["key"] for c in crit],
                                "mode": mode, "own_account": bool(cfg["access_token"]), "seed": seeds, "url": cfg["url"],
                                "user_id": run.user_id, "sessions": run.sessions, "checks": run.checks,
                                "events": run.events}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"결과: {path}")
    marks = [(c["verdict"] or "?")[:1] for c in run.checks]
    tally = {"통과": marks.count("p"), "실패": marks.count("f"),
             "사람 판정": len(marks) - marks.count("p") - marks.count("f"),
             "오류": sum(e["kind"] == "error" for e in run.events)}
    print(f"{sc['id']}: " + ", ".join(f"{k} {v}" for k, v in tally.items() if v or k in ("통과", "실패")))
    return tally


def main():
    ap = argparse.ArgumentParser(description="AOM 평가세션 러너")
    ap.add_argument("ids", nargs="*", help="돌릴 시나리오 ID (예: A1 C3)")
    ap.add_argument("--list", action="store_true", help="시나리오, 심사 기준, 모자란 녹음을 보여 준다")
    ap.add_argument("--selfcheck", action="store_true", help="가짜 서버로 러너를 점검한다")
    ap.add_argument("--fake-aom", type=int, metavar="PORT", help="가짜 AOM을 띄운다")
    ap.add_argument("--auto", action="store_true", help="판정을 묻지 않고 끝까지 돌린다 (터미널이 아니면 늘 이렇게 돈다)")
    ap.add_argument("--text", action="store_true", help="녹음이 있어도 전사문 주입으로 돌린다")
    ap.add_argument("--speaker", action="store_true", help="녹음을 스피커로 틀어 실제 폰이 듣게 한다. AOM_ACCESS_TOKEN이 있어야 한다")
    ap.add_argument("--reset", action="store_true", help="받은 계정의 대화, 기억, 알람을 지우고 시작한다. AOM_ACCESS_TOKEN이 있어야 한다")
    ap.add_argument("--repeat", type=int, default=1, metavar="N", help="시나리오마다 N번 돌린다. N번 다 통과해야 통과다")
    ap.add_argument("--criterion", metavar="KEY", help="그 심사 기준의 시나리오를 모두 돌린다 (예: 5는 발표에 나오는 장면)")
    ap.add_argument("--local", action="store_true", help="배포된 서버 대신 local.py가 이 컴퓨터에 띄운 서버에 붙는다")
    ap.add_argument("--speed", type=float, default=1.0, help="배속. 실제 AOM에는 1만 쓴다")
    args = ap.parse_args()
    data = json.loads((HERE / "scenarios.json").read_text(encoding="utf-8"))
    if args.fake_aom:
        return asyncio.run(serve_fake(args.fake_aom))
    if args.selfcheck:
        return asyncio.run(selfcheck(data))
    picked = [i for c in data["criteria"] if c["key"] == args.criterion for i in c["scenarios"]]
    if args.criterion and not picked:
        sys.exit(f"모르는 심사 기준: {args.criterion}. --list로 본다.")
    ids = list(dict.fromkeys(args.ids + picked))
    if args.list or not ids:
        return show_list(data)
    by_id = {sc["id"]: sc for sc in data["scenarios"]}
    for i in ids:
        if i not in by_id:
            sys.exit(f"모르는 시나리오: {i}. --list로 본다.")
    cfg = config(args.local)
    mode = "speaker" if args.speaker else "text" if args.text else "audio"
    if args.speaker and not cfg["access_token"]:
        sys.exit("--speaker는 폰과 같은 계정으로 채팅을 읽어야 한다. README대로 AOM_ACCESS_TOKEN을 넣는다.")
    if args.reset and not cfg["access_token"]:
        sys.exit("--reset은 받은 계정을 지우는 것이다. 새 평가 유저는 늘 처음 상태라 필요 없다. AOM_ACCESS_TOKEN과 함께 쓴다.")
    cfg["reset"] = args.reset

    def read(prompt):
        try:
            return input(prompt)
        except EOFError:  # Ctrl-D는 빈 답으로 본다
            return ""

    ask = None if args.auto or not sys.stdin.isatty() else (lambda prompt: asyncio.to_thread(read, prompt))

    async def go():
        return [[await play(by_id[i], data, cfg, ask, args.speed, mode) for _ in range(args.repeat)] for i in ids]

    runs = asyncio.run(go())
    good = [sum(not (t["실패"] or t["오류"]) for t in ts) for ts in runs]
    if args.repeat > 1:
        print()
        for i, n in zip(ids, good):
            print(f"{i}: {args.repeat}번 중 {n}번 통과")
    passed = sum(n == args.repeat for n in good)
    print(f"\n시나리오 {len(ids)}개 중 {passed}개 통과")
    if passed < len(ids):  # 테스트로 쓸 수 있게, 실패나 오류가 있으면 종료 코드 1
        sys.exit(1)


if __name__ == "__main__":
    main()
