"""多 Agent 大腦後端（架構指南第 3 節落地）。

跑法：
  .venv/bin/uvicorn main:app --port 8123     # 在 backend/ 目錄下
  API key 放 backend/.env（ANTHROPIC_API_KEY=...；沒有的話 agent 隨機走動）

流程：
  Unity 連上 /ws → 送握手 {"type":"waypoints","agents":[...],"list":[...]}
  → 每個 agent 一個生活迴圈：純投影模式（OFFICE_MODE=projection）零成本 idle；
    否則是生活模擬——照 Haiku 排的行程走、遇到同事聊幾句、累積夠了反思（見 life_loop）
  → 真的工作事件（/office/event）一律蓋過生活

手動介入照舊：
  curl -X POST localhost:8123/cmd -d '{"agent_id":"p17","action":"move_to","target":"cooler_1"}'
"""
import asyncio
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import hmac
import secrets
import uuid
import time
from collections import deque
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import anthropic
import httpx
import yaml
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()  # 讀 backend/.env（ANTHROPIC_API_KEY=...），已 gitignore。要在 import agent 之前：OFFICE_LIFE_MODEL 在那裡載入時就讀

from agent import Agent, CliBrain, CliLifeError, LIFE_MODEL  # noqa: E402

app = FastAPI()

# ── 只接本機（稽核 High #4）────────────────────────────────────────────────
# 橋沒有登入，所以「誰打得進來」只能靠來源擋。兩條：
#   Host 必須是本機——擋 DNS rebinding（惡意網域解析成 127.0.0.1 之後，瀏覽器送的 Host 還是那個網域）。
#   有 Origin 就必須是本機【同一個 port】——擋任何網站的跨站請求與 /ws 連線。瀏覽器發 POST／WS 一定帶
#   Origin，所以 archive 這種不帶 body 的 simple request 也在這裡擋掉，不必每條路由各自設防。
# 不帶 Origin 的是非瀏覽器用戶端（Unity 編輯器、hook、cogito、claw-cli、curl），照常放行。
# 比的是「本機 + 同 port」而不是字串相等：WebGL 寫死連 localhost:8123，外殼卻可能從 127.0.0.1 打開。
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"} | {
    h.strip() for h in os.environ.get("OFFICE_ALLOWED_HOSTS", "").split(",") if h.strip()}
_DEFAULT_PORT = {"http": 80, "ws": 80, "https": 443, "wss": 443}


def local_request_error(headers: dict[str, str]) -> str | None:
    """不是本機來的就回拒絕原因；None＝放行。"""
    try:
        h = urlsplit("//" + headers.get("host", ""))
        host, port = h.hostname or "", h.port or 80
        if host not in LOCAL_HOSTS:
            return f"Host {host or '（空）'} 不是本機"
        origin = headers.get("origin")
        if origin is None:
            return None
        o = urlsplit(origin)
        if (o.hostname or "") not in LOCAL_HOSTS or (o.port or _DEFAULT_PORT.get(o.scheme)) != port:
            return f"Origin {origin} 不是本機同一個 port"
    except ValueError:   # port 不是數字之類的畸形標頭
        return "Host／Origin 標頭不合法"
    return None


# ── token（稽核 High #4 後半）─────────────────────────────────────────────────
# Host／Origin 擋得住瀏覽器，擋不住【打得到 127.0.0.1、卻讀不到你檔案】的東西：同一台機器的其他 OS 使用者、
# 被騙去發請求的本機服務（SSRF）、容器。這些都送不出 token。員工（#2）本來就連不到本機、也讀不到 token 檔。
#
# token 存在 ~/.pixel-office/token（0600，第一次啟動產生，重啟不變，網址才不會每次換）；OFFICE_TOKEN 可以蓋掉。
# 誰怎麼帶：
#   外殼：開一次「/shell/#t=<token>」換一個 HttpOnly、SameSite=Strict 的 cookie——之後圖片、檔案預覽、SSE 都自動帶，
#         不必改外殼裡幾十個網址。
#   hook、cogito、claw-cli：X-Office-Token 標頭（讀同一個檔或環境變數）。
# 不用 token 的：靜態檔、/ws（Unity；瀏覽器已經被 Origin 擋）、GET /office/report（Unity 的報告卡）——Unity 不必改、不必重建。
TOKEN_FILE = Path(os.environ.get("OFFICE_TOKEN_FILE") or Path.home() / ".pixel-office" / "token")
TOKEN_COOKIE = "office_token"


def load_office_token() -> str:
    if t := os.environ.get("OFFICE_TOKEN", "").strip():
        return t
    try:
        if t := TOKEN_FILE.read_text(encoding="utf-8").strip():
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(32)
    TOKEN_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(t + "\n")
    return t


OFFICE_TOKEN = load_office_token()


def token_exempt(method: str, path: str) -> bool:
    return (path.startswith(("/shell", "/unity", "/avatars")) or path in ("/favicon.ico", "/office/login")
            or (method == "GET" and path.startswith("/office/report/")))


def token_ok(headers: dict[str, str]) -> bool:
    got = headers.get("x-office-token", "")
    if not got:
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == TOKEN_COOKIE:
                got = v
                break
    return bool(got) and hmac.compare_digest(got.encode(), OFFICE_TOKEN.encode())


class LocalOnly:
    """純 ASGI：@app.middleware("http") 管不到 WebSocket，/ws 也得一起擋。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            why = local_request_error({k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]})
            if why:
                print(f"⛔ 擋下非本機請求 {scope['path']}：{why}")
                if scope["type"] == "websocket":
                    await receive()                                   # websocket.connect
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = json.dumps({"ok": False, "error": why}, ensure_ascii=False).encode()
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json; charset=utf-8")]})
                await send({"type": "http.response.body", "body": body})
                return
            if scope["type"] == "http" and not token_exempt(scope["method"], scope["path"]) and \
                    not token_ok({k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}):
                body = json.dumps({"ok": False, "login": True, "error": "需要辦公室 token：用後端啟動時印出的網址"
                                   "（…/shell/#t=…）開外殼；程式請帶 X-Office-Token（~/.pixel-office/token）"},
                                  ensure_ascii=False).encode()
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json; charset=utf-8")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


@app.post("/office/login")
async def office_login(request: Request):
    """外殼拿 token 換 cookie。token 放在標頭送，不放網址（網址會進瀏覽器紀錄與伺服器 log）。"""
    if not token_ok({"x-office-token": request.headers.get("x-office-token", "")}):
        return JSONResponse({"ok": False, "error": "token 不對"}, status_code=401)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(TOKEN_COOKIE, OFFICE_TOKEN, max_age=365 * 86400, httponly=True, samesite="strict", path="/")
    return resp


app.add_middleware(LocalOnly)
# 多觀眾：桌面 Unity 與任意數量的 WebGL 分頁可同時連線，指令廣播給全部。
# （單一連線槽會讓分頁互相頂掉——新分頁搶走連線、關掉任一個就整條畫面鏈路歸零。）
viewers: set[WebSocket] = set()
events: list[dict] = []
agents: dict[str, Agent] = {}

# ── 看板：一張沒有 NPC 的名冊卡。
# kanban 是「模式」不是「人」——同一個任務交給整個團隊，而不是某一個人。放進 agents 是為了讓
# 任務卡、工作串、歷史分組、檔案預覽【整套沿用】（那些全部只認 aid 字串）；代價是要在兩個地方
# 把它擋掉：生活迴圈（它沒有身體）與投影走位（它沒有工位）。擋在共用函式而不是每個呼叫點——
# 新增的投影動作漏擋就會露餡，擋在源頭才不用靠紀律。
# 對應的 cogito 會話是 office:kanban，記憶與 .claw/agents/ 都落在它自己的目錄（共同記憶）。
KANBAN = "kanban"


def npcs() -> dict[str, Agent]:
    """真的有身體的那些。生活迴圈、同事名單、頻道自動指派都只看這個。"""
    return {aid: a for aid, a in agents.items() if aid != KANBAN}
arrived: dict[str, asyncio.Event] = {}
unity_ids: list[str] = []   # Unity 握手回報的角色（場景裡預烘的那 8 個）
loops: list[asyncio.Task] = []
waypoint_list: list[str] = []
occupied: dict[str, str] = {}   # agent_id -> 佔用的 waypoint（防兩人擠同一點）
busy: set[str] = set()          # 對話/工作中的 agent（主迴圈掛起）
# 派出去、還沒開卡的人（CLI／Codex 要等行程起來才送 start，那之前 busy 還沒標上）。守門要一起看：
# 2026-11-08 小安的兩條班表一起補跑，第二件在這段空檔穿過「人在忙」的檢查，同一個人同時跑兩個行程，
# 事件與收工全落到後開的那張，先開的那張永遠停在「進行中」——任務板說在做、頭像說閒著。
starting: dict[str, asyncio.Task] = {}   # aid -> 占位的那一件（只放自己的，不誤放下一件）
watchdog: asyncio.Task | None = None  # 工作失聯巡查（start_agents 時啟動）
canvas_stale = False  # 送了指令卻沒人回報：WebGL 分頁被瀏覽器凍結（WS 還開著，畫面已死）
projection_offline = False  # 走位送不出去（沒有畫面在線）——只在狀態轉換時印，不刷屏
# 子 agent 被徵用的時間（npc -> monotonic）。釋放事件掉了就沒人放他，於是那個 NPC 永遠
# 卡在 busy、永遠不回座位——sweep_work 靠這張表兜底。主 agent 的失聯有 work_last 管，
# 但那條只在【主 agent 自己】沒事件時觸發：主 agent 還活著、只有子 agent 的釋放掉了的
# 情況，以前完全沒有人收拾。
sub_since: dict[str, float] = {}

client = anthropic.AsyncAnthropic() if os.environ.get("ANTHROPIC_API_KEY") else None
if client is None:
    print("⚠ 未設定 ANTHROPIC_API_KEY——agent 將隨機走動（合約測試模式）")

# 純投影模式（OFFICE_MODE=projection）：生活大腦（Claude 決策/對話）停用，NPC 平時
# 零成本 idle（偶爾隨機走動），只有 /office/event 的真工作事件驅動行為。
# 生活模擬代碼保留不刪——平台方向完全確定後再清場（概念筆記 §九 決策方向反轉）。
PROJECTION = os.environ.get("OFFICE_MODE") == "projection"

IDLE_INTERVAL = (45.0, 120.0)    # 純投影模式的 idle 走動間隔（點綴用，別太熱鬧）
IDLE_SLEEP = 600.0               # 這麼久沒接到工作＝回工位趴著（「這位沒事做」要看得出來）
BUBBLE_WAIT = 2.8                # 每句話的展示間隔（等泡泡讀完）
BUBBLE_GAP = 2.2                 # 投影泡泡最小展示間隔（工具連發時後浪蓋前浪）
STOP_ECHO = "office 送來的 /stop"   # cogito 的中止紀錄開頭＝平台名（NewCore("office")）＋固定字樣
RESUME_WINDOW = 120.0            # 按「接著做」之後這麼久內開工的那張，才接到舊卡後面
WORK_TIMEOUT = 300.0             # 上工中這麼久沒事件＝claw-cli 掛了（done 是 fire-and-forget 會丟）
STUCK_AFTER = 60.0               # 上工中這麼久【只有 think/turn】沒有任何工具事件＝卡住了，去接杯水
SUB_TIMEOUT = 420.0              # 子 agent 被徵用這麼久還沒收到釋放事件＝那則事件掉了，強制放人
WATCH_TICK = 30.0                # watchdog 巡查間隔


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    viewers.add(ws)
    print(f"✓ Unity 已連線（畫面 {len(viewers)} 個）")
    notify("roster")
    try:
        while True:
            evt = json.loads(await ws.receive_text())
            events.append(evt)
            await handle_event(evt)
    except WebSocketDisconnect:
        viewers.discard(ws)
        print(f"✗ Unity 斷線（剩 {len(viewers)} 個畫面）")
        if not viewers:  # 最後一個畫面走了才收生活迴圈
            stop_agents()
        notify("roster")


async def handle_event(evt: dict) -> None:
    global canvas_stale
    if canvas_stale:  # 有回音＝畫面活著
        canvas_stale = False
        notify("roster")
    kind = evt.get("type")
    if kind == "waypoints":
        # 新畫面上線＝它什麼都不知道。清掉「送過了」的記憶，讓 sweep 把徽章重掛上去，
        # 否則重整分頁之後所有徽章都不見（去重會擋住重送）。
        emote_now.clear()
        start_agents(evt.get("agents", []), evt.get("list", []))
        await sync_visibility()   # 沒啟用的工位：角色藏起來
    elif kind == "arrived":
        aid = evt.get("agent_id", "")
        if aid in agents:
            agents[aid].location = evt.get("at", "?")   # 不記進記憶：「到了 chair_6」沒有資訊量，只會把記憶流塞滿
            arrived[aid].set()
    else:
        print("事件:", evt)


# ── 團隊：工位是固定的，坐誰是設定的（docs/team-setup.md）──────────────────────────
# 工位（backend/slots.yaml，進 git）＝Unity 場景裡預烘的 8 個角色：外觀、座位、站位、坐姿都綁在工位上。
# 團隊（backend/team/，不進 git）＝使用者設定的人：每個啟用的工位一份 <工位>.yaml＋<工位>.md。
# 範本（backend/templates/<key>/）＝精靈裡可選的起點。系統檔（看板、共通守則、Codex 對照）留在 personas/。
BACKEND = Path(__file__).parent
PERSONA_DIR = BACKEND / "personas"
TEMPLATES_DIR = BACKEND / "templates"
SLOTS_FILE = BACKEND / "slots.yaml"
TEAM_DIR = Path(os.environ.get("OFFICE_TEAM_DIR") or BACKEND / "team")
SLOTS: dict[str, dict] = {}   # 工位 id -> {label, desk, side, sit, gift, fixed, pool}，照 slots.yaml 的順序


def load_slots() -> None:
    SLOTS.clear()
    for s in (yaml.safe_load(SLOTS_FILE.read_text(encoding="utf-8")) or {}).get("slots", []):
        SLOTS[str(s["id"])] = s


def persona_md(aid: str) -> Path:
    return (PERSONA_DIR if aid == KANBAN else TEAM_DIR) / f"{aid}.md"


def persona_body(aid: str) -> str:
    """人設本文。看板的成員表與名字清單是【依現在的名冊】填的——以前寫死 7 個名字，換了團隊主持人就派給不存在的人。"""
    f = persona_md(aid)
    body = f.read_text(encoding="utf-8") if f.exists() else ""
    if aid != KANBAN:
        return body
    members = [a for aid2, a in npcs().items() if in_pool(aid2)]
    table = "\n".join(f"| `{a.name}` | `{a.persona.get('slug', '')}` | {a.persona.get('role', '')} | {a.persona.get('ask', '')} |"
                      for a in members) or "| （目前沒有可協作的成員） | | | |"
    m1 = members[0].name if members else "成員甲"
    m2 = members[1].name if len(members) > 1 else m1
    return (body.replace("{{team_table}}", table).replace("{{team_names}}", "／".join(a.name for a in members) or "目前沒有成員")
                .replace("{{member_1}}", m1).replace("{{member_2}}", m2))


def load_roster() -> None:
    """名冊啟動即載（脫鉤 Unity）：Web 外殼/Slack 派工不需要 Unity 在線；Unity 只是渲染面。
    團隊設定存檔後也走這裡重載——所以是【就地】更新 agents，不是整個換掉（別處拿著同一個 dict）。"""
    load_slots()
    # 名冊照 id 排（跟以前讀 p*.yaml 的順序一樣）：頻道自動指派「第一個閒著的人」靠這個順序，工位順序只給精靈排版用
    wanted = sorted(sid for sid in SLOTS if (TEAM_DIR / f"{sid}.yaml").exists())
    for aid in [a for a in agents if a not in wanted]:
        agents.pop(aid)
        arrived.pop(aid, None)
    for aid in wanted:
        old, agents[aid] = agents.get(aid), Agent(aid, TEAM_DIR)
        # 生活的心智從哪接：狀態檔讀進來的（life_saved）優先，其次是記憶體裡同一個人的（團隊設定存檔後重載）。
        # 順序不能反：啟動時名冊會載【兩次】（模組中段一次、load_state 之後一次），第一次建出來的是空的——
        # 以前先看記憶體那份，於是拿空的蓋掉存檔，每重啟一次生活記憶就全沒了（2026-09-29 實際踩到）。
        # 換了人（名字不同）就從頭認識大家；舊存檔沒記名字的照收。
        saved = life_saved.pop(aid, None)
        if isinstance(saved, dict) and saved.get("name", agents[aid].name) == agents[aid].name:
            agents[aid].load_life(saved)
        elif old is not None and old.name == agents[aid].name:
            agents[aid].load_life(old.life_state())
        arrived.setdefault(aid, asyncio.Event())
        # 閒置計時從【現在】起算：預設 0.0 的話，「從沒接過任務」會被算成「閒了很久」，
        # 於是一開機全員直接回工位趴著，再也不會走動（實測到的）。
        last_work.setdefault(aid, time.monotonic())
    # 從工位與人設推導的對照表（以前寫死在各處，綁 p17、p01 這些 id）
    for d in (WORK_DESK, DESK_SIDE, SIT_AT, GIFT_TOWARD, SUB_NPC):
        d.clear()
    READONLY_ROLES.clear()
    for aid in wanted:
        slot, p = SLOTS[aid], agents[aid].persona
        for d, key in ((WORK_DESK, "desk"), (DESK_SIDE, "side"), (SIT_AT, "sit"), (GIFT_TOWARD, "gift")):
            if slot.get(key):
                d[aid] = slot[key]
        if p.get("readonly"):
            READONLY_ROLES.add(aid)
        for r in p.get("sub_roles") or []:
            SUB_NPC.setdefault(str(r), aid)
    if wanted:
        print(f"名冊載入 {len(wanted)} 位員工：{'、'.join(agents[a].name for a in wanted)}")
    else:
        print(f"ℹ 還沒設定團隊（{TEAM_DIR} 沒有成員）——開外殼走團隊設定精靈")
    # 看板放在名冊【之後】才加：上面那行的人數才不會把它算成員工。
    agents.pop(KANBAN, None)
    agents[KANBAN] = Agent(KANBAN, PERSONA_DIR)


def start_agents(agent_ids: list[str], waypoints: list[str]) -> None:
    """Unity 握手：記 waypoint、開生活迴圈。名冊以 personas 為準（agent_ids 僅供對帳）。
    第二個畫面連進來時（同一組 waypoint）不重啟迴圈——多分頁只是多觀眾，世界只有一個。"""
    global waypoint_list
    if loops and waypoints == waypoint_list:
        print(f"（第 {len(viewers)} 個畫面加入，沿用進行中的世界）")
        return
    stop_agents()
    waypoint_list = waypoints
    unity_ids[:] = agent_ids
    present = set(agent_ids) or set(npcs())   # 舊版畫面沒回報名單就當全員都在
    in_world.clear()
    for aid, a in npcs().items():   # 看板沒有身體，不進生活迴圈也不算同事
        if aid not in present:   # 名冊有、畫面沒有的人：不開迴圈——他的每個 move_to 都會等到逾時、還把畫面誤判成凍結
            continue
        in_world.add(aid)
        loops.append(asyncio.create_task(agent_loop(a, [])))
    global watchdog
    if watchdog is None or watchdog.done():
        watchdog = asyncio.create_task(work_watchdog())
    if PROJECTION:
        mode = "純投影（生活大腦停用，idle 走動）"
    else:
        eng = life_engine()
        hrs = f"，{LIFE_HOURS} 點才叫模型" if LIFE_HOURS else ""
        if LIFE_HOURS and not re.fullmatch(r"([01]?\d|2[0-4])-([01]?\d|2[0-4])", LIFE_HOURS):
            print(f"⚠ OFFICE_LIFE_HOURS={LIFE_HOURS!r} 看不懂（要寫成 9-19 這樣）——當作整天")
            hrs = ""
        mode = (f"生活模擬（Claude Code 訂閱・{LIFE_MODEL}，每天上限 API 等值 ${LIFE_BUDGET:g}{hrs}）" if eng == "cli"
                else f"生活模擬（API・{LIFE_MODEL}，每天上限 ${LIFE_BUDGET:g}{hrs}）" if eng == "api"
                else "生活模擬（沒有 Claude Code 也沒有 API key：照規則排行程、不聊天）")
    print(f"啟動 {len(agents)} 個 agent（{mode}），{len(waypoints)} 個互動點")


def stop_agents() -> None:
    """Unity 斷線：收渲染面的東西；工作狀態（busy/work_last/委派/黏性指派）比連線長壽。"""
    for t in loops:
        t.cancel()
    for t in pacers.values():
        t.cancel()
    loops.clear()
    occupied.clear()
    in_world.clear()
    life_chatting.clear()
    life_cur.clear()   # 重新連上時每個人重新走到自己這一段的位子
    bubble_q.clear()
    pacers.clear()
    # sub_active 的值是【list】（同名子 agent 可並行），set() 直接包會 TypeError:
    # unhashable type: 'list'——於是「有子 agent 在跑時觀眾重連」會讓整個握手炸掉，
    # 世界停在半死狀態。攤平才對。
    keep = set(work_last) | {npc for q in sub_active.values() for npc in q}
    busy.intersection_update(keep)  # 只清生活對話的 busy，工作中的不動
    notify("roster")


def find_by_name(name: str | None) -> Agent | None:
    if not name:
        return None
    for a in agents.values():
        if a.name == name:
            return a
    return None


async def send_cmd(cmd: dict) -> bool:
    """廣播給所有畫面；送不出去的當場移除（半開連線不會拖住其他觀眾）。

    走位／說話／換姿勢之前先把人叫醒：會動、會講話就不是睡著。擋在這個出口而不是各個喚醒點，
    因為叫醒的理由太多（派工、同事搭話、交付舉信封、寫記憶撿東西），先前只有 office 事件那條
    記得清 sleeping，而且清了也沒同步徽章——於是頭上掛著 zZ 照樣到處走、照樣回話（實際回報）。"""
    if not viewers:
        return False
    if cmd.get("agent_id") in sleeping and (cmd.get("action") in ("move_to", "say")
                                            or (cmd.get("action") == "use" and cmd.get("target") != "sleep")):
        await wake(str(cmd["agent_id"]))
    payload = json.dumps(cmd, ensure_ascii=False)
    dead = []
    for ws in list(viewers):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        viewers.discard(ws)
    return bool(viewers)


async def walk(a: Agent, target: str) -> bool:
    """走過去、等到點（30 秒沒回報＝畫面多半凍結了）。佔位記在 occupied，別人就不會擠過來。"""
    global canvas_stale
    occupied[a.id] = target
    arrived[a.id].clear()
    await send_cmd({"agent_id": a.id, "action": "move_to", "target": target})
    try:
        await asyncio.wait_for(arrived[a.id].wait(), timeout=30.0)
        return True
    except asyncio.TimeoutError:
        if not canvas_stale:  # 指令沒回音：畫面十之八九凍結了，讓外殼顯示出來
            canvas_stale = True
            print("⚠ 移動指令無回應——WebGL 分頁可能被凍結（重整該分頁）")
            notify("roster")
        return False


async def agent_loop(a: Agent, tools: list | None = None) -> None:
    """生活迴圈。生活模擬交給 life_loop；純投影模式（OFFICE_MODE=projection）在這裡：
    零成本 idle——偶爾走動，太久沒接到工作就回工位趴著，崗位固定的人留在崗位上。"""
    if not PROJECTION:
        return await life_loop(a)
    await asyncio.sleep(random.uniform(1.0, 6.0))  # 錯開起步
    while viewers:
        while a.id in busy:  # 上工中掛起
            await asyncio.sleep(1.0)
        going_to_sleep = False
        if a.id in sleeping:
            actions = []   # 已經趴著了：安靜等下一輪（有事件會把他叫醒）
        elif time.monotonic() - last_work.get(a.id, 0.0) > IDLE_SLEEP:
            # 太久沒接到工作：回自己工位趴著。這是狀態投影不是裝飾——
            # 「閒晃」與「沒事做」在畫面上長得一樣，久了看板就失去訊息量。
            desk = WORK_DESK.get(a.id)
            actions = [{"action": "move_to", "target": desk}, {"action": "use", "target": "sleep"}] \
                if desk else [{"action": "use", "target": "sleep"}]
            going_to_sleep = True   # 趴下【之後】才算睡著（見迴圈尾）
        elif stays_put(a.id):   # 崗位固定：不走位，偶爾接個電話點綴，其餘時間就是在櫃檯辦公
            actions = [{"action": "use", "target": random.choice([SIT_AT.get(a.id, "face_down")] * 3 + ["phone"])}]
        else:  # 零成本 idle：不打 API，偶爾走動點綴
            actions = [{"action": "move_to", "target": random.choice(waypoint_list)}] if waypoint_list else []

        for act in actions:
            if not viewers:
                return
            if a.id in busy:  # 剛被派工，放棄剩餘動作
                going_to_sleep = False
                break
            if act["action"] == "use":
                await pose(a.id, act["target"])
                continue
            # 佔位守衛：目的地被同事佔用就換空位
            taken = {t for aid, t in occupied.items() if aid != a.id}
            target = act["target"]
            if target in taken:
                free = [w for w in waypoint_list if w not in taken]
                if not free:
                    continue
                target = random.choice(free)
            await walk(a, target)

        if going_to_sleep:
            # 人真的趴到位子上了才掛 zZ。先掛的話，去工位那段路就是「掛著 zZ 在走」——
            # 而且走位指令會被上面的叫醒守衛當成醒著，zZ 反而掛不上去。
            sleeping.add(a.id)
            await sync_emote(a.id)

        await asyncio.sleep(random.uniform(*IDLE_INTERVAL))


# ── 生活模擬（OFFICE_MODE 不是 projection）──────────────────────────────────────
# 照 Generative Agents 的骨架：每人有行程、記憶流、人際關係，會反思。為了成本改寫成（agent.py 的三種呼叫）：
#   排行程——每人每三小時一次；照表走位不花錢
#   閒聊——兩人碰到時整段對話一次寫完（不是一句一呼叫）
#   反思——累積的重要度夠了才做
# 真的工作永遠蓋過生活：被派工的人（busy）立刻停下，話說到一半也散。
# 生活是生活、工作是工作：閒聊只准提記憶裡真的做過的工作（LIFE_RULES），人物動作不是工作的證據。
LIFE_BUDGET = float(os.environ.get("OFFICE_LIFE_BUDGET_USD") or 1.0)   # 每天最多花幾美元；到了就改走規則排的行程、不聊天
# 只在這段時間呼叫模型（排行程、閒聊、反思），例 9-19；跨午夜寫 22-6；空＝整天。時段外大家照規則排的行程待在辦公室。
# 走 CLI 時花的是訂閱額度（跟你自己的 Claude Code、員工共用）——畫面開整晚也不該半夜把它燒掉（2026-09-29 早上 10 點前就用完 $1）
LIFE_HOURS = os.environ.get("OFFICE_LIFE_HOURS", "").strip()
LIFE_TICK = 30.0     # 同一段行程裡多久看一次（有沒有被派工、這段結束了沒）
CHAT_GAP = 240.0     # 全辦公室兩段閒聊至少隔幾秒（熱鬧與成本的平衡：CLI 一段約 $0.013 API 等值，一小時最多 15 段）
PAIR_GAP = 1200.0    # 同一對人多久才再聊（別一直黏著同一個人）
CHAT_IDLE = 600.0    # 辦公室這麼久沒人聊天，就有人起身去找同事聊兩句（一開機也是：先有人打招呼）
CHAT_CHANCE = 0.35   # 在茶水間這類地方遇到有空的同事，聊起來的機率
REFLECT_AT = 40      # 累積多少重要度就反思一次（聊天 5、工作 6、瑣事 1）
OWN_DESK = "自己的座位"
# 行程上的地點（講給模型聽的名字）→ 站得過去的點（RoomBuilder 的 waypoint；畫面上沒有的自動不列）
PLACES = {"飲水機": ["cooler_1", "cooler_2"], "販賣機": ["vending_1"], "印表機": ["printer_1"],
          "大廳沙發": ["lobby_1", "lobby_2"], "會議室": ["meet_a1", "meet_b1", "meet_a2", "meet_b2", "meet_a3", "meet_b3"],
          "白板": ["board_1"], "大門口": ["entrance"]}
SOCIAL = {"飲水機", "販賣機", "大廳沙發"}   # 在這些地方遇到人會聊起來
RECEPTION_FRONT = "reception_1"   # 櫃檯前（訪客站的那格）：櫃檯的人走不出來，找她聊的人站這裡
CHAT_SEATS = [("lobby_1", "lobby_2"), ("meet_a1", "meet_b1"), ("meet_a2", "meet_b2"), ("meet_a3", "meet_b3")]   # 面對面的兩個位子
LIFE_POSE = {"看書": "book", "講電話": "phone", "打盹": "sleep"}
life_spend = {"day": "", "usd": 0.0}   # 今天花了多少（隨 state 持久化）
life_saved: dict[str, dict] = {}        # 狀態檔讀進來、還沒交給 Agent 的心智（load_state 比 load_roster 早跑）
life_chatting: set[str] = set()         # 正在閒聊的人。不用 busy：busy 是工作的，聊完 discard 會把工作一起清掉
life_quiet: set[str] = set()            # 被拉去聊天的人：回去接著做自己那段時不再重記、不再開口
life_cur: dict[str, tuple] = {}         # aid -> 正在做的那一段（行程開始時間, 第幾段）
life_log: deque = deque(maxlen=30)      # 最近的閒聊（外殼的生活頁看）
in_world: set[str] = set()              # 畫面上真的有身體、有生活迴圈的人
last_chat = {"at": -1e9}
pair_chat: dict[frozenset, float] = {}
life_sem = asyncio.Semaphore(2)         # 同時最多兩個生活呼叫：一開機八個人一起排行程，別一次衝出去
life_pause = {"until": 0.0, "warned": False}


LIFE_ENGINE = os.environ.get("OFFICE_LIFE_ENGINE", "").strip().lower()   # cli（訂閱，預設）／api（API key）
LIFE_CWD = Path(tempfile.gettempdir()) / "pixel-office-life"   # CLI 的工作目錄：空的，免得它往上撿到 CLAUDE.md


def life_engine() -> str:
    """生活模擬叫模型走哪條路：預設 Claude Code CLI（訂閱額度，跟員工同一個 office profile 的登入）；
    OFFICE_LIFE_ENGINE=api 或找不到 CLI 才用 ANTHROPIC_API_KEY。兩條都沒有＝""（規則排的行程、不聊天）。"""
    if PROJECTION:
        return ""
    if LIFE_ENGINE != "api" and cli_available():
        return "cli"
    return "api" if client is not None else ""


def life_on() -> bool:
    return bool(life_engine())


def life_brain():
    if life_engine() == "cli":
        LIFE_CWD.mkdir(exist_ok=True)
        return CliBrain(CLI_CMD, agent_env(), str(LIFE_CWD))   # agent_env：白名單，ANTHROPIC_* 不帶——帶了 CLI 會改走 API 計費
    return client


def life_hours_ok(now: time.struct_time | None = None) -> bool:
    """現在是不是「過生活」的時段（OFFICE_LIFE_HOURS）。沒設或寫錯＝整天（寫錯啟動時會講）。"""
    try:
        a, b = (int(x) for x in LIFE_HOURS.split("-", 1))
    except ValueError:
        return True
    h = (now or time.localtime()).tm_hour
    return a <= h < b if a <= b else (h >= a or h < b)


def life_budget_left() -> bool:
    today = time.strftime("%Y-%m-%d")
    if life_spend["day"] != today:
        life_spend.update(day=today, usd=0.0)
        life_pause["warned"] = False
    return life_spend["usd"] < LIFE_BUDGET


async def life_call(fn):
    """生活模擬的每一次模型呼叫都走這裡：沒 key、今天預算用完、剛出錯在冷卻中就不叫——回 None，
    呼叫端退回不花錢的做法（規則排的行程、不聊天）。SDK 本身已重試過 429／5xx／連線錯誤兩次，到這裡的都是持續性的。"""
    global _dirty
    if not life_on() or not life_budget_left() or not life_hours_ok() or time.monotonic() < life_pause["until"]:
        return None
    async with life_sem:
        try:
            res, cost = await fn()
        except anthropic.RateLimitError:
            life_pause["until"] = time.monotonic() + 120
            print("⚠ 生活模擬被限流，兩分鐘後再試（這段時間走規則排的行程）")
            return None
        except anthropic.APIStatusError as e:   # 400／401／403（額度不足、key 不對、模型名錯）：改了設定才會好
            life_pause["until"] = time.monotonic() + 600
            print(f"⚠ 生活模擬呼叫被拒（{e.status_code}：{str(e.message)[:120]}）——十分鐘內不再叫")
            return None
        except anthropic.APIConnectionError:
            life_pause["until"] = time.monotonic() + 60
            print("⚠ 生活模擬連不上 API，一分鐘後再試")
            return None
        except CliLifeError as e:
            # 訂閱額度用完（「usage limit」）要等好幾個小時才重置：停久一點，別每分鐘去撞一次
            life_spend["usd"] += e.cost
            life_pause["until"] = time.monotonic() + (1800 if "limit" in str(e).lower() else 300)
            print(f"⚠ 生活模擬的 CLI 呼叫失敗（{str(e)[:150]}）——先暫停，這段時間走規則排的行程")
            return None
    life_spend["usd"] += cost
    _dirty = True
    if not life_budget_left() and not life_pause["warned"]:
        life_pause["warned"] = True
        print(f"ℹ 生活模擬今天花到 ${life_spend['usd']:.3f}（上限 ${LIFE_BUDGET}）——今天剩下的時間走規則排的行程、不聊天")
    return res


def life_places(aid: str) -> list[str]:
    if stays_put(aid):
        return [OWN_DESK]   # 崗位固定的人（櫃檯）：生活也在崗位上，同事會過來找他
    return [OWN_DESK] + [k for k, pts in PLACES.items() if any(p in waypoint_list for p in pts)]


def life_spot(aid: str, place: str) -> str | None:
    if place == OWN_DESK:
        return WORK_DESK.get(aid)
    taken = {t for x, t in occupied.items() if x != aid}
    return next((p for p in PLACES.get(place, []) if p in waypoint_list and p not in taken), None)


def fallback_plan(aid: str) -> list[dict]:
    """不花錢的行程（沒 key、今天預算用完、模型回的不能用）：大多在座位，偶爾去走走。"""
    places, out = life_places(aid), []
    for _ in range(4):
        out.append({"minutes": random.randint(15, 40), "place": OWN_DESK, "activity": "在座位上", "pose": "", "with": "", "say": ""})
        if len(places) > 1:
            out.append({"minutes": random.randint(5, 10), "place": random.choice(places[1:]), "activity": "走走",
                        "pose": "", "with": "", "say": ""})
    return out


def life_now() -> str:
    return time.strftime("%H:%M") + f"（週{'一二三四五六日'[time.localtime().tm_wday]}）"


def life_step(a: Agent) -> tuple[int, dict, float] | None:
    """行程上現在這一段：(第幾段, 那一段, 結束的 epoch)。行程走完了（或還沒排）回 None。"""
    t = float(a.plan.get("at") or 0.0)
    for i, s in enumerate(a.plan.get("steps") or []):
        end = t + s["minutes"] * 60
        if t <= time.time() < end:
            return i, s, end
        t = end
    return None


async def life_replan(a: Agent) -> None:
    mates = {o.name: (a.relations.get(oid) or {}).get("note") or o.role
             for oid, o in npcs().items() if oid != a.id and oid in in_world}
    places = life_places(a.id)
    steps = await life_call(lambda: a.make_plan(life_brain(), life_now(), places, mates))
    a.plan = {"at": time.time(), "steps": steps or fallback_plan(a.id), "llm": bool(steps)}
    notify("life", a.id)


def chat_free(a: Agent, b: Agent) -> bool:
    """這兩個人現在能不能聊：都在畫面上、都沒在工作或聊天、全辦公室與這一對的冷卻都過了、還叫得動模型。"""
    now = time.monotonic()
    return (b.id in in_world and a.id != b.id and not {a.id, b.id} & (busy | life_chatting)
            and now - last_chat["at"] >= CHAT_GAP and now - pair_chat.get(frozenset((a.id, b.id)), -1e9) >= PAIR_GAP
            and life_on() and life_budget_left() and life_hours_ok() and now >= life_pause["until"])


async def life_chat(a: Agent, b: Agent, place: str) -> bool:
    """a 找 b 聊：有人在櫃檯（走不出來）→ 另一個人走到櫃檯前；b 坐在自己位子上 → a 走到他桌邊；
    不然找一組面對面的空位兩人一起過去。整段對話一次寫完、輪流冒泡。"""
    if not chat_free(a, b):
        return False
    now = time.monotonic()
    last_chat["at"] = now
    pair_chat[frozenset((a.id, b.id))] = now
    life_chatting.update((a.id, b.id))
    try:
        taken = {t for x, t in occupied.items() if x not in (a.id, b.id)}
        side = DESK_SIDE.get(b.id)
        if stays_put(a.id) or stays_put(b.id):
            guest = b if stays_put(a.id) else a
            if stays_put(guest.id) or RECEPTION_FRONT not in waypoint_list or RECEPTION_FRONT in taken:
                return False   # 兩個都走不出來、或櫃檯前有人：這次不聊
            place = "櫃檯前"
            await walk(guest, RECEPTION_FRONT)
        elif occupied.get(b.id) == WORK_DESK.get(b.id) and side and side not in taken:
            place = f"{b.name}的座位旁"
            await walk(a, side)
        elif seats := next((p for p in CHAT_SEATS if p[0] in waypoint_list and not set(p) & taken), None):
            await asyncio.gather(walk(a, seats[0]), walk(b, seats[1]))
        res = await life_call(lambda: a.chat(life_brain(), b, place, life_now()))
        if not res:
            return False
        said = []
        for ln in res["lines"]:
            if a.id in busy or b.id in busy:
                break   # 有人被派工：工作優先，話說到一半就散
            sp = a if ln["who"] == a.name else b
            await send_cmd({"agent_id": sp.id, "action": "say", "channel": "public", "text": ln["text"]})
            said.append(ln)
            await asyncio.sleep(BUBBLE_WAIT)
        if len(said) < len(res["lines"]):
            # 被工作打斷：後半段根本沒說出口，那份「各自記住什麼」是整段寫的——不能記成聊過了
            a.remember(f"和{b.name}聊到一半就散了", imp=2, kind="chat")
            b.remember(f"和{a.name}聊到一半就散了", imp=2, kind="chat")
        else:
            a.remember(f"和{b.name}聊天：{res['a_memory']}", imp=5, kind="chat")
            b.remember(f"和{a.name}聊天：{res['b_memory']}", imp=5, kind="chat")
            a.feel(b.id, res["closer"], res["a_memory"])
            b.feel(a.id, res["closer"], res["b_memory"])
        life_log.append({"at": time.strftime("%H:%M"), "a": a.id, "b": b.id, "place": place, "lines": said})
        print(f"💬 {a.name} ↔ {b.name}（{place}）：" + "／".join(f"{x['who']}：{x['text']}" for x in said))
        notify("life", a.id)
        return True
    finally:
        life_chatting.difference_update((a.id, b.id))
        life_cur.pop(b.id, None)   # 被拉來聊的人：回去接著做自己那一段
        life_quiet.add(b.id)


async def life_do(a: Agent, step: dict, quiet: bool = False) -> None:
    """開始行程上的一段：找人聊、或走過去擺姿勢、隨口說一句；在茶水間這類地方遇到有空的人可能聊起來。
    quiet＝被拉去聊天後回來接著做：只走回去，不重記、不再開口。"""
    if not quiet:
        a.remember(f"{step['activity']}（{step['place']}）", imp=1)
        mate = find_by_name(step.get("with") or None)
        if mate and await life_chat(a, mate, step["place"]):
            return
    spot = life_spot(a.id, step["place"])
    if spot and occupied.get(a.id) != spot:
        await walk(a, spot)
    if a.id in busy or a.id in life_chatting:
        return   # 路上被派工、或被同事拉去聊了
    if p := LIFE_POSE.get(step.get("pose") or ""):
        await pose(a.id, p)
    if quiet:
        return
    if step.get("say") and step["place"] != OWN_DESK:
        # 坐在座位上的自言自語不冒泡：實測 Haiku 在座位時段寫的多半像在工作（「Debug 到這點，得重構這段」
        # 「先看 log，有沒有掛的地方」），冒在畫面上會被當成真的在做事——規則寫了它也不太理。茶水間這類地方說的才是生活
        await send_cmd({"agent_id": a.id, "action": "say", "channel": "public", "text": step["say"]})
    if step["place"] in SOCIAL and random.random() < CHAT_CHANCE:
        near = [o for oid, o in npcs().items() if chat_free(a, o) and (s := life_step(o)) and s[1]["place"] in SOCIAL]
        if near:
            await life_chat(a, random.choice(near), step["place"])


async def life_ambient(a: Agent) -> bool:
    """辦公室太安靜（CHAT_IDLE 都沒人聊，一開機也算）：這個人起身去找一位有空的同事聊兩句，聊完回去做自己那段。
    不能只靠「兩個人剛好同時在茶水間」或行程排到找誰——八個人要等二、三十分鐘才碰得上一次，
    看畫面的人會以為生活模擬沒在動（實際回報）。每個人每一輪 25% 的機會，誰先搶到誰去；CHAT_GAP 仍然管著上限。"""
    if time.monotonic() - last_chat["at"] < CHAT_IDLE or random.random() >= 0.25:
        return False
    mates = [o for o in npcs().values() if chat_free(a, o)]
    if not mates or not await life_chat(a, random.choice(mates), "辦公室"):
        return False
    life_cur.pop(a.id, None)   # 走回自己這一段的位子
    life_quiet.add(a.id)
    return True


async def life_reflect(a: Agent) -> None:
    insights = await life_call(lambda: a.reflect(life_brain()))
    if insights is None:
        return   # 沒叫到模型（下班時間、預算用完、冷卻中）：累積的重要度留著，叫得到時再反思
    for x in insights:
        a.remember(f"心得：{x}", imp=8, kind="reflect")
    a.since_reflect = 0   # 心得本身不再算進下一輪


async def life_loop(a: Agent) -> None:
    await asyncio.sleep(random.uniform(1.0, 6.0))  # 錯開起步
    while viewers:
        while a.id in busy or a.id in life_chatting:
            await asyncio.sleep(1.0)
        if (cur := life_step(a)) is None:
            await life_replan(a)
            if (cur := life_step(a)) is None:
                await asyncio.sleep(LIFE_TICK)
                continue
        i, step, end = cur
        if life_cur.get(a.id) != (key := (a.plan.get("at"), i)):
            life_cur[a.id] = key
            quiet = a.id in life_quiet
            life_quiet.discard(a.id)
            await life_do(a, step, quiet)
        elif a.id not in busy:
            await life_ambient(a)
        if a.since_reflect >= REFLECT_AT:
            await life_reflect(a)
        await asyncio.sleep(max(1.0, min(end - time.time(), LIFE_TICK)))


# ── Office 投影：cogito-agent 真工作事件 → 像素辦公室狀態（概念筆記 §十）────────
# 契約（cogito 側 OfficeReporter 同步維護）：
#   POST /office/event {"agent":"p17","kind":"...","label":"...","detail":"..."}
#   kind ∈ start/turn/think/tool/result/error/msg/done
# 投影表：start→走工位坐下+泡任務、tool→泡「▸工具」、error→泡「✗工具」、
#   msg→泡內容、done→泡收工+釋放；think/result 不投影（太吵）。
#   turn→只寫【工作串】不冒泡：泡泡只有 8 字寬又有節流，多一則是噪音；但少了它，
#   兩次工具呼叫之間的長考在時間軸上是一段全空白，看起來像 agent 掛了。
# 真工作中 agent 進 busy（生活模擬掛起）——工作永遠蓋過生活閒逛。
WORK_DESK: dict[str, str] = {}   # 上工的固定工位：load_roster 從 slots.yaml 的 desk 推導
BOSS_DOOR = "boss_1"  # 老闆房走道：等 HITL 審批時站這裡（面向老闆桌）
BOARD = "board_1"     # 白板前：規劃類子 agent 站這裡，不佔工位
# 會議室的六個座位。先前是白板前的四個站位——那時的理由是「16×17 已經飽和，沒有空地
# 放得下長桌」，而地圖往西擴之後那個前提不成立了，所以改成真的進會議室坐下。
#
# 【交錯排】a1,b1,a2,b2,a3,b3：兩人開會時一邊一個、面對面，才像在談事情。
# 照 a1,a2,a3 順序填的話會變成三個人擠在同一側、對面空著，看起來像在罰站。
MEET_SPOTS = ["meet_a1", "meet_b1", "meet_a2", "meet_b2", "meet_a3", "meet_b3"]
COOLER = "cooler_1"   # 飲水機：卡住太久的人去接杯水（think 空轉的投影）
# 各工位【旁邊】的站位：委派時主 agent 走過去，面向坐著的同事——
# 「兩個人在同一張桌子旁」是唯一看得出「他們在協作」的畫面語言。
DESK_SIDE: dict[str, str] = {}   # 委派者站在支援者桌邊的位子：slots.yaml 的 side
# 閱讀投影：連續讀檔/查資料 → 低頭看書。cogito 的工具名開頭就分得出讀寫，不必列舉全名。
READ_RE = re.compile(r"^(read|grep|glob|list|search|cat|head|tail|find|fetch|browse|web|get_)", re.I)
reading: set[str] = set()   # 正在「看書」的人——同狀態不重發指令（工具事件很密）
SIT_AT: dict[str, str] = {}   # 放下書要坐回去的姿勢（slots.yaml 的 sit）；沒寫的都是 sit_up（背對鏡頭入座）
# 遞交投影：委派收件成功時，支援者【當場】面向站在自己桌邊的主 agent 把成果遞出去
# （委派起手式就是主 agent 走到支援者桌邊的 DESK_SIDE，人本來就站在那）。方向＝
# 從支援者工位看向那個站位：chair_1-3 的站位在東、chair_4/5 在西、老闆房門在西。
GIFT_TOWARD: dict[str, str] = {}   # 交件方向（slots.yaml 的 gift）；沒寫的是 gift_right
GIFT_HOLD = 1.3   # 遞交停留秒數（10 幀 8fps 一輪 1.25s，演一輪整）；測試設 0
# 受傷投影：出錯的那一下整身閃紅（LimeZu hurt 列，3 幀）。Unity 端當一次性動作疊在目前姿勢上、
# 自己退掉——橋只負責「哪一下」，不管時間、不還原。方向跟坐姿走：背對鏡頭坐的人就從背後閃紅。
HURT_HOLD = 1.0   # 支援者失敗後、被叫回座位前停留（move_to 會清掉一次性動作）；測試設 0
SUB_RE = re.compile(r"^\[Subagent(?::([^\]]+))?\]\s*")  # cogito 子 agent 事件前綴


def oneshot_of(aid: str, name: str) -> str:
    """一次性動作的方向＝他坐著（或站著）面向的方向（sit_up → _up、sit_left → _left、face_down → _down）。
    受傷、舉起（交付）、撿起（寫記憶）都在自己座位上演，所以共用這一個。"""
    return f"{name}_" + SIT_AT.get(aid, "sit_up").removeprefix("sit_").removeprefix("face_")


def hurt_of(aid: str) -> str:
    """出錯時的受傷方向（見 oneshot_of）。"""
    return oneshot_of(aid, "hurt")


# LimeZu 動作接上真實事件（2026-09-21）：每一個都對得上一件真的發生的事，不為了熱鬧演。
#   舉起＋頭上金色信封＝班表報表真的送到 Telegram／Slack（送不到就不演）
#   丟出＝老闆親手駁回審批（逾時自動拒、無人值守拒不算——那不是老闆的決定）
#   撿起＝員工寫了一個記憶檔（記憶落帳記到的那一筆）
#   zZ＝趴著睡（sleeping），跟趴睡姿勢同一個狀態
ONESHOT_HOLD = 1.8   # 丟出 14 幀 8fps≈1.75s：演完才走回座位（走位會清掉一次性動作）；測試設 0
MAIL_HOLD = 8.0      # 金色信封掛多久：交付是一瞬間的事，掛太久就變成「一直有信」
delivered_at: dict[str, float] = {}   # aid -> 最近一次報表送達的 monotonic 時間（信封徽章用）


def say(aid: str, text: str) -> dict:
    return {"agent_id": aid, "action": "say", "channel": "public", "text": text}


# 相機優先級階梯（對齊 Unity 的 CameraDirector）。每一級都對得上真實事件源——
# 刻意不為了「讓相機有事做」而降門檻：一般工具呼叫、學到記憶【不觸發移動】。
CAM_MANUAL, CAM_DECISION, CAM_MEETING, CAM_FAILURE, CAM_DISPATCH = 1, 2, 3, 4, 5


async def focus(who: list[str], level: int) -> None:
    """請鏡頭推近這幾個人。空清單＝回基態全景。

    這裡只【提議】，接不接受是 Unity 那邊的紀律（冷卻窗、鎖定中不搶鏡）——
    橋不該去追鏡頭現在在哪，那會變成兩份互相要同步的狀態。
    """
    live = [a for a in who if a in agents and a != KANBAN]   # 看板沒有身體，框不到
    await send_cmd({"action": "focus", "agents": live, "level": level})


async def pose(aid: str, action: str) -> None:
    """讓 NPC 擺一個姿勢（move_to 會自動清掉，不必手動還原）。
    只投影「站著不動看不出來」的狀態——等外部回應、長時間沒事做。"""
    if aid == KANBAN:
        return
    await send_cmd({"agent_id": aid, "action": "use", "target": action})


# ── 頭邊的狀態徽章 ────────────────────────────────────────────────────────────
# 跟泡泡分工：泡泡是轉瞬的（2.5-7 秒消失），講「剛剛發生什麼」；徽章持續掛著，
# 講「他【現在】卡在什麼狀態」——掃一眼辦公室就知道誰動不了，泡泡給不了這個。
emote_now: dict[str, str] = {}    # aid -> 目前掛著的徽章（同狀態不重發）
rate_state: dict[str, str] = {}   # aid -> "alert"（額度真被擋）/"warn"（快滿了）/無


# ── 待審的記憶提案 ──────────────────────────────────────────────────────────
# cogito 的 consolidate 工具會把「這次學到什麼」寫成提案，放進頻道工作區的
# .claw/AGENTS.proposed.md，等人 review（聊天端 `apply memory`）才進長期記憶。
# 它【刻意不自動套用】——好處是安全，代價是沒人看就永遠堆著：接這條的當下，
# 四位員工身上已經有 55 條沒有人知道的提案。這正是徽章的形狀：持續、等你處理。
PROPOSED_FILE = ".claw/AGENTS.proposed.md"
memo_pending: dict[str, int] = {}   # aid -> 待審條數（收工與 sweep 時刷新）


def parse_proposed(aid: str) -> list[dict]:
    """這位員工的待審提案，逐條帶編號。讀不到一律回空——沒設 OFFICE_WORKSPACES 就整條靜默關閉。

    文法跟 cogito 的 parseProposedMemory 對齊：剝掉 HTML 註解後，`## ` 是任務標題、
    每個有內容的 `- ` 是一條（編號從 1 連號、跨標題不重來）、縮排行是附帶欄位。
    刻意不自己發明格式——【編號必須跟他們一致】，因為放行是把 `apply memory <編號>`
    轉給 cogito 執行的。對不上就會放行到錯的那條，那比沒有這個功能糟得多。

    UPDATE/DELETE 前綴＝會動到既有記憶（cogito 的 IsDestructive）。標出來讓人審的時候
    知道這條不是「多記一件事」，而是要改掉或刪掉已經在庫裡的東西。
    """
    if not CHANNELS_DIR:
        return []
    try:
        raw = (CHANNELS_DIR / f"office_{aid}" / PROPOSED_FILE).read_text(encoding="utf-8")
    except OSError:
        return []           # 沒這個檔＝這位員工還沒產生過提案，不是錯誤
    raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    out: list[dict] = []
    task = ""
    for line in raw.splitlines():
        indented = line[:1] in (" ", "\t")
        b = line.strip()
        if b.startswith("## "):
            task = b[3:].strip()
        elif b.startswith("- ") and b[2:].strip():
            body = b[2:].strip()
            op = next((v.lower() for v in ("UPDATE", "DELETE") if body.startswith(v + " ")), "")
            out.append({"n": len(out) + 1, "task": task, "text": body, "op": op, "meta": []})
        elif indented and b and out:
            out[-1]["meta"].append(b)      # 觸發／舊值／理由那些附帶欄位
    return out


def count_proposed(aid: str) -> int:
    return len(parse_proposed(aid))


def refresh_proposed(aid: str = "") -> None:
    """刷新待審條數。帶 aid 只刷一個（剛收工的那位），空＝全刷（sweep 的保險）。"""
    for a in ([aid] if aid else list(agents)):
        memo_pending[a] = count_proposed(a)


TIMER_STEPS = 8          # 素材是 8 格的餅圖（綠→黃→橘→紅），見 tools/make_emotes.py
APPROVAL_DEFAULT_S = 300  # 沒解析到期限時的假設，與 office_report 的倒數同一個數字


def approval_step(aid: str) -> int | None:
    """審批倒數走到第幾格（0＝剛送來、7＝快逾時了）。沒在等審批就回 None。

    格數【在橋算】而不是讓 Unity 自己倒數：這跟 office_report 的剩餘秒數是同一個
    決定（見那裡的註解）——瀏覽器跟橋的時鐘不一定同步，倒數基準只能有一份。
    兩邊各算一次的話，卡片上寫「剩 30 秒」而頭上的餅還是半滿，誰也不知道該信哪個。
    """
    if aid not in approval_at:
        return None
    total = approval_meta.get(aid, {}).get("timeout_s") or APPROVAL_DEFAULT_S
    frac = (time.time() - approval_at[aid]) / total
    return max(0, min(TIMER_STEPS - 1, int(frac * TIMER_STEPS)))


approval_tick: dict[str, asyncio.Task] = {}   # aid -> 正在推倒數的那個任務


async def tick_approval(aid: str) -> None:
    """審批期間推著倒數徽章往前走。

    一次性任務而不是丟進全域輪詢：格子的邊界時間算得出來，就睡到邊界再更新——
    比每 N 秒醒來看一次準，也不會因為 sweep 週期（30 秒）比格寬（37 秒）接近而跳格。
    審批一收（做了決定／逾時自動拒絕）迴圈條件就不成立，自己結束，不需要另一個清理者。
    """
    if (old := approval_tick.get(aid)) and not old.done():
        return            # 同一個人重複收到審批訊息時，別養出第二個推倒數的任務
    approval_tick[aid] = asyncio.current_task()
    while (step := approval_step(aid)) is not None:
        await sync_emote(aid)
        if step >= TIMER_STEPS - 1:
            await asyncio.sleep(15.0)   # 餅已經滿了，畫面不會再變——等收卡就好
            continue
        total = approval_meta.get(aid, {}).get("timeout_s") or APPROVAL_DEFAULT_S
        nxt = approval_at[aid] + total * (step + 1) / TIMER_STEPS
        # 下限只是防空轉，不該粗到把格子壓掉：期限短的審批（cogito 可以送「1 分鐘內無響應」）
        # 一格才 7.5 秒，訂 1 秒沒事，但訂得再粗一點就會整段跳過。
        await asyncio.sleep(max(0.05, nxt - time.time()))
    approval_tick.pop(aid, None)


def want_emote(aid: str) -> str:
    """這個人【現在】該掛什麼徽章。

    刻意做成【宣告式】而不是四處 set/clear：配對式只要漏掉一個清除點，徽章就永遠
    掛在頭上——那正是最糟的一種假投影（狀態早就過了，畫面還說他卡著）。
    這裡從真實狀態算出答案，漏呼叫最多只是晚一輪 sweep 才更新，不會留下殘影。

    順序＝阻塞程度：等人決定 > 額度被擋 > 額度快滿 > 自己在空轉。
    """
    if aid in pending_approval:
        # 等審批有期限（逾時自動拒絕），所以徽章講的不只是「在等你」，還有「剩多久」——
        # 餅圖填滿＋轉紅同時編碼了進度與急迫。算不出期限才退回靜態的藍問號：
        # 不知道剩多久就別畫一個看起來很確定的倒數。
        step = approval_step(aid)
        return f"timer_{step}" if step is not None else "wait"
    if r := rate_state.get(aid):
        return r            # alert 紅驚嘆號／warn 黃驚嘆號
    if time.monotonic() - delivered_at.get(aid, -1e9) < MAIL_HOLD:
        return "mail"       # 金色信封：報表剛送出去（暫時的，過了 MAIL_HOLD 自己下來）
    if aid in watering:
        return "think"      # 空白思考泡：卡住空轉中（人已經走去飲水機了）
    if any(c.get("verdict") == "pending" for c in history.get(aid, [])):
        return "mail"       # 有做好的東西在等老闆驗收（跟「報表剛送出」同一個信封：東西交到你手上了）
    if memo_pending.get(aid, 0):
        # 黃寶石：他學到的東西還擺在那沒人收。放最後——這件事不急，
        # 壓過「有人在等你決定」或「額度被擋」就是排錯輕重。
        return "idea"
    if aid in sleeping:
        return "zzz"        # 趴著睡：跟姿勢同一個狀態；最不急，放最後
    return ""


async def emote(aid: str, name: str) -> None:
    """掛徽章。空字串＝收起來。只有【變了】才送——工具事件很密。"""
    if aid == KANBAN:       # 看板沒有身體，沒有頭可以掛
        return
    if emote_now.get(aid, "") == name:
        return
    emote_now[aid] = name
    await send_cmd({"agent_id": aid, "action": "emote", "target": name})


async def sync_emote(aid: str) -> None:
    """把徽章對齊真實狀態。冪等，隨便呼叫幾次都行。"""
    await emote(aid, want_emote(aid))


async def wake(aid: str) -> None:
    """叫醒：清掉趴睡狀態，【並且】把頭上的 zZ 收掉。先前這兩件事被拆開——
    狀態清了、徽章沒收，畫面上就是一個掛著 zZ 正常走動講話的人。"""
    if aid in sleeping:
        sleeping.discard(aid)
        await sync_emote(aid)


async def goto_then_pose(aid: str, target: str, action: str) -> None:
    """走過去，【等真的走到】再擺姿勢。

    move_to 會清掉姿勢（見 pose 的說明），所以「送走位、立刻送姿勢」等於沒送——姿勢在人還在
    走的時候就被走路動畫蓋掉了。實際踩到：等審批的人走到老闆房門口後只是站著，講電話的動作
    從來沒出現過。

    背景跑（create_task）：呼叫端多半是 HTTP handler，不該為了等人走完路把回應卡住。
    走不到就不擺姿勢——那會讓動作出現在半路上，比沒有更怪。"""
    if aid == KANBAN or aid not in arrived:
        return
    if stays_put(aid):   # 不用走：當場擺（等審批就在櫃檯掏手機）
        if aid in pending_approval or action != "phone":
            await pose(aid, action)
        return
    arrived[aid].clear()
    if not await goto(aid, target):
        print(f"⚠ {aid} 走位指令沒送出（沒有畫面在線）——{target}／{action} 這段投影跳過")
        return
    try:
        await asyncio.wait_for(arrived[aid].wait(), timeout=30.0)
    except asyncio.TimeoutError:
        print(f"⚠ {aid} 走去 {target} 逾時沒回報抵達——不擺 {action}（動作出現在半路上更怪）")
        return
    if aid not in pending_approval and action == "phone":
        return   # 等待期間審批就結束了：不用再掏手機
    await pose(aid, action)


async def goto(aid: str, target: str) -> bool:
    """走位＋佔位登記（工作投影專用；生活迴圈有自己的佔位守衛）。
    回傳「指令有沒有真的送出去」——沒有畫面在線時 send_cmd 會靜靜回 False。

    呼叫端【幾乎都忽略】這個回傳值（走位失敗沒有補救動作，投影本來就是盡力而為），所以
    「沒送出去」必須在這裡就講出來，否則整條投影是無聲失效的：使用者看到「大家都杵著」，
    真正原因可能只是瀏覽器不支援 WebGL、canvas 根本沒載入。實際踩到。

    只在【狀態轉換】時印一次——離線期間每次都印會把 log 洗掉。"""
    global projection_offline
    if aid == KANBAN:   # 沒有身體的東西不會走路
        return False
    if stays_put(aid):   # 崗位固定：「回工位／去門口／去飲水機」都等於「在崗位上換回工作姿勢」
        reading.discard(aid)
        await pose(aid, SIT_AT.get(aid, "face_down"))
        return True
    reading.discard(aid)   # 走位＝放下書（Unity 端 move_to 也會清姿勢，兩邊狀態要一致）
    occupied[aid] = target
    ok = await send_cmd({"agent_id": aid, "action": "move_to", "target": target})
    if not ok and not projection_offline:
        projection_offline = True
        print("⚠ [投影] 沒有畫面在線（WebGL 未載入／分頁關了）——走位指令全數丟棄。"
              "工作串與看板不受影響，只有 3D 畫面不會動。")
    elif ok and projection_offline:
        projection_offline = False
        print("✓ [投影] 畫面回來了，走位恢復")
    return ok


# ── 投影泡泡節流：每個 NPC 一條佇列 + 播報器，最小間隔 BUBBLE_GAP。
# 工具泡（collapsible）連發時後浪蓋前浪只保最新；重要泡（任務/回報/收工）必播。
bubble_q: dict[str, list[tuple[str, bool]]] = {}   # aid -> [(text, collapsible)]
pacers: dict[str, asyncio.Task] = {}


async def bubble(aid: str, text: str, collapsible: bool = False) -> None:
    if aid == KANBAN:   # 沒有頭，就沒有頭上的泡泡（工作串照樣看得到）
        return
    q = bubble_q.setdefault(aid, [])
    if collapsible and q and q[-1][1]:
        q[-1] = (text, True)
    else:
        q.append((text, collapsible))
    if aid not in pacers or pacers[aid].done():
        pacers[aid] = asyncio.create_task(drain_bubbles(aid))


async def drain_bubbles(aid: str) -> None:
    q = bubble_q.get(aid, [])
    while q:
        text, _ = q.pop(0)
        await send_cmd(say(aid, text))
        await asyncio.sleep(BUBBLE_GAP)


# ── 失聯保險：done 是 fire-and-forget，claw-cli 被砍/崩潰時不會送達，
# busy 就永遠不釋放。橋端記最後事件時刻，逾時自動釋放（含名下委派卡）。
work_last: dict[str, float] = {}  # 上工中的 agent -> 最後事件時刻
# 上工中的 agent -> 這一輪【開工】的牆鐘時刻。跟 work_last（心跳）不同：那個一直被刷新，
# 這個從頭到尾不動。in_meeting 要拿它跟板子的 mtime 比，所以必須是牆鐘而非 monotonic。
task_start: dict[str, float] = {}
last_work: dict[str, float] = {}  # agent -> 最後一次有任務事件的時刻（久了就趴著睡）
last_tool: dict[str, float] = {}  # agent -> 最後一次【工具】事件的時刻（只有 think 在跑＝卡住）
watering: set[str] = set()        # 卡住而去飲水機的人（工具事件一回來就叫他回位）
sleeping: set[str] = set()        # 已經趴下的人：別每輪重送 move_to + sleep


def release_work(aid: str) -> None:
    """收工/失聯：釋放主 agent 與其名下所有委派卡（沒回報的委派標 lost，不留永久 working）。"""
    work_last.pop(aid, None)
    task_start.pop(aid, None)
    last_tool.pop(aid, None)
    watering.discard(aid)
    busy.discard(aid)
    for key in [k for k in sub_ids if k[0] == aid]:
        sub_ids.pop(key, None)
    for key in [k for k in sub_active if k[0] == aid]:
        for npc in sub_active.pop(key):   # 同一個鍵可能掛著多個並行子 agent，整批釋放
            busy.discard(npc)
            sub_since.pop(npc, None)
            close_card(npc, "lost")
    notify("roster")


async def sweep_work() -> None:
    now = time.monotonic()
    # 卡住＝上工中但一直沒有工具事件（模型長考、或在重試迴圈裡打轉）。think 事件本來完全
    # 不投影，於是「正在燒錢想事情」與「坐著發呆」畫面上一模一樣。
    # 只動【坐在自己位子上】的人：罰站等審批、站白板前、去別人桌邊的都不該被打斷。
    for aid in list(work_last):
        if aid in watering or aid in pending_approval:
            continue
        if occupied.get(aid) != WORK_DESK.get(aid):
            continue
        if now - last_tool.get(aid, now) > STUCK_AFTER:
            watering.add(aid)
            await goto(aid, COOLER)
            await bubble(aid, "● 思考中…")
            await sync_emote(aid)

    refresh_proposed()      # 提案是 consolidate 工具寫的，任務中就可能多出來
    sweep_memory()          # 記憶檔：cogito 放行後才落地、hook 沒送到的，這裡補記
    # 徽章對帳：上面那些轉換點都會即時送，這裡是保險——宣告式的好處就是重算一次
    # 永遠安全，漏掉的轉換點最多晚一輪，不會留下「狀態過了徽章還在」的殘影。
    for aid in list(agents):
        await sync_emote(aid)

    # 孤兒卡：還標「進行中」，卻已經不是這個人最新的那張——之後的事件全落到新卡，它永遠等不到收工，
    # 任務板一直說在做、頭像說閒著（2026-11-08 小安兩條班表同時開跑）。starting 守門擋住了那條來源；
    # 這裡是兜底：不管怎麼來的，都收成失聯並講明原因。
    for aid, cards in list(history.items()):
        cur = last_report.get(aid)
        for c in cards:
            if c.get("status") == "working" and c is not cur:
                c["status"], c["end"] = "lost", c.get("end") or time.strftime("%H:%M")
                c["events"].append({"at": time.strftime("%H:%M:%S"),
                                    "text": "⚠ 這張沒等到收工——同一個人後來又開了別張，之後的動靜都記到那張去了，自動標失聯"})
                audit("task.orphan", aid, card=c.get("id"))
                notify("agent", aid)

    # 子 agent 的釋放事件掉了：主 agent 可能還活得好好的（work_last 一直在刷新），
    # 所以上面那條失聯規則救不到。這裡按【最後一次動靜】強制放人，否則那個 NPC 永遠不回座位。
    # sub_since 有子 agent 自己的事件就刷新（#14：以前是徵用時間，跑超過 7 分鐘的子 agent 一定被收）；
    # 主行程是 Claude Code／Codex 而且還活著就不收——交件或行程結束都一定會送到（同 ca862b1 的道理）。
    # 這是投影層的兜底——cogito 端已把釋放事件改成不可丟（見 office_reporter 的 isCritical），
    # 但橋長期掛掉時仍可能漏，且橋自己重啟也會失憶，所以兩邊都要有。
    for npc in [n for n, t in list(sub_since.items()) if now - t > SUB_TIMEOUT and not proc_alive(sub_parent(n) or "")]:
        print(f"⚠ {npc} 被徵用 {SUB_TIMEOUT:.0f}s 未收到釋放事件，強制放人")
        sub_since.pop(npc, None)
        busy.discard(npc)
        for key, queue in list(sub_active.items()):
            if npc in queue:
                queue.remove(npc)
                if not queue:
                    sub_active.pop(key, None)
        for key in [k for k, v in sub_ids.items() if v == npc]:
            sub_ids.pop(key, None)
        close_card(npc, "lost")
        log_ev(npc, "⚠ 委派回報沒收到，自動收工")
        if desk := WORK_DESK.get(npc):
            await goto(npc, desk)   # 關鍵：把人送回座位，不然畫面上他就一直杵著
        notify("roster")

    # 「沒事件＝斷線」只是推測，給 cogito 用的（它在橋外面，死了收工事件送不到）。Claude Code／Codex 是橋自己的
    # 子行程：還活著就沒斷，結束時 finally 一定補收工，卡死有 CLI_TIMEOUT 砍。拿推測蓋過看得到的事實會誤判——
    # 2026-10-01 班表一次生成整份長報告，7 分鐘沒有串流事件，5 分鐘就被標失聯，人還在寫、之後照樣交件。
    for aid in [a for a, t in list(work_last.items()) if now - t > WORK_TIMEOUT and not proc_alive(a)]:
        print(f"⚠ {aid} 上工中 {WORK_TIMEOUT:.0f}s 無事件，視為失聯，釋放")
        release_work(aid)
        close_card(aid, "lost")
        notify("agent", aid, alert="error")
        log_ev(aid, "⚠ 任務失聯中斷")
        if aid in agents:
            agents[aid].remember("工作任務失聯中斷了")
            await bubble(aid, "⚠ 失聯沒回應")


def proc_alive(aid: str) -> bool:
    """這個人的 Claude Code／Codex 行程還在跑嗎（橋自己開的子行程，死活看得到）。"""
    p = cli_procs.get(aid)
    return p is not None and p.returncode is None


async def work_watchdog() -> None:
    while True:
        await asyncio.sleep(WATCH_TICK)
        await sweep_work()


# 泡泡＝狀態短語，不是內文（泡泡只有 8 字寬，內文看右側工作串）。
# 用字必須在 OfficeFontImporter.Chars 的字表內——那份圖集字型只烘了這些字，
# 沒烘到的字在 WebGL 會是空白（內建 Arial 無中文字形，編輯器才靠系統字型補字）。
BUBBLE = {"start": "▶ 開工", "msg": "→ 回報"}

# 閒聊判別：問候／稱讚不是任務——不開任務卡、不起身走工位，只在現有工作串記一句。
# 用 Haiku 做意圖判斷（$1/$5 每百萬 token，一次十幾個 token 幾乎免費，且同句快取），
# 判不出來或沒有 API key 時退回關鍵字白名單。誤判方向刻意偏保守：拿不準一律當任務，
# 因為「把任務當閒聊」會讓人以為 agent 沒收到工作，比反過來糟得多。
INTENT_MODEL = "claude-haiku-4-5"
INTENT_SYSTEM = (
    "你在判斷老闆傳給 AI 員工的訊息屬於哪一類，只回一個英文單字。\n"
    "task＝交辦一件新的工作、要求修改或做出產出（即使很短，例如「整理週報」「跑一下測試」）。\n"
    "ask＝提問、追問、要他說明或回報進度、要他繼續剛才那件事（例如「所以找到解法了嗎？」「continue」「為什麼會 429」）。\n"
    "chat＝問候、稱讚、道謝、附和、確認收到，沒有要求做任何事。\n"
    "只輸出 task、ask 或 chat，不要標點、不要解釋。"
)
_CHAT_WORD = (r"(?:nice job|good job|well done|nice work|thank you|thanks?|thx|nice|good|great|"
              r"awesome|cool|perfect|ok(?:ay)?|got it|辛苦了?|謝謝|感謝|做得好|做得不錯|太好了|"
              r"不錯|很棒|讚|沒問題|收到|了解|好的|👍|🎉)")
CHAT_RE = re.compile(rf"^\W*{_CHAT_WORD}(?:\W+{_CHAT_WORD})*\W*$", re.I)
# 追問／接續：句尾是問號或「嗎／呢」，或整句就是「繼續」這類。跟閒聊同一個原則——拿不準就當任務；
# 但這裡誤判的代價很小（照樣開卡做事，只是工作串記成「💬 老闆：…」而不是「📋 接到任務」）。
# ponytail: 關鍵字規則，「可以幫我整理週報嗎？」會被當成追問（只差在那一行字）；API 有額度時由模型判。
ASK_RE = re.compile(r"(?:[?？]|嗎|呢)\W*$|^\W*(?:continue|go on|keep going|繼續|接著|然後呢)\W*$", re.I)
INTENT_MAX = 80   # 再長就不可能只是一句追問或問候，省一次呼叫
_intent_cache: dict[str, str] = {}
_intent_down = {"until": 0.0}   # API 剛失敗（額度用完、key 不對）：這段時間直接走關鍵字，不每句都去撞
chat_mode: set[str] = set()   # 這一輪 run 是閒聊而非任務的 agent


def intent_rule(t: str) -> str:
    if len(t) <= 24 and CHAT_RE.match(t):
        return "chat"
    return "ask" if ASK_RE.search(t) else "task"


async def intent(text: str) -> str:
    """老闆這句話是 task（新工作）／ask（追問、要他接著做）／chat（問候）。"""
    t = text.strip()
    if not t or len(t) > INTENT_MAX:
        return "task"
    if t in _intent_cache:
        return _intent_cache[t]
    if client is None or time.monotonic() < _intent_down["until"]:   # 沒 API key（合約測試走這條）或剛失敗
        return intent_rule(t)
    try:
        r = await client.messages.create(
            model=INTENT_MODEL, max_tokens=5,
            system=INTENT_SYSTEM,
            messages=[{"role": "user", "content": t}],
        )
        reply = next((b.text for b in r.content if b.type == "text"), "").strip().lower()
        verdict = next((k for k in ("chat", "ask") if reply.startswith(k)), "task")
    except Exception as e:
        # 以前失敗＝一律當任務：API 額度用完那段時間，「辛苦了」也開一張任務卡、記一行「接到任務」（2026-10-21 回報）
        _intent_down["until"] = time.monotonic() + 600
        print(f"⚠ 意圖判斷失敗（{type(e).__name__}），十分鐘內改用關鍵字判斷")
        return intent_rule(t)
    _intent_cache[t] = verdict
    return verdict


async def is_chat(text: str) -> bool:
    return await intent(text) == "chat"


def office_bubble(kind: str, label: str) -> str | None:
    """事件 → NPC 頭上的狀態泡泡；None＝這種事件不冒泡。

    工具事件帶工具名（bash / read_file…）——每次做的事不一樣，泡泡才有資訊量；
    工具名是 ASCII，已烘進字型圖集。其餘用固定短語（中文字表有限）。
    """
    if kind == "done":
        return "✓ 完成" if label == "ok" else "⚠ 中斷"
    name = SUB_RE.sub("", label)  # 沒開成委派卡時 label 帶 [Subagent:名] 前綴，泡泡只顯示工具名
    if kind == "tool":
        return f"● {name[:14]}" if name else "● 執行中…"
    if kind == "error":
        return f"⚠ {name[:14]}" if name else "⚠ 出錯了"
    return BUBBLE.get(kind)


# 子 agent 投影（§十-1 第二刀）：spawn 具名 agent 映射到閒置 NPC 真走位——
# 阿哲委派 code-reviewer，小美就起身入座開工；內部事件泡泡掛到她頭上，收工冒回報泡。
# 沒人有空時退回舊行為（主 agent 頭上帶小名冒泡）。cogito / Unity 零改動。
# 慣用人選：具名子 agent 派給職務對得上的人（沒空就退回任一閒置者）
SUB_NPC: dict[str, str] = {}   # cogito 子 agent 的角色名 -> 優先上場的工位：人設的 sub_roles 推導
SPAWN_RE = re.compile(r"^spawn_subagent(?::(\S+))?")
# background=true 的 spawn 會【立刻】回一句回執，那不是成果：
#   「🌀 已在背景啟動子 agent [老徐]（ID: bg-1）。要等它交件就用 subagent_await…」
# 照收的話卡片當場變「已完成」、報告寫著啟動訊息、人也被放出去自由走動。
# 實測回報：三張卡在同一秒全變已完成，內容都是那句回執。
BG_ACK_RE = re.compile(r"^\s*🌀?\s*已在背景啟動子 agent")
# 真正的收件在 subagent_await 的結果裡，每個子 agent 一行：
#   「背景子 agent bg-1 [老徐]：✅ 已完成」 / 「⚪ 已結束（失敗：…）」 / 「🟢 執行中，尚無結果。」
BG_DONE_RE = re.compile(r"^背景子 agent \S+ \[([^\]]*)\]：([✅⚪🟢])", re.M)
# (主 agent, 子 agent 名) -> 演出的 NPC【清單】。
# 為什麼是清單而不是單一值：一次會議會並行派六個子 agent，未具名的 name 全部正規化成 ""，
# 具名的也可能同名並行——鍵一模一樣。原本存單一值，後派的就把先派的覆蓋掉，於是那些 NPC
# 連 release_work 都找不到，永遠停在「工作中」（實際踩到：會議跑完四個人卡住不動）。
# 收工時 FIFO 取一個：同名的兄弟對橋來說本來就分不出誰是誰，報告掛到哪一個是任意的，
# 但「每個都會被釋放」這件事是確定的——那才是重點。
sub_active: dict[tuple[str, str], list[str]] = {}
# (主 agent, 子 agent 自己的 id) -> 演出的 NPC。Claude Code 的子 agent 事件都帶 tool_use_id，同名並行時靠它對人；
# 沒有 id 的（cogito）照舊按名字 FIFO。#14：9/22 小安並行派了 4 個 general-purpose，事件全掛到第一個人身上，
# 另外三個人看起來毫無動靜，7 分鐘後被強制收卡（其實都還在讀資料）。
sub_ids: dict[tuple[str, str], str] = {}


def stays_put(aid: str) -> bool:
    """崗位固定的人（總機小安）：不走位，走位一律換成姿勢。理由在 Unity 端：她站的那格被櫃檯叢集四面圍住，
    美術上沒有走得出去的口——與其讓她穿過櫃檯，不如讓每個狀態都在崗位上演（接電話、看書、趴睡、遞交、受傷）。
    來源是人設的 post: fixed，不是寫死的名單。"""
    return SLOTS.get(aid, {}).get("fixed") is True   # 位子的性質（櫃檯），寫在 slots.yaml


def in_pool(aid: str) -> bool:
    """能不能被【動態】指派：頻道自動配人、會議代打。人設 pool: false 的人（秘書小安，崗位在櫃檯）只接老闆直接派的活——
    否則 Slack 一個新頻道進來就可能把秘書抓去寫週報，會議缺人也拿她代打。"""
    a = agents.get(aid)
    return bool(a) and SLOTS.get(aid, {}).get("pool", True) is not False and a.persona.get("pool", True) is not False


def npc_by_name(name: str) -> str | None:
    """用【人名】反查 persona id（小美 → p01）。"""
    return next((aid for aid, a in npcs().items() if a.name == name), None)


def kanban_bases() -> list[Path]:
    """主持人可能把板子寫在哪：最近一張卡的工作目錄，和看板自己的頻道工作區根目錄。
    綁 repo 用 Claude Code 跑時兩者不同——卡上記的是 worktree，但板子與會議檔照守則寫在根目錄（不能進 repo）。
    先前只看前者，板子寫好了面板卻說「還沒有進行中的協作任務」（2026-10-30 實跑踩到）。"""
    out: list[Path] = []
    for d in (agent_dir(KANBAN), CHANNELS_DIR / f"office_{KANBAN}" if CHANNELS_DIR else None):
        if d is not None and d.is_dir() and d.resolve() not in [x.resolve() for x in out]:
            out.append(d)
    return out


def archived_boards() -> list[dict]:
    """封存過的板（board.<時間>.json）。新的在前。

    只列不展開：清單要回答的是「有哪幾塊、什麼時候的、講什麼」，一次把九塊板的欄位
    全算出來是白花的。題目與卡數要讀檔才知道，但那是九次小 json——比讓使用者對著
    一排時間戳猜哪塊是哪塊划算得多。
    """
    out = []
    for f in sorted((f for b in kanban_bases() for f in b.glob("board.*.json")), key=lambda p: p.stat().st_mtime, reverse=True):
        if f.name == "board.json":      # 那是活板，不是封存
            continue
        item = {"file": f.name, "mtime": int(f.stat().st_mtime), "task": "", "n": 0, "_path": f}
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            item["task"] = d.get("task", "")
            item["n"] = len(d.get("tasks") or [])
        except (OSError, ValueError):
            item["task"] = "（讀不動）"
        out.append(item)
    return out


def board_file() -> Path | None:
    """目前這塊板。找不到就是還沒上板。

    接受兩種檔名：`board.json`（守則要求的）與 `board-<主題>.json`（主持人實際的習慣——
    它照主題取名，跟 meeting-*.md / spec-*.md 同一套，而且一個主題一塊板其實更合理）。
    跟模型爭檔名是打不贏的仗，而且爭贏了也沒比較好，所以這裡讓步：多的挑最新那個。

    ⚠ 刻意【不】收 `board.<時間戳>.json`——那是「🗑 收掉」封存的舊板，用點號分隔正好區分。
    收進來的話會變成「封存了還一直顯示」。
    """
    live = [f for b in kanban_bases() for f in ([b / "board.json"] if (b / "board.json").exists() else list(b.glob("board-*.json")))]
    return max(live, key=lambda p: p.stat().st_mtime, default=None)


# 老闆說「開工」：收件匣的鈕送「開工。照板子推進…」，手打的「好，開工」也算。
KANBAN_GO_RE = re.compile(r"^\W*(?:好|可以|ok|OK)?\W*開工")


def kanban_go(aid: str, text: str) -> bool:
    """這一輪是不是【老闆說了開工之後】的執行輪。接著做／斷點續跑沿用被接的那一輪。"""
    if aid != KANBAN:
        return False
    if KANBAN_GO_RE.match(text):
        return True
    pr = pending_resume.get(aid)
    prev = find_card(aid, pr[0]) if pr else (last_report.get(aid) if text.startswith(RESUME_NUDGE_PREFIX) else None)
    return bool(prev and prev.get("phase") == "exec")


def in_meeting(parent: str) -> bool:
    """這是【協作模式的會議階段】嗎——看板在跑、而且這一輪不是老闆說了開工之後的執行輪。

    以前用「這一輪的板子寫出來了沒」判斷：主持人一開工就先把板子寫好（或覆寫上一輪的），會議在畫面上只活十幾秒，
    派去會議室的人坐下就被散會（2026-11-02 回報：「完全沒有看到 agent 在辦公室的互動」）。
    改成照流程：從派工到老闆說「開工」整段都是會議——板子寫好正是「停下來給老闆看」的那一刻，不是散會的時刻；
    開工之後被派的人各自回工位做事。執行輪的卡上記 phase=exec（看板收工、卡關了就不在會議中）。"""
    if parent != KANBAN or KANBAN not in busy:
        return False
    return (last_report.get(KANBAN) or {}).get("phase") != "exec"


def archive_board(f: Path) -> str:
    """把一塊板封存成 board.<時間>.json（不刪：那是一次協作的完整紀錄）。回封存後的檔名。"""
    # 封存名一律用點號分隔——board_file() 靠這個把封存檔排除在外，不然收掉之後它又會被當成「目前這塊板」撿回來。
    dst = f.with_name(f"board.{time.strftime('%m%d-%H%M%S')}.json")
    f.rename(dst)
    return dst.name


def board_finished(f: Path) -> bool:
    try:
        tasks = json.loads(f.read_text(encoding="utf-8")).get("tasks") or []
    except (OSError, ValueError, AttributeError):
        return False
    return bool(tasks) and all(isinstance(t, dict) and t.get("status") == "done" for t in tasks)


HOST_OWNERS = ("主持人", "看板")   # 主持人自己的整合票（收斂 spec、commit、開 PR）


def board_assignments() -> str:
    """老闆說「開工」那一刻，照板子講清楚【誰做哪張】——之後主持人一張張派出去，畫面上才對得起來。
    沒排負責人的交付票標出來：那就是會被主持人默默自己做掉的那幾張（2026-11-07 回報）。沒有板子或全做完就回空字串。"""
    if (f := board_file()) is None:
        return ""
    try:
        tasks = json.loads(f.read_text(encoding="utf-8")).get("tasks") or []
    except (OSError, ValueError, AttributeError):
        return ""
    left = [t for t in tasks if isinstance(t, dict) and t.get("status") != "done"]
    if not left:
        return ""
    by: dict[str, list[str]] = {}
    for t in left:
        o = str(t.get("owner") or "").strip()
        by.setdefault(o, []).append(str(t.get("title") or t.get("id") or "?")[:30])
    parts = [f"{o}：{'、'.join(v)}" for o, v in by.items() if o]
    line = "📋 照板子分工——" + ("；".join(parts) if parts else "（沒有一張排了負責人）")
    if by.get(""):
        line += f"\n⚠ 沒排負責人：{'、'.join(by[''])}——這幾張主持人會派給誰，看下面的「🤝 委派給」"
    if by and set(by) <= set(HOST_OWNERS) | {""}:
        line += "\n⚠ 沒有一張交給成員：照這塊板，接下來是主持人自己做"
    return line


def kill_tree(pid: int) -> int:
    """SIGKILL 這個行程連同它所有子孫，回報子孫有幾個。員工 CLI／Codex 的中止、逾時、橋關閉都走這條。

    只砍 pid 不夠（2026-09-23 查核「/stop 停不乾淨」）：MCP 伺服器、背景指令、Codex 跑的 shell 都是它的子孫，
    父行程一死它們被 launchd 收養、照樣跑。killpg 也不行——Claude Code 的 Bash 工具自成行程群組（實測 pgid 不同）。
    ponytail: 行程表只拍一次快照（ps），拍完之後才生的、或早就被收養的孫行程收不到；要根除得讓員工跑在自己的 cgroup／容器裡。"""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""   # 拿不到行程表：至少把本體砍掉（跟先前一樣）
    kids: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    tree, todo = [], [pid]
    while todo:   # 先父後子：本體先死，就不會再生新的
        p = todo.pop(0)
        tree.append(p)
        todo += kids.get(p, [])
    for p in tree:
        try:
            os.kill(p, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return len(tree) - 1


def last_tool_call(aid: str) -> str:
    """卡上最後一個工具呼叫——中止紀錄要留「停下時它在做什麼」。
    ponytail: 取最後一行 ▸；同一輪平行呼叫好幾個工具時，它不一定是還沒回來的那個。"""
    card = last_report.get(aid) or {}
    return next((str(e.get("text", ""))[:160] for e in reversed(card.get("events", []))
                 if str(e.get("text", "")).startswith("▸")), "")


async def force_stop(aid: str, how: str) -> None:
    """使用者按了中止 → 投影這邊【一定】收乾淨，不管上游停不停得下來。

    中止是使用者的意思表示，不是一個對上游的請求。先前它被寫成請求：CLI 沒有行程時
    只回一句「沒有進行中的任務」什麼都不做，cogito 連不上時直接回錯——兩種情況下
    卡片都永遠開著、人永遠 busy，唯一的出路是等失聯保險五分鐘或去改 state 檔（實際回報）。

    how＝上游到底發生了什麼（砍掉了／通知了／連不上），原話寫進工作串。收得掉是一回事，
    「有沒有真的叫停」是另一回事，兩者不能混為一談——那正是投影誠實的分界。
    """
    stopped.add(aid)
    log_ev(aid, f"🧑‍💼 老闆中止了任務{how}")
    close_card(aid, "stopped")
    clear_approval(aid, next_card=False)
    rate_state.pop(aid, None)
    await sync_emote(aid)      # 卡收了，頭上的問號／額度警示也要跟著下來
    await adjourn(aid)
    reading.discard(aid)
    release_work(aid)          # busy、委派、失聯計時一起收
    notify("agent", aid, alert="error")
    if aid in agents:
        agents[aid].remember("工作任務被老闆中止了")
    await bubble(aid, "⚠ 中斷")
    if desk := WORK_DESK.get(aid):
        await goto(aid, desk)   # 走位順便清掉看書／掏手機的姿勢


async def tell_cogito_stop(aid: str) -> str:
    """把中止轉給 cogito（best-effort）。回一句「實際發生了什麼」——收卡不等於叫得停。"""
    try:
        async with httpx.AsyncClient(timeout=5) as cl:
            # 卡在審批時【先送駁回再送中止】：agent 這時阻塞在等審批，中止指令它根本讀不到，
            # 要等逾時自動拒絕才會醒——使用者眼裡就是「按了中止卻還卡在選擇上」。
            if aid in pending_approval:
                ids = [(approval_meta.get(aid) or {}).get("task_id")] + \
                      [(approval_fields(c) or {}).get("task_id") for c in approval_backlog.get(aid, [])]
                for tid in [i for i in ids if i] or [None]:
                    await cl.post(f"{COGITO_HTTP}/task", json={"agent": aid, "text": f"reject {tid}" if tid else "reject"},
                                  headers=cogito_headers("reject"))
                log_ev(aid, "🧑‍💼 中止前先駁回了待審批的操作")
            r = await cl.post(f"{COGITO_HTTP}/task", json={"agent": aid, "text": "/stop"},
                              headers={"Authorization": f"Bearer {COGITO_HTTP_TOKEN}"})
    except httpx.HTTPError as e:
        return f"（cogito 連不上：{type(e).__name__}——畫面收掉了，但沒叫停它）"
    if r.status_code != 202:
        return f"（cogito 回 {r.status_code}——畫面收掉了，但沒叫停它）"
    return "——已通知 cogito，它會在目前這一步跑完後停下"


def approve_hint(verb: str, err: str) -> str:
    """核准送不出去時，把【後果】跟【出路】講出來。

    只講「連不上」不夠：使用者會以為再按一次就好，但 agent 那邊正阻塞著，逾時後會
    自動拒絕——跟他按的相反。而卡刻意留著（收掉會讓人以為高危操作已經授權），
    所以要順便告訴他怎麼脫身。
    """
    if verb != "approve":
        return err
    return (f"{err}——這個核准【沒有送到】agent 那邊，它會等到逾時自動拒絕。"
            "卡留著不收（收掉會看起來像已經批准了）；要現在結束就按駁回或中止。")


async def tell_cogito_reject(aid: str, task_id: str | None = None) -> str:
    """把駁回轉給 cogito（best-effort）。回一句「實際發生了什麼」。

    帶任務 ID：只駁回這一張。cogito 收到不帶 ID 的 reject 會把整個頻道的待審一起處理。"""
    if not COGITO_HTTP:
        return "（未設 COGITO_HTTP——畫面收掉了，agent 那邊會等到逾時自動拒絕）"
    try:
        async with httpx.AsyncClient(timeout=5) as cl:
            r = await cl.post(f"{COGITO_HTTP}/task", json={"agent": aid, "text": f"reject {task_id}" if task_id else "reject"},
                              headers=cogito_headers("reject"))
    except httpx.HTTPError as e:
        return f"（cogito 連不上：{type(e).__name__}——agent 那邊會等到逾時自動拒絕，結果一樣）"
    if r.status_code != 202:
        return f"（cogito 回 {r.status_code}——agent 那邊會等到逾時自動拒絕，結果一樣）"
    return ""


async def adjourn(parent: str) -> None:
    """散會：把還站在白板前的人請回自己位子。

    會議中刻意【不】在每個人交件時就送他回位（那樣白板前永遠只有一兩個人，看起來不像
    在開會）。代價是散場要有人喊——就是這裡。

    ⚠ 何時喊：開會那一輪收工（停下來問老闆要不要開工），或老闆說開工之後的第一則事件——跟 in_meeting() 同一條判準。
    以前是「板子一寫好就散」：主持人一開始就先寫板子，會議在畫面上只活十幾秒（2026-11-02 回報），所以改成照流程。
    """
    if parent != KANBAN:
        return
    for aid, spot in list(occupied.items()):
        if spot in MEET_SPOTS and (desk := WORK_DESK.get(aid)):
            await goto(aid, desk)
            # 散會＝解除忙碌。交過件的人在會議期間是刻意留在 busy 的（否則生活迴圈會
            # 把他從座位上帶走），所以【解除的責任在這裡】——漏掉的話他回到工位後就
            # 再也不會被生活迴圈碰到，也不會被挑去支援，等於變成一尊雕像。
            busy.discard(aid)
            sub_since.pop(aid, None)
    await focus([], CAM_MEETING)   # 散會＝這段沒事了，鏡頭回基態全景


def meet_spot() -> str:
    """挑一個沒人佔的會議室座位；都滿了就退回白板前（擠一點也比不去好）。

    六個座位對上六個人設，正常不會滿。退路留著是因為「沒位子就不去開會」在畫面上
    看不出來——那個人會留在工位打字，跟沒被派到一模一樣。"""
    taken = set(occupied.values())
    return next((s for s in MEET_SPOTS if s not in taken), BOARD)


def pick_sub_npc(parent: str, name: str) -> str | None:
    free = [x for x in npcs() if in_pool(x) and x != parent and x not in busy]   # 看板沒有身體，不能被派去支援
    # 先用人名對名冊，再退回角色表。
    # kanban 頻道的具名 agent 用的是【人名】（小美、老徐…），SUB_NPC 那張表收的卻是【角色名】
    # （planner、implementer…）。只查角色表的話「派給小美」會落到隨便一個閒著的人身上——
    # 於是板子寫「👤 小美」、畫面上走過去的是阿海，兩邊各說各話。
    # 本人正忙就仍然退回別人代打：演出可以換角，但不能停演。
    by_name = npc_by_name(name)
    cand = by_name or SUB_NPC.get(name)
    # 兩套命名空間錯位是這個 bug 藏最久的原因：SUB_NPC 收的是【角色名】（implementer…），
    # 但 cogito 的具名 agent 是【人名】的檔案。主持人拿角色名當 agent_type 時，橋這邊照樣
    # 對得到一個 NPC（畫面完全正常），cogito 那邊卻載不到人設——於是「派給專員」變成
    # 「派給沒有人設的探路者」，而且完全看不出來。實測：指名小美與阿哲，實際跑的是小美與小葵。
    # 判準是【有沒有人設】而不是【橋認不認得】。
    if name and by_name is None:
        print(f"⚠ 委派用的 agent_type「{name}」不是員工姓名——cogito 那邊載不到人設，"
              f"實際跑的是沒有人設的探路者（守則要求用人名，如「小美」）")
    if cand in free:
        return cand
    # 會議中第二輪再點同一個人：他交過件後刻意留在 busy（不然生活迴圈會把他帶走），但人還坐在會議室、手上沒別的委派
    # ——就是他本人，不找別人代打。以前會換成另一個閒著的人：會議室坐了六個人，小樺頂著小美的意見發言（2026-11-03 實跑）。
    if (cand and parent == KANBAN and in_meeting(parent) and occupied.get(cand) in MEET_SPOTS
            and sub_parent(cand) is None and in_pool(cand)):
        return cand
    return free[0] if free else None


def sub_parent(npc: str) -> str | None:
    """這個 NPC 現在在支援誰（主 agent）；沒在支援回 None。"""
    return next((k[0] for k, q in sub_active.items() if npc in q), None)


def take_sub(parent: str, name: str, sub_id: str = "") -> str | None:
    """交件時取出演那個子 agent 的 NPC：有 id 就取那一個，沒有（或對不上）照舊按名字 FIFO。"""
    queue = sub_active.get((parent, name)) or []
    npc = sub_ids.pop((parent, sub_id), None) if sub_id else None
    if npc not in queue:
        npc = queue[0] if queue else None
    if npc is not None:
        queue.remove(npc)
        for key in [k for k, v in sub_ids.items() if v == npc and k[0] == parent]:
            sub_ids.pop(key, None)
    if not queue:
        sub_active.pop((parent, name), None)
    return npc


async def finish_sub(parent: str, name: str, ok: bool, detail: str, sub_id: str = "") -> bool:
    """收掉一張委派卡：主 agent 回位、支援者解除忙碌、關卡、冒泡、記錄。
    找不到對應的人就回 False（沒開成卡，交給呼叫端退回主 agent 冒泡）。

    兩條路徑共用：同步 spawn 的 result，以及 background spawn 之後 subagent_await 的收件。
    先前只有前者，於是背景派工的卡片是靠【啟動回執】關掉的——關錯了時機。
    """
    npc = take_sub(parent, name, sub_id)
    if npc is None:
        return False
    # 交付戲：收件【成功】時，支援者面向站在自己桌邊的主 agent 把成果遞出去——
    # 要在主 agent 動身回位【之前】演，先走人再遞是對著空氣遞。不用走位、不等抵達回報：
    # 人本來就在對的位置上（委派起手式：主 agent 走到 DESK_SIDE、支援者坐自己工位）。
    # 失敗不遞（沒有東西可交）；主持人（kanban）沒有身體，遞給空氣也免了。
    if ok and parent != KANBAN and not in_meeting(parent):
        await pose(npc, GIFT_TOWARD.get(npc, "gift_right"))
        await asyncio.sleep(GIFT_HOLD)
    elif not ok:
        # 失敗沒有東西可交——但也不能什麼都沒發生：支援者閃紅一下，再被叫回座位
        await pose(npc, hurt_of(npc))
        await asyncio.sleep(HURT_HOLD)
    if desk := WORK_DESK.get(parent):   # 交接完主 agent 回自己位子繼續
        await goto(parent, desk)
    # 支援者也要回位子——但【開會中不散會】。
    #
    # 前半是為了「別卡在走道」加的（規劃類被派到白板前，交完件沒人叫他走）。
    # 後半是實測補的：會議中三個人交件時間錯開，一交件就各自回位，白板前永遠只有
    # 一兩個人，看起來完全不像在開會（回報：「沒有明顯站立開會的感覺」）。
    # 一個人講完話不代表會議結束了——散會是整場的事，收在 kanban 收工那裡做。
    #
    # ⚠ busy 也要一起判斷，不能只判斷「送不送回工位」。生活迴圈是
    # `while a.id in busy: sleep()`——一被釋放它就接管，在 idle 間隔內隨機發一個
    # move_to，人就自己從會議室走掉了。實測回報：「有的 agent 會提前自行離開」。
    # 先前只擋了「回工位」那半，等於留在座位上但沒人管，下一個 tick 照樣被帶走。
    if not in_meeting(parent):
        if npc_desk := WORK_DESK.get(npc):
            await goto(npc, npc_desk)
        busy.discard(npc)
        sub_since.pop(npc, None)   # 留著＝watchdog 仍在計時，會議卡死也有兜底
    notify("roster")
    close_card(npc, "ok" if ok else "error")
    card = last_report.get(npc)
    if card:
        card["report"] = detail
    mark = "✔ 回報：" if ok else "✗ 失敗："
    # 會議中交件＝這個人發言：把他意見的第一句冒在頭上，大家輪流講（像生活對話那樣），會議才看得出在談什麼。
    # 以前只冒「✓ 回報完成」，誰說了什麼只在工作串裡（2026-11-02 回報：看不到 agent 在辦公室的互動）。
    said = gist(detail) if ok and in_meeting(parent) else ""
    await bubble(npc, said or ("✓ 回報完成" if ok else "⚠ 回報出錯了"))
    # 子 agent 的最後一段話多半已經以 msg 串流進這張卡（CLI 轉發子 agent 文字；cogito 的 [Subagent] msg 亦然），
    # 交件再整段貼一次就是同一段話出現兩次（實際回報：「訊息重疊」）。已在卡上的只留一行收件標記。
    head = detail.strip()[:40]
    streamed = bool(head) and card is not None and any(str(e.get("text", "")).strip()[:40] == head for e in card.get("events", []))
    log_ev(npc, f"{mark}（全文如上一則）" if streamed else f"{mark}{detail[:200]}")
    agents[npc].remember("完成了委派工作" if ok else "委派的工作失敗了")
    return True


GIST_MAX = 24   # 頭上文字框 8 字一行、最多三行


def gist(text: str) -> str:
    """一段意見的第一句：去掉 Markdown 記號與「結論：」這類標頭，取到第一個句號，太長就截。"""
    for line in str(text or "").splitlines():
        if line.lstrip().startswith(("#", "|", "```")):   # 標題、表格、程式碼區塊不是一句話
            continue
        if re.fullmatch(r"\s*(?:[-*]\s*)?(?:\d+\.\s*)?\*\*[^*]+\*\*\s*[:：]?\s*", line):   # 「**1. 被說服的**」這種小標（實跑踩到）
            continue
        t = re.sub(r"^[>\-*\s0-9.]+", "", line)
        t = re.sub(r"[*`_]", "", t).strip()
        t = re.sub(r"^(結論|總結|摘要|重點|我的意見|意見)\s*[:：]\s*", "", t)
        if t:
            t = re.split(r"(?<=[。！？!?])", t, maxsplit=1)[0].strip()
            return t if len(t) <= GIST_MAX else t[:GIST_MAX - 1] + "…"
    return ""


SUB_TASK_MAX = 60


def sub_task_text(detail: str) -> str:
    """派工時寫的工作說明 → 一行給人看（Claude Code：Agent 的 description；cogito：spawn_subagent 的參數 JSON）。
    以前畫面上只寫人名——「🤝 委派給 小美：小美」「支援看板：小美」——看不出派了什麼工（2026-11-07 回報）。"""
    t = str(detail or "").strip()
    try:
        d = json.loads(t)
        if isinstance(d, dict):
            t = str(d.get("description") or d.get("task_prompt") or d.get("prompt") or d.get("task") or "")
    except ValueError:
        pass
    line = next((x.strip() for x in t.splitlines() if x.strip()), "")
    return line if len(line) <= SUB_TASK_MAX else line[:SUB_TASK_MAX - 1] + "…"


async def project_sub(parent: str, kind: str, label: str, detail: str, sub_id: str = "") -> bool:
    """子 agent 事件分流；回傳 True＝已投影完畢（主流程不再處理）。"""
    spawn = SPAWN_RE.match(label)
    if spawn:
        name = spawn.group(1) or ""  # 無名子 agent（探路者）兩側都正規化成 ""
        shown = name or "探路者"
        if kind == "tool":  # 委派上工
            npc = pick_sub_npc(parent, name)
            if npc is None:
                return False  # 沒人有空：主 agent 頭上冒泡就好
            sub_active.setdefault((parent, name), []).append(npc)
            if sub_id:
                sub_ids[(parent, sub_id)] = npc
            busy.add(npc)
            sub_since[npc] = time.monotonic()
            notify("roster")
            what = sub_task_text(detail) or shown   # 派了什麼工（說不出來才退回人名）
            child = report_card(npc, f"支援{agents[parent].name}：{what}")
            child["origin"], child["from"] = "委派", parent
            # 開會中就進會議室入座，否則各自回工位。
            # 這一行是「會議室」的全部——投影的差異只有【去哪裡】，因為真實世界的差異也只有這個：
            # 會議階段大家在會議室談，上板之後各自回位子做事。
            # 規劃類的活也在白板前做（不佔工位，讓「這是在想、不是在寫」看得出來）。
            spot = ((occupied[npc] if occupied.get(npc) in MEET_SPOTS else meet_spot()) if in_meeting(parent)   # 已經坐在會議室就原位
                    else BOARD if name in ("planner", "correctness")
                    else WORK_DESK.get(npc))
            if spot:
                await goto(npc, spot)
            if spot in MEET_SPOTS:   # 開會＝多人聚集，鏡頭帶過去（同級裡多人贏單點）
                await focus([a for a, sp in occupied.items() if sp in MEET_SPOTS], CAM_MEETING)
            elif spot:
                await focus([npc], CAM_DISPATCH)   # 剛派工
            if side := DESK_SIDE.get(npc):   # 主 agent 走到對方桌邊站著看
                await goto(parent, side)
            await bubble(parent, "→ 交辦")
            await bubble(npc, f"📋 {what}" if len(what) <= GIST_MAX - 2 else f"📋 {what[:GIST_MAX - 3]}…")   # 頭上就看得到接了什麼工
            # 委派事件掛上子卡引用 → 主任務串裡直接看得到對方在做什麼
            log_ev(parent, f"🤝 委派給 {agents[npc].name}：{what}",
                   sub={"agent": npc, "id": child["id"]})
            log_ev(npc, f"📋 支援{agents[parent].name}：{what}")
            agents[npc].remember(f"接下{agents[parent].name}委派的工作「{what}」")
            return True
        if kind in ("result", "error"):  # 委派收工
            # background=true 只是【啟動】成功，不是交件。卡片繼續開著、人繼續忙，
            # 真正的收件在 subagent_await 的結果那裡（見下面 AWAIT 分支）。
            if BG_ACK_RE.match(detail or ""):
                return True
            return await finish_sub(parent, name, kind == "result", detail, sub_id)
        return True  # spawn 的其他事件不投影

    # subagent_await 的結果＝背景子 agent 的【真正】交件。一次可能收好幾個人，
    # 逐行對人設名收；還在跑的（🟢）不收——它只是這次沒等到，卡片要繼續開著。
    #
    # ⚠ 每張卡只放【自己那一段】。整包塞進去的話，三個人的卡片會寫著一模一樣的內容，
    # 而且開頭是「背景子 agent bg-1 [老徐]：✅ 已完成」這種收件格式——那是給主持人看的
    # 訊息標頭，不是那個人的意見。實測踩過：老徐的卡片上是三人份的原始輸出。
    if label.startswith("subagent_await") and kind == "result":
        done = False
        hits = list(BG_DONE_RE.finditer(detail or ""))
        for i, m in enumerate(hits):
            if m.group(2) == "🟢":
                continue
            # 這一段＝從本行結尾到下一個標頭（或全文結尾）
            end = hits[i + 1].start() if i + 1 < len(hits) else len(detail)
            # 標頭行是「…：✅ 已完成」，成果從【下一行】才開始。失敗那種
            # （「⚪ 已結束（失敗：…）」）整句都在同一行、沒有換行，就整句留著。
            seg = detail[m.end():end]
            own = (seg.split("\n", 1)[1] if "\n" in seg else seg).strip() or m.group(0)
            # 一則通知只交一個人（CLI 的 task_notification）時帶著 id；cogito 一次收好幾個人，照名字
            if await finish_sub(parent, m.group(1), m.group(2) == "✅", own, sub_id if len(hits) == 1 else ""):
                done = True
        return done
    sub = SUB_RE.match(label)
    if sub:
        queue = sub_active.get((parent, sub.group(1) or "")) or []
        if not queue:
            return False  # 沒開成卡：退回主 agent 帶小名冒泡
        npc = sub_ids.get((parent, sub_id)) if sub_id else None
        if npc not in queue:
            npc = queue[0]    # 沒有 id（cogito）：同名並行時分不出是哪個兄弟送來的，一律掛第一個（見 sub_active 的說明）
        sub_since[npc] = time.monotonic()   # 有動靜：逾時保險從這裡重新計時（#14）
        stripped = SUB_RE.sub("", label)
        text = office_bubble(kind, stripped)
        if text:
            await bubble(npc, text, collapsible=kind == "tool")
        line = tl_text(kind, stripped, detail)
        if line:
            log_ev(npc, line)
        return True
    return False


# Slack/Telegram 常駐派工（cogito chatbot Core）：事件的 agent 是頻道 id（"slack:C123"）
# 而非 persona id。未知 id 動態指派一個閒置 NPC，黏性映射——同頻道固定同員工，橋重啟才重配。
conv_npc: dict[str, str] = {}  # 頻道 id -> persona id

# 工作紀錄按「任務卡」組織：每位 NPC 一串歷史卡（最多 20 張），每張卡自帶事件串。
# last_report 指向進行中/最新的那張。刻意不隨 Unity 斷線清掉——工作紀錄比連線長壽。
last_report: dict[str, dict] = {}
history: dict[str, deque] = {}   # aid -> deque[任務卡]
MAX_CARD_EVENTS = 150            # 單卡事件上限（工具連發截舊保新）


_card_seq = 0  # 任務卡編號：委派事件用它把子卡掛回主任務串（跨員工引用）


def report_card(aid: str, task: str, workdir: str = "") -> dict:
    global _card_seq
    _card_seq += 1
    card = {"id": _card_seq, "task_id": _card_seq, "task": task, "status": "working", "report": "",
            "workdir": workdir,  # cogito 該會話的工作目錄——產出落在哪，看板直接標出來
            # day：卡片會跨天累積，只有 HH:MM 分不出「這是哪一天做的」（實際踩到）。
            # 不改 at 的格式——Unity 的報告面板與既有卡都吃它。
            "day": time.strftime("%Y-%m-%d"),
            "events": [], "at": time.strftime("%H:%M"), "end": ""}
    history.setdefault(aid, deque(maxlen=20)).append(card)
    last_report[aid] = card
    return card


def link_cards(prev: dict, card: dict) -> None:
    """同一件事的下一次執行接在前一次後面（Paperclip 比較筆記第一批）：任務＝一串執行。
    task_id 沿用第一次那張的卡號；prev／next 讓工作串前後跳得過去。續跑、重試、換引擎都走這裡。"""
    card["task_id"] = prev.get("task_id", prev["id"])
    card["prev"] = prev["id"]
    prev["next"] = card["id"]


def supersede_card(card: dict) -> None:
    """續跑接手舊卡：它與名下沒回報的委派卡都改標「已被續跑接手」。那不是失敗，是行程被砍掉的
    殘影——留著一片紅字失聯，會讓人以為工作真的斷在那裡沒人接。"""
    targets = [card]
    for e in card["events"]:
        ref = e.get("sub")
        child = find_card(ref["agent"], ref["id"]) if ref else None
        if child:
            targets.append(child)  # 子 agent 活在主 agent 的 run 裡，主的死了它必然也死了
    for c in targets:
        if c["status"] in ("working", "lost"):
            c["status"] = "superseded"
            c["end"] = c["end"] or time.strftime("%H:%M")


def hold_start(aid: str, task: asyncio.Task) -> None:
    """派出去到開卡之間占住這個人（見 starting）。開卡（start 事件）就放；行程根本沒開成卡也會在任務結束時放。"""
    starting[aid] = task
    task.add_done_callback(lambda t: starting.pop(aid, None) if starting.get(aid) is t else None)


def close_card(aid: str, status: str) -> None:
    card = last_report.get(aid)
    if card and card["status"] == "working":
        card["status"] = status
        card["end"] = time.strftime("%H:%M")


# ── SSE 推播（失效通知模式）：只推「誰變了」，畫面收到再回抓既有 API——
# 單一資料權威（GET endpoints），不維護第二條全量資料路徑。
subscribers: set[asyncio.Queue] = set()
_dirty = False  # 有狀態變更待落地（存檔器每 2 秒巡）


def notify(kind: str, aid: str = "", alert: str = "") -> None:
    """alert＝要提示音的事件（approval／done／error）。刻意只有三種：使用者不會盯著畫面，
    但也不該每個工具呼叫都叮一聲——那跟沒有聲音一樣沒有資訊量。"""
    global _dirty
    _dirty = True  # 所有狀態變更都會走到 notify——持久化搭同一班車
    ev = {"type": kind, "id": aid}
    if alert:
        ev["alert"] = alert
    for q in list(subscribers):
        if q.qsize() < 100:  # 塞爆代表客戶端死了，丟事件等它斷線清理
            q.put_nowait(ev)


CHAT_MARK = "💬"   # /office/chat 那條路會帶這個前綴；/office/event(msg) 不帶


TURN_QUIET = 12.0                       # 距上一則事件超過這麼久，那段空白才值得標「思考中」
last_ev_at: dict[str, float] = {}       # aid -> 最後一則事件的時間（monotonic）

NOTE_MARK = "🧑‍💼 老闆交辦："
NOTE_MAX = 4000   # 老闆的原話寄放多長（工作串要看得到全文；貼一整份文件進來也不至於撐爆狀態檔）


def note_body(note: str) -> str:
    """剝掉「老闆交辦：」前綴，只留老闆真正說的那句話。"""
    return note.removeprefix(NOTE_MARK).strip()


def boss_note(text: str) -> str:
    return NOTE_MARK + (text[:NOTE_MAX] + f"…（後略；全文 {len(text)} 字已交給員工）" if len(text) > NOTE_MAX else text)


def full_said(title: str, note: str | None) -> str:
    """卡片標題是老闆原話截出來的（三個引擎都截 80 字：CLI／Codex 的 text[:80]、cogito 的 TruncRunes 80＋…）。
    工作串的「接到任務」那行改放全文——貼一段多行需求進來，畫面上只剩第一行的前 80 字，看起來就像只貼進一行
    （2026-11-05 回報）。標題不是原話的開頭（續跑、cogito 改寫過）就照標題。"""
    body = note_body(note) if note and note.startswith(NOTE_MARK) else ""
    head = title.strip().removesuffix("…").strip()
    return body if head and len(body) > len(head) and body.startswith(head) else title


def body_of(text: str) -> str:
    """去掉投影用的前綴符號，只留內容——同一句話經不同路徑會帶不同前綴（💬 / 無）。"""
    return text.lstrip("💬 ").strip()


_SIG_DROP = str.maketrans("", "", "*#`|-—_> \t\n\r：:，,。.（）()「」【】")


def sig(text: str, n: int = 40) -> str:
    """內容指紋：抽掉所有排版符號與空白，只留「說了什麼」。

    為什麼不能直接比文字：cogito 會【針對平台改寫排版】——同一段話，chat 那條路送
    `**🟢 收尾類**` ＋ ``` 程式碼區塊，event 那條送 `## 🟢 收尾類` ＋ markdown 表格。
    實測那兩份在第 44 個字就分岔，比前綴永遠比不出來（我原本假設兩邊文字相同，那個假設是錯的）。
    去掉排版之後剩下的字才是同一份。
    """
    return body_of(text).translate(_SIG_DROP)[:n]


def dup_of_last(aid: str, text: str) -> bool:
    """這段文字是不是同一則訊息走【另一條路】又送了一次。

    規則刻意精準：內容相同【而且前綴狀態不同】（一個帶 💬、一個不帶）才算重複。
    那正是兩條路徑雙胞胎的指紋——`/office/chat` 帶 💬，`/office/event(msg)` 不帶。

    先前用「長度超過 60 才去重」當門檻，短訊息（實測踩到一句 38 字的）就漏掉了。
    長度門檻本來就是錯的抽象：它想擋的是「✓ bash」「第 5 輪」那種會正常重複的記號，
    但那些兩邊都不帶 💬，用前綴狀態就分得乾淨，跟長短無關。

    兩條路的排版改寫與長度都可能不同，所以比【正規化後的前綴】（sig）而不是整段。
    """
    card = last_report.get(aid)
    if not card or not card.get("events"):
        return False
    mine, is_chat = sig(text), text.lstrip().startswith(CHAT_MARK)
    if len(mine) < 12:               # 指紋太短（「✓ bash」之類）無從分辨，交給前綴狀態就好
        return False
    for ev in card["events"][-3:]:   # 只看最近幾則：更早的同句話是真的又說了一次
        prev = ev.get("text", "")
        if prev.lstrip().startswith(CHAT_MARK) == is_chat:
            continue                 # 前綴狀態一樣＝同一條路來的，那是真的重複發言
        if sig(prev) == mine:
            return True
    return False


def log_ev(aid: str, text: str, sub: dict | None = None) -> None:
    """sub＝{agent, id}：這是一則委派事件，前端在此處內嵌對方的子任務卡。

    去重擋在這裡而不是某一條呼叫路徑上：同一則助理訊息會經 /office/chat 與 /office/event(msg)
    兩條路送來，先前只擋了「chat 比對既有事件」單一方向——先到的是 chat 時，後到的 msg 照樣
    寫進去，畫面上還是兩份。擋在共用入口才沒有方向問題（也不必每個新來源記得自己擋）。"""
    if sub is None and dup_of_last(aid, text):
        return
    card = last_report.get(aid)
    if card is None:   # 沒有任何卡可掛（例：全新員工的第一則系統訊息）→ 開一張雜記卡。
        card = report_card(aid, "（雜項）")
        card["status"] = "note"   # 它不是任務，別掛「進行中」——那會永遠轉下去
    last_ev_at[aid] = time.monotonic()   # 給回合標記判斷「這段空白是不是真的」
    ev: dict = {"at": time.strftime("%H:%M:%S"), "text": text}
    if sub:
        ev["sub"] = sub
    card["events"].append(ev)
    if len(card["events"]) > MAX_CARD_EVENTS:
        del card["events"][0]
    notify("agent", aid)


# 寫檔工具的參數就是產出本身：拆成「檔名 + 程式碼區塊」，比一行 JSON 好讀得多。
# 副檔名對應 markdown 圍欄的語言標籤；沒列到的就不標（區塊照樣是等寬可捲的）。
# 兩個引擎的寫檔工具名不同。以前兩處同名，後定義的 CLI 那組把這組蓋掉——cogito 的寫檔一直沒排成程式碼區塊。
COGITO_WRITE_TOOLS = {"write_file", "edit_file"}
CLI_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}   # 被擋＝交付物很可能沒落地
LANGS = {"py": "python", "js": "javascript", "ts": "typescript", "go": "go", "sh": "bash",
         "html": "html", "css": "css", "json": "json", "yaml": "yaml", "yml": "yaml",
         "md": "markdown", "sql": "sql", "cs": "csharp", "rs": "rust", "java": "java"}
WRITE_BODY_MAX = 2000   # 與 cogito 端的 writeArgsMax 對齊；超長只顯示前段


def write_tool_text(label: str, detail: str) -> str | None:
    """write_file/edit_file 的參數 → 「▸ write_file · 檔名」＋程式碼區塊。解不開就回 None 走原路。"""
    try:
        args = json.loads(detail)
    except ValueError:
        return None      # 被截斷的 JSON 解不開很正常（超長檔案）——退回原本那行，不要吞掉事件
    if not isinstance(args, dict):
        return None
    path = args.get("path") or args.get("file") or args.get("file_path") or ""
    body = args.get("content") or args.get("new_string") or args.get("new") or ""
    if not isinstance(body, str) or not body.strip():
        return None
    lang = LANGS.get(path.rsplit(".", 1)[-1].lower(), "") if "." in path else ""
    body = body[:WRITE_BODY_MAX] + ("\n…（內容過長，只顯示前段）" if len(body) > WRITE_BODY_MAX else "")
    head = f"▸ {label}" + (f" · {path}" if path else "")
    return f"{head}\n```{lang}\n{body}\n```"


def tl_text(kind: str, label: str, detail: str) -> str | None:
    """事件 → 時間軸一行；None＝不記（think/turn）。

    這裡是「dashboard 看得到、辦公室看不到」的主要漏斗（實際回報：對照 run view 才發現
    工作串訊息不完整，常不知道下一步怎麼操作）——所以原則改成：**cogito 已經替每種
    事件截好長度（msg 8000/result 400/tool 120），橋不再二次剪裁**。二次剪裁砍掉的
    正好是 agent 放在訊息尾巴的行動指示（「下一步需要你確認 X」）。
    """
    if kind == "tool":
        if label in COGITO_WRITE_TOOLS | CLI_WRITE_TOOLS and detail:
            if (block := write_tool_text(label, detail)) is not None:
                return block
        return f"▸ {label}" + (f"｜{detail}" if detail else "")
    if kind == "result":
        # 先前只畫「✓ 工具名」——cogito 明明帶了結果預覽，被整個丟掉；
        # dashboard 有 160 字預覽，工作串 0 字，落差就是這樣來的。
        return f"✓ {label}" + (f"｜{detail}" if detail else "")
    if kind == "error":
        return f"✗ {label}" + (f"：{detail}" if detail else "")
    if kind == "msg":
        return label  # 全文入卡。去重（sig）比正規化前 40 字、卡片事件數有上限，放寬安全
    return None


# ── 驗收（Paperclip 比較筆記第二批）：「跑完了」≠「交付被接受」。
# 橋從事件流順手記下產出的證據——寫了哪些檔、有沒有跑測試、測試過了沒——收工時有產出的卡進「待驗收」，
# 通過與否只有老闆說了算。
EVIDENCE_WRITE = COGITO_WRITE_TOOLS | CLI_WRITE_TOOLS | {"file_change", "apply_patch"}   # 後兩個是 Codex
SHELL_TOOLS = {"bash", "Bash", "shell", "exec_command"}
TEST_RE = re.compile(r"\b(pytest|go test|cargo test|(npm|yarn|pnpm|bun)( run)? test|jest|vitest|unittest|make test"
                     r"|test_\w+\.py|\w+_test\.(py|go))\b")
PATH_RE = re.compile(r'"(?:file_path|notebook_path|path|file)"\s*:\s*"([^"]+)"')   # 寫檔參數常被截斷，JSON 解不開也要撈得到檔名
FAIL_RE = re.compile(r"\b[1-9]\d* (failed|errors?)\b|\bFAIL(ED)?\b|^panic:", re.M)
WRITES_MAX = 50
pending_test: set[str] = set()   # 剛送出測試指令、還在等結果的人


def note_evidence(aid: str, kind: str, label: str, detail: str) -> None:
    card = last_report.get(aid)
    if not card or card.get("status") != "working" or aid in chat_mode:
        return
    name = SUB_RE.sub("", label)   # 子 agent 寫的檔也是這張卡的產出
    if kind == "tool" and name in EVIDENCE_WRITE:
        wd = str(card.get("workdir") or "").rstrip("/") + "/"
        w = card.setdefault("writes", [])
        for p in PATH_RE.findall(detail):
            if (p := p.removeprefix(wd)) not in w and len(w) < WRITES_MAX:
                w.append(p)
    elif name in SHELL_TOOLS:
        if kind == "tool":
            if TEST_RE.search(detail):
                pending_test.add(aid)
                card["tests"] = "ran"
        elif aid in pending_test:
            # ponytail: 認「下一個 shell 結果」＝測試的結果；平行跑兩個 shell 可能配錯，要準就改按 tool_use_id 配對
            pending_test.discard(aid)
            card["tests"] = "failed" if kind == "error" or FAIL_RE.search(detail) else "passed"


def settle_verdict(aid: str, card: dict, run: dict | None = None) -> None:
    """收工（ok）時結算驗收，呼叫端只在 ok 時叫。有產出才進待驗收，附上證據；不自動通過——測試綠燈也不代表做對了老闆要的東西。
    沒有產出（查資料、回答問題）就沒東西可驗，不掛。run＝班表任務的那筆（有 deliver 設定就驗報表在不在）。"""
    if card.get("verdict"):
        return
    ev: list[dict] = []
    if w := card.get("writes"):
        ev.append({"kind": "files", "state": "ok", "text": f"寫了 {len(w)} 個檔：" + "、".join(w[:5]) + ("…" if len(w) > 5 else "")})
    wd = str(card.get("workdir") or "")
    # ponytail: 同步跑 git（本機幾十毫秒）；真的遇到卡住的 repo 會卡住事件迴圈，到時改 asyncio.to_thread
    if CHANNELS_DIR and workdir_ok(wd) and (lens := git_lens(Path(wd), CHANNELS_DIR / f"office_{aid}")) and lens.get("total"):
        ev.append({"kind": "git", "state": "ok", "text": f"{lens['repo']}（{lens['branch'] or '?'}）："
                   f"{lens.get('stat') or str(lens['total']) + ' 個檔有變動'}，{lens.get('commits', 0)} 個 commit"})
    if run and isinstance(spec := run["job"].get("deliver"), dict) and spec.get("file"):
        path, why = deliver_path(aid, run["job"], run["started"])
        ev.append({"kind": "deliver", "state": "ok" if path else "fail", "text": f"報表 {path.name} 已產出" if path else why})
    if not ev:
        return
    t = card.get("tests")
    ev.append({"kind": "tests", "state": {"passed": "ok", "failed": "fail"}.get(t, "unverified"),
               "text": {"passed": "測試通過", "failed": "最後一次測試沒過", "ran": "跑了測試，沒等到結果"}.get(t, "沒看到跑測試——未驗證")})
    card["verdict"], card["evidence"] = "pending", ev


def resolve_npc(ext: str) -> str | None:
    if ext in agents:  # claw-cli 直接指名 persona，原路
        return ext
    if ext.startswith("office:") and ext.split(":", 1)[1] in agents:
        return ext.split(":", 1)[1]  # Web 外殼派工：conv 就是指名的員工
    if ext in conv_npc:
        return conv_npc[ext]
    free = [x for x in npcs() if in_pool(x) and x not in busy and x not in conv_npc.values()]
    if not free:
        return None  # 全員有主：事件丟棄（辦公室演不了，任務本身照跑）
    conv_npc[ext] = free[0]
    print(f"🪪 頻道 {ext} 指派給 {agents[free[0]].name}（{free[0]}）")
    return free[0]


@app.post("/office/event")
async def office_event(ev: dict):
    kind, label = ev.get("kind", ""), ev.get("label", "")
    aid = resolve_npc(ev.get("agent", ""))
    if aid is None:  # Unity 不在線也照收：時間軸/報告卡是資料面，投影指令會自動 no-op
        return {"ok": False, "error": "沒有可指派的 NPC"}
    a = agents[aid]
    # 重送去重：事件帶 eid（唯一 id）時，同一個 eid 只算一次——不重複開卡、不重複記用量。沒帶的照舊。
    if eid := str(ev.get("eid") or ""):
        seen = seen_eids.setdefault(aid, deque(maxlen=512))
        if eid in seen:
            return {"ok": True, "dup": True}
        seen.append(eid)
    # 過期事件（稽核筆記 P0）：CLI／Codex 的事件帶著它那次執行的卡號。對不上現在這張卡＝那次執行早就被中止
    # 或取代了，老闆已經派了新的——舊的 done 以前會把新卡關成「異常結束」。一律不投影、不改卡。
    # cogito 與外部 claw-cli 不帶 run（協定還沒有），照舊。
    run = ev.get("run")
    cur = last_report.get(aid) or {}
    if run is not None and kind != "start" and cur.get("run", cur.get("id")) != run:
        print(f"ℹ {a.name} 收到過期事件（{kind}，屬於卡 {run}），略過——那次執行已被中止或取代")
        return {"ok": True, "stale": True}

    # 板子一寫好就散會——會議結束的時刻是「結論定案」，不是整個任務做完。
    # 沒有「board.json 被建立」這種事件可以掛，所以每則看板事件順手檢查一次：
    # 還有人站在白板前、但板子已經出來了＝該散了。判斷便宜（一次 exists），而且是自癒的
    # ——漏掉一次，下一則事件會補上。
    if aid == KANBAN and not in_meeting(KANBAN):
        await adjourn(KANBAN)

    if aid in work_last or kind == "start":  # 上工中任何事件（含 think/turn）都算心跳
        work_last[aid] = time.monotonic()
    if kind == "start":
        task_start[aid] = time.time()       # 牆鐘：要跟檔案 mtime 比
    last_work[aid] = time.monotonic()  # 有事件＝這位還在做事，重新計算「閒多久」
    await wake(aid)                    # 睡著的被叫醒：狀態與頭上的 zZ 一起收（下一輪恢復正常走動）
    # 額度警示：有實質進展就表示不再卡著額度了，收掉紅燈（warn 留到收工——「快滿了」還是真的）
    if kind in ("tool", "result") and rate_state.get(aid) == "alert":
        rate_state.pop(aid, None)
        await sync_emote(aid)

    if kind in ("result", "error") and "notebooklm" in label and AUTH_FAIL_RE["notebooklm"].search(str(ev.get("detail") or "")):
        note_auth_failure("notebooklm", aid, str(ev.get("detail") or ""))   # 員工送 NotebookLM 撞到登入過期：提示馬上掛

    if kind in ("start", "tool", "result", "error"):   # 有實質進展（think/turn 不算）
        last_tool[aid] = time.monotonic()
        if aid in watering:            # 卡住的人有進展了：回位子繼續
            watering.discard(aid)
            await sync_emote(aid)
            if desk := WORK_DESK.get(aid):
                await goto(aid, desk)

    if kind == "error":
        await focus([aid], CAM_FAILURE)   # 出事了，鏡頭過去

    if kind in ("tool", "result", "error"):   # 要在 project_sub 之前：子 agent 的事件在那裡就被接走了
        note_evidence(aid, kind, label, str(ev.get("detail") or ""))
    if await project_sub(aid, kind, label, ev.get("detail", ""), str(ev.get("sub_id") or "")):
        return {"ok": True}

    # 審批逾時（自動拒絕）後工作恢復：人還杵在老闆房門口，看到工具事件就自己回工位
    if kind == "tool" and aid not in pending_approval and occupied.get(aid) == BOSS_DOOR:
        if desk := WORK_DESK.get(aid):
            await goto(aid, desk)

    # 出錯投影：整身閃紅一下。先前 error 只有鏡頭推過去，身體毫無反應——出錯是任務裡
    # 最該看得見的一刻。只認主 agent 自己的事件（子 agent 失敗在 finish_sub 那條演）。
    if kind == "error" and aid in busy and not SUB_RE.match(label):
        await pose(aid, hurt_of(aid))

    # 閱讀投影：讀類工具 → 低頭看書；換到非讀類工具（或出錯）→ 放下書坐回去。
    # 只認主 agent 自己的事件（[Subagent:…] 前綴是別人的手，project_sub 沒接走的才會到這）。
    if kind == "tool" and aid in busy and not SUB_RE.match(label):
        if READ_RE.match(label):
            if aid not in reading:
                reading.add(aid)
                await pose(aid, "book")
        elif aid in reading:
            reading.discard(aid)
            await pose(aid, SIT_AT.get(aid, "sit_up"))
    elif kind == "error" and aid in reading:
        reading.discard(aid)
        await pose(aid, SIT_AT.get(aid, "sit_up"))

    chatting = aid in chat_mode  # 這一輪是閒聊：不開卡、不走位、不冒任務泡
    asking = False               # 這一輪是追問：照樣開卡（花費、產出、帳本都要記），但不演「接到任務／▶ 開工」
    if kind == "start":
        busy.add(aid)
        starting.pop(aid, None)  # 卡開了：從這裡起由 busy 接手守門
        stopped.discard(aid)   # 新任務＝上一次中止翻篇，別讓它吃掉這張卡的收尾
        pending_test.discard(aid)   # 上一件沒等到的測試結果，別記到這件頭上
        notify("roster")
        said = await intent(label)
        if said == "chat" and last_report.get(aid):
            # 閒聊（「nice job」「辛苦了」）不是任務：不開卡、不起身走工位，
            # 只在目前這張卡的串裡記一句對話——回一句問候卻被當成新任務很怪。
            chat_mode.add(aid)
            chatting = True
            if ev.get("run"):   # 閒聊不開卡、話記在目前這張：這一段對話的事件（帶新的 run）也要認得這張卡
                last_report[aid]["run"] = str(ev["run"])
            await pose(aid, "face_down")   # 有人在跟他講話：轉頭面向鏡頭（原本背對）
            # CLI／Codex 派工時一律寄放了原話（閒聊判斷在這裡才做）：收走，別掛到下一張卡上
            log_ev(aid, f"💬 老闆：{full_said(label, pending_note.pop(aid, None))}")
        else:
            # 斷點續跑：cogito 送的 prompt 是那句系統提示，拿它當卡片標題沒人看得懂做過什麼。
            # 沿用上一張未完成卡的任務名，才接得回中斷前那條工作串。
            task = label
            prev = None
            asking = (said == "ask" and aid not in sched_running and aid not in pending_resume
                      and not label.startswith(RESUME_NUDGE_PREFIX))
            if label.startswith(RESUME_NUDGE_PREFIX):
                prev = next((t for t in reversed(history.get(aid, []))
                             if t["status"] in ("working", "lost", "superseded")
                             and not t["task"].startswith(RESUME_NUDGE_PREFIX)), None)  # 舊格式的續跑卡跳過
                task = ("🔄 續跑：" + prev["task"].removeprefix("🔄 續跑：")) if prev else "🔄 續跑上次中斷的任務"
                if prev:
                    supersede_card(prev)
            # start 的 detail＝工作目錄。照記（卡上要顯示產出落在哪），但拿來讀檔、列目錄、開資料夾之前一律過 workdir_ok——
            # 邊界放在【用的那一刻】，狀態檔裡的舊卡、偽造的事件都一樣擋得住（2026-09-17 安全稽核 High #6）
            go = kanban_go(aid, label)   # 要在 pending_resume 被取走之前判斷（接著做沿用被接那一輪的階段）
            card = report_card(aid, task, ev.get("detail", ""))
            if aid == KANBAN:
                card["phase"] = "exec" if go else "plan"
                # 新的一輪會議開始時，上一輪已經全部完成的板子自動封存：留著的話主持人會直接覆寫它，
                # 面板上也會先看到舊題目（2026-11-02 實跑：舊板子被拿來「換成這一題」）
                if not go and not label.startswith(RESUME_NUDGE_PREFIX) and (f := board_file()) and board_finished(f):
                    log_ev(aid, f"🗂 上一輪的板子已全部完成，自動封存為 {archive_board(f)}")
            # 老闆按了「接著做」：接在指定那張後面（沒在 RESUME_WINDOW 內開工就作廢，別黏到不相干的下一件）
            if (pr := pending_resume.pop(aid, None)) and time.monotonic() - pr[1] < RESUME_WINDOW:
                prev = find_card(aid, pr[0]) or prev
                if prev and prev is not card:
                    supersede_card(prev)   # 還開著／失聯的舊卡由這張接手；中止、出錯的照原樣留著
            if prev and prev is not card:
                link_cards(prev, card)
            if ev.get("run"):
                card["run"] = str(ev["run"])   # 引擎自帶的執行 id（cogito）；CLI／Codex 用卡號本身
            # 回溯的鑰匙：哪個引擎、哪條 session、幾點開始。有了它，卡片才連得到完整紀錄。
            card["engine"] = str(ev.get("engine") or ENGINE_COGITO)
            if ev.get("effort"):
                card["effort"] = str(ev["effort"])[:10]   # 這一次用的思考力度（卡上跟模型並排顯示）
            card["session"] = str(ev.get("session") or f"office_{aid}")   # cogito：一個頻道一條 session
            card["ts"] = time.time()
            audit("task.start", aid, card=card["id"], engine=card["engine"], session=card["session"],
                  task=task[:200], scheduled=aid in sched_running,
                  job=str(((sched_running.get(aid) or {}).get("job") or {}).get("name") or ""))   # 班表效率量表按這個分組
            note = pending_note.pop(aid, None)
            # 追問不是一件新工作：記成老闆說的那句話，員工接著回就好（2026-10-21 回報：每句都「接到任務」很死板）
            shown = full_said(task, note)
            log_ev(aid, f"💬 老闆：{shown}" if asking else f"📋 接到任務：{shown}")
            if aid == KANBAN and go and (plan := board_assignments()):   # 開工：先把誰做哪張攤出來
                log_ev(aid, plan)
            # 派工那行掛回它要開始的任務。但【內容相同就不重覆記】——多數情況下卡片標題
            # 就是老闆那句話，兩行並排只是同一段文字說兩次。只有續跑（標題被換成「🔄 續跑：」）
            # 或 cogito 改寫過任務名時，這行才帶來新資訊。
            # 來源記在卡上（任務看板要用）：寄放的那行知道是誰派的——內容跟標題一樣時它不會寫進卡上，
            # 所以不能事後掃事件猜；事件也有 150 則上限，長任務最早那幾行會被截掉。
            card["origin"] = ("班表" if aid in sched_running or (note or "").startswith("🗓 班表任務")
                              else "老闆" if (note or "").startswith(NOTE_MARK) else card.get("origin", ""))
            if note and note_body(note)[:40] != task.strip()[:40]:
                log_ev(aid, note)
            if desk := WORK_DESK.get(aid):
                await goto(aid, desk)
            a.remember(f"老闆問我「{label}」" if asking else f"接到工作任務「{label}」，開始上工",
                       imp=4 if asking else 6, kind="work")
    elif kind == "turn":
        # 回合標記【只在真的安靜時】才記。它原本的用途是填補長考的空白——兩次工具呼叫之間
        # 如果什麼都沒有，看起來像 agent 掛了。但每輪都印就變成另一種噪音：使用者看到的是
        # 一連串「第 N 輪」夾在有內容的事件中間，而「第幾輪」對他毫無意義（實際回報）。
        # 只有距離上一則事件超過 TURN_QUIET 秒，那段空白才是真的，這行才有資訊。
        quiet = time.monotonic() - last_ev_at.get(aid, 0.0)
        if aid not in chat_mode and last_report.get(aid) and quiet > TURN_QUIET:
            log_ev(aid, f"⋯ 思考中（第 {label} 輪）")
    elif kind == "msg":
        card = last_report.get(aid) or report_card(aid, "（橋重啟，任務開頭沒記到）")
        if aid not in chat_mode:  # 閒聊的回話不覆蓋任務的報告全文
            card["report"] = label
        # 全文入時間軸（原本砍到 200 字）。agent 的行動指示常在訊息【尾巴】——「板子開好了，
        # 下一步需要你回覆 X」——砍掉的正好是那段（實際回報：對照 dashboard 才發現訊息不完整，
        # 常不知道下一步怎麼操作）。card["report"] 只留最後一則，中間輪次的全文只有這裡。
        log_ev(aid, label)
    elif kind == "done":  # 收工：釋放主 agent＋名下委派卡，回歸 idle
        # cost 是 cogito 算好的【真實】花費（協定：0/未知不送）。只認正數——
        # 沒有數字就什麼都不顯示，寧可空白也不畫 $0.0000 假裝免費。
        cost = ev.get("cost")
        if not isinstance(cost, (int, float)) or isinstance(cost, bool) or cost <= 0:
            cost = None
        if label == "stopped" and aid not in stopped and str(ev.get("detail") or "").startswith(STOP_ECHO):
            # 「office 送來的 /stop」＝【橋自己】剛才送去的中止（只有橋會往 cogito 的 office 平台送 /stop）。
            # 這時人卻不在 stopped 裡＝那次中止早就收好了、老闆已經派了新任務，這筆是舊任務晚到的回音
            # （cogito 不帶 run id，事件跨 reporter 不保序）。以前它被當成「有人在 cogito 頻道按了中止」，
            # 把新任務一起殺掉（稽核筆記 P0）。橋要停新任務一定先走 force_stop，那時人就在 stopped 裡，不會落到這裡。
            print(f"ℹ {a.name} 收到舊任務晚到的中止回音，略過（新卡 {(last_report.get(aid) or {}).get('id')} 照常進行）")
            return {"ok": True, "stale": True}
        if label == "stopped" and aid not in stopped:
            # 在 cogito 頻道按的 /stop：橋到收工這一刻才聽說。先前它被當成一筆「context canceled」失敗，
            # 帳本沒有中止紀錄（2026-09-23 查核）。照網頁按的一樣收卡、落帳，再走下面的停妥。
            audit("task.stopped", aid, by="cogito", engine=ENGINE_COGITO, note=str(ev.get("detail") or "")[:200],
                  last_tool=last_tool_call(aid))
            await force_stop(aid, "（在 cogito 頻道按的）")
        # 使用者按過中止：卡已經收好了。這裡再走一次會把報告蓋成「CLI 異常結束
        # （退出碼 -9）」——那個 -9 是【我們自己砍的】，把它寫成異常等於自己騙自己，
        # 而且會再叮一聲、再記一行「任務中斷」，跟上一行自相矛盾。
        # 但這一筆本身要留痕：按下中止≠真的停了（cogito 要等當下那一步跑完、CLI 行程要真的死透），
        # 先前它被整筆吞掉，工作串與帳本都看不出到底停了沒、停之前燒了多少。
        if aid in stopped:
            stopped.discard(aid)
            sched_running.pop(aid, None)   # 老闆中止的班表任務不交付——沒有東西可交
            release_work(aid)
            detail = str(ev.get("detail") or "")
            log_ev(aid, "■ 已停妥" + (f"：{detail}" if detail else "") + (f"（${cost:.4f}）" if cost else ""))
            c0 = last_report.get(aid) or {}
            audit("task.done", aid, card=c0.get("id"), label="stopped", cost=cost, detail=detail[:300], engine=c0.get("engine"))
            return {"ok": True}
        if chatting and (desk := WORK_DESK.get(aid)):
            await goto(aid, desk)   # 閒聊結束：轉回去繼續坐著（move_to 會清掉轉頭的姿勢）
        chat_mode.discard(aid)
        if not chatting:  # 閒聊不改任務卡狀態（那張卡早就完成了）
            # 驗收結算放在關卡【之前】：它要跑 git，放在關卡與放人之間，外面就會看到「卡已完成、人還在忙」
            if label == "ok" and (c1 := last_report.get(aid)) and c1["status"] == "working":
                settle_verdict(aid, c1, sched_running.get(aid))   # 徽章在下面的 sync_emote 一起換
            close_card(aid, "ok" if label == "ok" else "error")
            card = last_report.get(aid)
            if card and label != "ok" and ev.get("detail"):
                card["report"] = card["report"] or ev["detail"]
                if card.get("engine") == ENGINE_CLI and AUTH_FAIL_RE["claude"].search(str(ev["detail"])):
                    note_auth_failure("claude", aid, str(ev["detail"]))
            if card and cost:
                card["cost"] = cost  # **card 攤平：report / history 自動帶到外殼
            # 主 agent 實際跑的模型。沒有它，花費就沒有分母——$0.0231 是 haiku 跑十輪
            # 還是 opus 跑兩輪？看不出來。子 agent 各自的模型不在這裡（見協定說明）。
            if card and (mu := ev.get("model")):
                card["model"] = str(mu)[:60]
            # 這筆花費的【單價】是估的（該模型沒登記定價）。token 是真的、單價是猜的，
            # 差幾倍都可能——不標的話，估計值長得跟實價一模一樣。
            if card and cost and ev.get("cost_est"):
                card["cost_est"] = True
            if card and isinstance(ev.get("usage"), dict):
                card["usage"] = {k: int(v) for k, v in ev["usage"].items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
            if card and isinstance(ev.get("api_equiv"), (int, float)) and not isinstance(ev.get("api_equiv"), bool) and ev["api_equiv"] > 0:
                card["api_equiv"] = float(ev["api_equiv"])
        clear_approval(aid, next_card=False)  # 任務結束，殘留審批卡（逾時自動拒絕）與排隊的一併收掉
        rate_state.pop(aid, None)
        refresh_proposed(aid)   # 這一刻剛跑完 consolidate 的話，提案就是現在多出來的
        await sync_emote(aid)
        await adjourn(aid)               # 散會：把還站在白板前的人請回位子
        if aid in reading:               # 收工放下書（done 不一定伴隨走位，姿勢要顯式還原）
            reading.discard(aid)
            await pose(aid, SIT_AT.get(aid, "sit_up"))
        release_work(aid)
        if not chatting:
            notify("agent", aid, alert="done" if label == "ok" else "error")
            paid = f"（${cost:.4f}）" if cost else ""  # 中斷也標——燒掉的錢不因失敗就不見
            log_ev(aid, ("✔ 任務完成" if label == "ok" else "✗ 任務中斷") + paid)
            t0 = (card or {}).get("task", "")
            a.remember((f"完成了工作任務「{t0}」" if label == "ok" else f"工作任務「{t0}」中斷了"), imp=6, kind="work")
            c0 = card or {}
            audit("task.done", aid, card=c0.get("id"), label=label, cost=cost, detail=str(ev.get("detail") or "")[:300],
                  engine=c0.get("engine"), model=c0.get("model"), cost_est=True if (cost and c0.get("cost_est")) else None,
                  usage=c0.get("usage"), api_equiv=c0.get("api_equiv"))
            if run := sched_running.pop(aid, None):   # 班表任務：收工就交付；留痕掛在剛關掉的這張卡上
                asyncio.create_task(deliver_job(aid, run["job"], label, run["started"]))
    else:
        # 一般事件進時間軸（fallback 的 [Subagent:名] 前綴轉小名，跟泡泡一致）
        lbl = label
        m = SUB_RE.match(lbl)
        if m:
            lbl = f"{m.group(1) or '手下'}·{SUB_RE.sub('', lbl)}"
        line = tl_text(kind, lbl, ev.get("detail", ""))
        if line:
            log_ev(aid, line)
        if kind == "error" and str(ev.get("detail", "")).startswith(POLICY_DENY_PREFIXES):
            # cogito guard 的 Deny／無人值守拒絕只印在它的 stdout；橋這裡是唯一會落帳的地方
            audit("policy.denied", aid, tool=str(label)[:60], reason=str(ev.get("detail", ""))[:300], engine=ENGINE_COGITO)

    # 閒聊：接到/收工不是任務事件，不冒泡；回話（msg）照樣冒——那是員工在回應老闆
    text = None if ((chatting and kind in ("start", "done")) or (asking and kind == "start")) else office_bubble(kind, label)
    if text:
        await bubble(aid, text, collapsible=kind == "tool")
    return {"ok": True}


@app.get("/office/report/{aid}")
def office_report(aid: str):
    """Unity/Web 點員工查看最近一次任務的報告卡。status: working/ok/error/lost。"""
    card = last_report.get(aid)
    if not card:
        return {"ok": False, "error": "這位員工還沒有工作紀錄"}
    name = agents[aid].name if aid in agents else aid
    left = None
    if aid in approval_at:   # 剩餘秒數在橋算：瀏覽器的時鐘跟橋不一定同步，倒數基準只能有一份
        total = approval_meta.get(aid, {}).get("timeout_s", 300)
        left = max(0, int(total - (time.time() - approval_at[aid])))
    return {"ok": True, "agent": aid, "name": name, **card,
            "approval": pending_approval.get(aid, ""),
            "approval_meta": approval_meta.get(aid),
            "approval_permit": approval_permit(aid),   # 非空＝可以「以後都准」，外殼把整條規則秀出來
            "approval_left": left,
        "approval_queued": len(approval_backlog.get(aid, [])),   # 排隊中的下一張：外殼提示「還有 N 張」
            "approval_from": approval_from(aid),  # 非空＝要回該平台核准，外殼不給按鈕
            "timeline": card["events"],  # Unity ReportViewer 相容：最新卡的事件串
            "history": [with_subcards(t) for t in history.get(aid, [])]}


def find_card(agent: str, cid: int) -> dict | None:
    return next((t for t in history.get(agent, []) if t.get("id") == cid), None)


def with_subcards(card: dict) -> dict:
    """把委派事件的子卡展開進主任務串——一條串就看得到「誰把工作分給誰、對方做了什麼」。"""
    out = dict(card)
    out["events"] = []
    for e in card["events"]:
        ev = dict(e)
        ref = ev.pop("sub", None)
        child = find_card(ref["agent"], ref["id"]) if ref else None
        if child:
            ev["subcard"] = {**child, "agent": ref["agent"],
                             "name": agents[ref["agent"]].name if ref["agent"] in agents else ref["agent"]}
        out["events"].append(ev)
    return out


# ── Web 派工與回訊（cogito 的 office 平台，cmd/claw 設 COGITO_HTTP_ADDR/TOKEN 開啟）────
COGITO_HTTP = os.environ.get("COGITO_HTTP", "")          # cogito HTTP 入口，如 http://localhost:8787
COGITO_HTTP_TOKEN = os.environ.get("COGITO_HTTP_TOKEN", "")
# 審批用的【第二把】鑰匙。cogito 把派工權與審批權分開：approve/reject 要帶 X-Approver-Token 才以
# 審批身分進去，否則以派工者身分送進去會被 isAdmin 擋下。沒設就等於這個外殼沒有審批權——
# 按核准會得到 cogito 的「🚫 只有管理員可以 approve/reject」，那是真話，不是 bug。
COGITO_HTTP_APPROVER_TOKEN = os.environ.get("COGITO_HTTP_APPROVER_TOKEN", "")


def cogito_headers(text: str = "") -> dict:
    """送 cogito 的標頭。approve/reject 才帶審批鑰匙——派工不帶，兩把鑰匙各開一扇門。"""
    h = {"Authorization": f"Bearer {COGITO_HTTP_TOKEN}"}
    verb = text.strip().split()[0].lower() if text.strip() else ""
    if verb in ("approve", "reject") and COGITO_HTTP_APPROVER_TOKEN:
        h["X-Approver-Token"] = COGITO_HTTP_APPROVER_TOKEN
    return h
APPROVAL_PREFIX = "⚠️ *高危操作審批請求*"                  # chatbot approval.go 的卡片開頭
RESUME_NUDGE_PREFIX = "[系統] 先前因暫時性錯誤"            # core.go resumeNudge：斷點續跑的系統提示
PROGRESS_PREFIXES = ("🤔", "🛠️", "✅ *執行成功*", "⚠️ *執行報錯*")  # OfficeReporter 已投影過，去重
pending_approval: dict[str, str] = {}  # npc id -> 待審批卡文字（shell 顯示核准/駁回按鈕）
# 審批卡只認【結構化欄位】（稽核 #10）：cogito 的 approval.go 與橋自己的 /office/permission 送卡時帶
# {"approval": {tool, params, task_id, timeout_s}}。以前看文字開頭是不是審批標頭——但模型的回覆走同一個
# /office/chat，它只要以那行字開頭就能偽造一張：響警示、進收件匣、NPC 走到老闆房門口、遮住真正在等的那張。
# 模型只控制得了 text，生不出這個欄位。順帶不必再從文字解析 ID（以前要防參數裡藏一行假的任務 ID）。
approval_meta: dict[str, dict] = {}   # npc id -> {tool, params, task_id, timeout_s}
approval_at: dict[str, float] = {}    # npc id -> 收卡的牆鐘時間（倒數的起點）
# 同一個人的第二張以後的卡（稽核 #5）。cogito 一輪會平行跑好幾個工具呼叫，危險的每個各開一張卡；
# 以前新卡直接蓋掉舊卡——舊的那張在 cogito 那邊還在等，畫面上卻沒了，一句不帶 ID 的 approve 就全部放行。
# 現在一次只顯示一張、其餘排隊，處理完一張才輪下一張。
approval_backlog: dict[str, list[dict]] = {}   # npc id -> [{"agent": 來源會話, "text": 卡片原文, "approval": 結構化欄位}]


def approval_fields(ev: dict) -> dict | None:
    """一則出訊帶的審批欄位；沒有（或不像樣）就是 None——那就不是審批，長得再像也一樣。"""
    a = ev.get("approval")
    if not isinstance(a, dict) or not str(a.get("task_id") or "").strip():
        return None
    try:
        timeout = int(a.get("timeout_s") or 300)
    except (TypeError, ValueError):
        timeout = 300
    return {"tool": str(a.get("tool") or "?"), "params": str(a.get("params") or ""),
            "task_id": str(a["task_id"]).strip(), "timeout_s": max(1, timeout)}


def clear_approval(aid: str, next_card: bool = True) -> None:
    """收審批卡（四份狀態一起收——漏一份就是下一個「卡收了倒數還在跑」的 bug）。

    next_card：這張處理完了，排隊的下一張接著顯示。任務結束或中止時傳 False——整件事都沒了，
    排著的卡在上游也跟著失效，留著只會出現一張永遠按不掉的幽靈卡。"""
    pending_approval.pop(aid, None)
    approval_src.pop(aid, None)
    approval_meta.pop(aid, None)
    approval_at.pop(aid, None)
    if not next_card:
        approval_backlog.pop(aid, None)
    elif q := approval_backlog.get(aid):
        nxt = q.pop(0)
        if not q:
            approval_backlog.pop(aid, None)
        try:
            asyncio.get_running_loop().create_task(office_chat(nxt))
        except RuntimeError:   # 沒有事件迴圈（例：狀態復原時）：放回去，下一次有人處理時再輪
            approval_backlog.setdefault(aid, []).insert(0, nxt)
pending_resume: dict[str, tuple[int, float]] = {}   # npc id -> (要接著做的卡號, 按下的時間)
seen_eids: dict[str, deque] = {}      # npc id -> 最近收過的事件 eid（重送去重）
stopped: set[str] = set()             # 剛被使用者按中止的人——收尾事件到達時別再喊一次「中斷」
pending_note: dict[str, str] = {}     # npc id -> 等下一張任務卡開出來才掛上去的「老闆交辦」
# npc id -> 這張審批來自哪個頻道（office:p17 / slack:C999…）。非 office 來源只能回原平台核准：
# cogito 的審批是 ResolveByChannel 按頻道解析的，而這裡的 approve 一律送往 office:pXX，
# 送過去只會得到「當前沒有待審批的操作」，卡卻已經收掉——看起來像批准成功，其實對方還在等逾時。
approval_src: dict[str, str] = {}
PLATFORM_NAME = {"slack": "Slack", "telegram": "Telegram", "office": "",
                 # COGITO_USER_LINK 把跨平台私訊歸一成 user:<canonical> 時，來源就只剩這個前綴，
                 # 已經看不出是 Slack 還是 TG——寫成「原平台」比讓畫面出現「請回 user 核准」好。
                 "user": "原平台"}


def approval_from(aid: str) -> str:
    """回傳審批來源平台的顯示名；空字串＝office 本地，可以直接按核准。"""
    plat = approval_src.get(aid, "office").split(":", 1)[0]
    return PLATFORM_NAME.get(plat, plat)


@app.post("/office/focus")
async def office_focus(ev: dict):
    """老闆手動聚焦：點誰就把鏡頭鎖在誰身上，空的＝解鎖回基態。

    這是優先級階梯的最高級，而且【只有他能解】——正在讀某個人的工作串時，
    鏡頭被別的事件搶走比不動更煩，那叫打斷。鎖與解鎖的紀律在 Unity 的 CameraDirector，
    橋只負責把「老闆現在在看誰」這件事送過去。
    """
    # 看板【是】一個 agent，但沒有身體——focus 會把它濾掉。所以這裡要一起判斷，
    # 否則會回報 locked=true 而鏡頭其實框不到任何人，兩邊說法不一致。
    aid = resolve_npc(ev.get("agent", "") or "")
    who = [aid] if aid and aid != KANBAN else []
    await focus(who, CAM_MANUAL)
    return {"ok": True, "locked": bool(who)}


@app.post("/office/chat")
async def office_chat(ev: dict):
    """cogito office 平台的出訊（審批卡/完成/失敗訊息）→ 時間軸；進度類已由事件流投影，濾掉。"""
    text = (ev.get("text") or "").strip()
    aid = resolve_npc(ev.get("agent", ""))
    if aid is None or not text:
        return {"ok": False}
    if text.startswith(PROGRESS_PREFIXES):
        return {"ok": True}
    meta = approval_fields(ev)
    if meta is None and text.startswith(APPROVAL_PREFIX):
        # 長得像審批卡、卻沒有結構化欄位：模型的輸出（或還沒更新的 cogito）。照一般訊息顯示——不開卡、不響、不走位
        log_ev(aid, "⚠ 這則訊息長得像審批卡，但不是審批（沒有審批欄位）——照一般訊息顯示、沒有開卡。"
                    "若是 cogito 真的在等審批，代表 claw 還沒重編")
        audit("approval.spoofed", aid, source=ev.get("agent", ""), text=text[:300])
    if meta and aid in pending_approval:
        seen = {(approval_meta.get(aid) or {}).get("task_id")} | \
               {(approval_fields(q) or {}).get("task_id") for q in approval_backlog.get(aid, [])}
        if meta["task_id"] in seen:
            return {"ok": True}   # 同一張卡從兩條路送來（office 平台＋鏡像），不重複排——顯示中的與排隊中的都算
        approval_backlog.setdefault(aid, []).append({"agent": ev.get("agent", ""), "text": text, "approval": meta})
        audit("approval.asked", aid, tool=meta["tool"], params=meta["params"][:300], task_id=meta["task_id"],
              source=ev.get("agent", ""), queued=len(approval_backlog[aid]),
              engine=proc_engine(aid) if aid in cli_procs else ENGINE_COGITO)
        log_ev(aid, f"⚠ 又一個操作在等審批（排第 {len(approval_backlog[aid])} 張）——前一張處理完才會顯示，一次決定一張")
        notify("roster", aid, alert="approval")
        return {"ok": True, "queued": len(approval_backlog[aid])}
    if meta:
        pending_approval[aid] = text
        approval_src[aid] = ev.get("agent", "")
        approval_meta[aid] = meta
        approval_at[aid] = time.time()
        m = approval_meta.get(aid) or {}
        audit("approval.asked", aid, tool=m.get("tool"), params=str(m.get("params") or "")[:300], task_id=m.get("task_id"),
              source=approval_src.get(aid, ""), engine=proc_engine(aid) if aid in cli_procs else ENGINE_COGITO)
        # 等審批也算工作中：不標 busy 的話生活 idle 迴圈會把罰站走位蓋掉
        busy.add(aid)
        work_last[aid] = time.monotonic()
        notify("roster", aid, alert="approval")   # 最需要抬頭的一件事：有人在等你決定
        await sync_emote(aid)                    # 頭上掛倒數：站在老闆房門口的人在等【你】
        asyncio.create_task(tick_approval(aid))  # 之後每過一格自己往前推
        await focus([aid], CAM_DECISION)          # 也是鏡頭的最高非手動級：球在老闆手上
        # 走到老闆房門口站著等（門口真的有人在等就原地等，不擠）。
        # 球在別人手上：講電話，不是站著發呆——但姿勢必須【走到之後】才擺，否則被走路動畫蓋掉。
        #
        # 「有沒有人佔著」要問【現在誰真的在等審批】，不能查 occupied：那張表只會被同一個人的
        # 下一次走位覆蓋，從不釋放。只要有誰的任務在門口失聯/逾時，他就永遠佔著那個點，
        # 之後每一個要過去的人都被幽靈擋住——實際踩到：HITL 觸發了，人卻完全沒動。
        crowded = any(a != aid and occupied.get(a) == BOSS_DOOR for a in pending_approval)
        if not crowded:
            asyncio.create_task(goto_then_pose(aid, BOSS_DOOR, "phone"))
        else:
            await pose(aid, "phone")   # 原地等：沒有走位，就不必等抵達
        await bubble(aid, "⚠ 等待審批")
    log_ev(aid, f"💬 {text}")   # 全文入卡（與 msg 路對齊）；重複由 log_ev 統一擋（同一則訊息會走兩條路送來）
    return {"ok": True}


# 能力清單（工具／技能）：問 cogito 本人，不在橋這邊寫死——工具是按頻道組裝的
# （MCP、背景任務、自我進化都是條件式掛載），寫死的表遲早跟現實不符。
#
# 這是【全員共用】的清單，不是某個人的屬性：工具在各頻道各自 rooted 到自己的工作目錄，
# 但掛上的是同一組；技能更是全 bot 讀同一份 .claw/skills。所以挑任一位員工去問即可。
# 快取到行程結束：同一個 bot 跑著的期間清單不會變。
_caps_cache: dict | None = None
_caps_at: float = 0.0
# 能力會變（cogito 加掛 MCP、換技能）。永久快取的話，改了設定卻要重啟整個橋才看得到
# ——那正是「畫面說的跟事實不同」。五分鐘：夠短到改完泡杯咖啡回來就對了，
# 又不會讓每次開頁都打一次 cogito。
CAPS_TTL = 300.0


def cli_caps_reply() -> dict | None:
    """CLI 回報過的能力（來自最近一次 system/init）。沒跑過就回 None——不假裝知道。

    刻意標 source＝哪個引擎、什麼時候收到的：cogito 與 CLI 的工具集完全不同
    （前者是 read_file/bash/spawn_subagent…，後者是 Read/Edit/Task…），
    混在一起而不說清楚，比沒有更誤導。
    """
    if not cli_caps.get("tools"):
        return None
    name = agents[cli_caps["agent"]].name if cli_caps.get("agent") in agents else cli_caps.get("agent", "")
    return {"ok": True, "tools": cli_caps["tools"], "skills": cli_caps.get("skills") or [],
            "mcp": cli_caps.get("mcp") or [],
            "source": f"Claude Code CLI（{name} 於 {cli_caps.get('at', '')} 回報）"}


@app.get("/office/proposed/{aid}")
def office_proposed(aid: str):
    """這位員工待審的記憶提案。編號跟 cogito 的 `memory list` 一致（見 parse_proposed）。"""
    if aid not in agents:
        return {"ok": False, "error": "沒有這位員工"}
    return {"ok": True, "agent": aid, "name": agents[aid].name,
            "items": parse_proposed(aid),
            # 沒有 cogito 就【放行不了】——先講清楚，別讓人按了才發現。
            "can_apply": bool(COGITO_HTTP)}


@app.post("/office/proposed/{aid}")
async def office_proposed_act(aid: str, d: dict):
    """放行／丟棄提案。實際動作【轉給 cogito 執行】，橋不自己搬檔案。

    為什麼不自己做：放行不只是把那行搬走——cogito 那邊還要寫進 .claw/memory/、
    處理 UPDATE/DELETE 的樂觀鎖比對、記自動放行的撤回窗。在這裡重寫一份，兩邊遲早
    對不上，而對不上的後果是【改錯或刪錯既有記憶】。橋只做它該做的：把人的決定送過去。
    """
    verb = str(d.get("verb") or "")
    if verb not in ("apply", "reject"):
        return {"ok": False, "error": "verb 只能是 apply 或 reject"}
    if aid not in agents:
        return {"ok": False, "error": "沒有這位員工"}
    nums = [int(n) for n in (d.get("nums") or []) if str(n).isdigit()]
    parse_proposed_before = parse_proposed(aid)   # 送出去之後就讀不到了（cogito 會把那幾條搬走）
    total = len(parse_proposed_before)
    if bad := [n for n in nums if not 1 <= n <= total]:
        return {"ok": False, "error": f"編號超出範圍（現有 1–{total}）：{bad}"}
    if not COGITO_HTTP:
        return {"ok": False, "error": "未設 COGITO_HTTP——提案存在 cogito 的工作區，"
                                      "只有它能放行。這裡改不了。"}
    cmd = f"{verb} memory" + ("".join(f" {n}" for n in nums) if nums else "")
    try:
        async with httpx.AsyncClient(timeout=10) as cl:
            r = await cl.post(f"{COGITO_HTTP}/task", json={"agent": aid, "text": cmd},
                              headers={"Authorization": f"Bearer {COGITO_HTTP_TOKEN}"})
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"cogito 連不上（{type(e).__name__}）——一條都沒動"}
    if r.status_code != 202:
        return {"ok": False, "error": f"cogito 回 {r.status_code}：{r.text[:120]}——一條都沒動"}
    # cogito 是非同步收下的（202），檔案不會在這一刻就改好。刻意【不】立刻回報新數字：
    # 現在讀到的還是舊的，回一個「還沒變」的數字看起來像沒生效。等下一輪 sweep 對齊。
    # 帶上提案內容：光寫「放行了第 3 條」，事後對不回那條變成哪個記憶檔（資料留存說明書第 6 類）。
    # 檔名要等 cogito 寫完才有，由 sweep_memory() 補記。
    picked = [it for it in (parse_proposed_before or []) if not nums or it["n"] in nums]
    what = "；".join(f"{it['n']}. {it['text'][:60]}" for it in picked[:5]) or ("第 " + "、".join(map(str, nums)) if nums else "全部")
    log_ev(aid, f"🧑‍💼 老闆{'放行' if verb == 'apply' else '丟棄'}了記憶提案（{what}）")
    audit("memory." + verb, aid, items=[it["text"][:200] for it in picked], nums=nums or "全部")
    return {"ok": True, "sent": cmd}


@app.get("/office/caps")
async def office_caps(agent: str = ""):
    """帶 agent＝回答「這位員工這一刻派工會用到什麼」：引擎逐件事選了之後，全員一份的清單
    只回答得了「cogito 有什麼」。走 CLI 的人問 cogito 的清單，答的是另一個世界。"""
    global _caps_cache, _caps_at
    if agent in agents and engine_of(agent) == ENGINE_CLI:
        return cli_caps_reply() or {"ok": False, "error": f"{agents[agent].name} 走 CLI 引擎，但 CLI 還沒回報過能力（跑過一次任務就有）"}
    if _caps_cache and time.time() - _caps_at < CAPS_TTL:
        return _caps_cache
    # CLI 模式的能力來自 CLI 自己（init 事件帶的工具/技能/MCP）。cogito 沒開時它就是唯一
    # 的來源——先前一律問 cogito，於是純 CLI 用法下面板只剩「取不到能力清單」，
    # 看起來像「這個模式沒有能力」，實際上它有 184 個工具。
    if not COGITO_HTTP:
        return cli_caps_reply() or {"ok": False, "error": "未設 COGITO_HTTP——問不到 cogito 的能力清單"}
    probe = next(iter(agents), "")   # 清單全員相同，隨便挑一位當探針
    try:
        async with httpx.AsyncClient(timeout=5) as cl:
            r = await cl.get(f"{COGITO_HTTP}/capabilities", params={"agent": probe},
                             headers={"Authorization": f"Bearer {COGITO_HTTP_TOKEN}"})
        r.raise_for_status()
        d = r.json()
    except (httpx.HTTPError, ValueError) as e:
        # cogito 連不上：先給上一份好的（過期也照給——稍舊的清單遠比空白有用）。
        # 問的是【走 cogito 的某個人】時，不能再退到 CLI 的清單充數——他派工會進 cogito，那邊沒開，
        # 給他看 CLI 的 250 個工具等於說「他能用這些」，實際上他現在什麼都做不了。明講。
        if agent in agents:
            return _caps_cache or {"ok": False, "error": f"{agents[agent].name} 走 cogito 引擎，但 cogito 入口連不上（{type(e).__name__}）——現在派給他會失敗"}
        # 全員清單（沒指定人）：退到 CLI 回報的，最後才是一句錯誤。
        return _caps_cache or cli_caps_reply() or {
            "ok": False, "error": f"取不到能力清單：{type(e).__name__}"}
    # mcp：外部 MCP 工具不個別註冊（cogito 只掛 mcp_call_tool／mcp_describe_tool 兩個閘道），
    # 所以清單得從 gateway 的目錄另外拿——否則看板上只看得到兩個閘道，看不出實際掛了什麼。
    _caps_cache = {"ok": True, "tools": d.get("tools") or [], "skills": d.get("skills") or [],
                   "mcp": d.get("mcp") or [], "source": f"cogito（{time.strftime('%H:%M')} 更新）"}
    _caps_at = time.time()
    return _caps_cache


@app.get("/office/profile/{aid}")
def office_profile(aid: str):
    """點名冊看「這位員工是誰」：persona 欄位 + 同名 .md 的角色設定（soul）。
    單一事實來源是 backend/personas/——畫面只是把它讀出來，不另存一份。"""
    a = agents.get(aid)
    if a is None:
        return {"ok": False, "error": "查無此員工"}
    soul = persona_md(aid)
    return {"ok": True, "id": aid, **{k: a.persona.get(k, "") for k in
            ("name", "role", "team", "personality", "style", "habits")},
            "soul": soul.read_text(encoding="utf-8") if soul.exists() else "",
            "schedule": schedule_of(aid),   # 班表是這個人的一部分：誰有例行工作、什麼時候、送去哪
            "permits": (p := load_prefs())["permits"].get(aid, []), "feedback": p["feedback"].get(aid, []),
            "memory": memory_usage(aid)}   # 自己那份自動記憶：幾則、索引離載入上限多遠


# ── 團隊設定 API（docs/team-setup.md）─────────────────────────────────────────
TEAM_FIELDS = ("name", "team", "role", "personality", "style", "habits", "engine", "model", "slug", "ask")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def member_payload(p: dict, body: str) -> dict:
    return {**{k: str(p.get(k) or "") for k in TEAM_FIELDS}, "readonly": bool(p.get("readonly")),
            "sub_roles": [str(r) for r in p.get("sub_roles") or []], "md": body}


def team_meta() -> dict:
    try:
        return yaml.safe_load((TEAM_DIR / "team.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


@app.get("/office/team")
def office_team():
    """精靈與「團隊設定」讀這個：8 個工位、每個坐了誰（沒坐人＝未啟用）。"""
    return {"ok": True, "configured": bool(npcs()), "template": team_meta().get("template"),
            "slots": [{"id": sid, "label": s.get("label", sid), "fixed": bool(s.get("fixed")),
                       "pool": s.get("pool", True) is not False,
                       "member": member_payload(agents[sid].persona, persona_body(sid)) if sid in npcs() else None}
                      for sid, s in SLOTS.items()]}


@app.get("/office/team/templates")
def office_team_templates():
    out = []
    for d in sorted(p for p in TEMPLATES_DIR.iterdir() if p.is_dir()) if TEMPLATES_DIR.exists() else []:
        meta = yaml.safe_load((d / "template.yaml").read_text(encoding="utf-8")) if (d / "template.yaml").exists() else {}
        members = {}
        for f in sorted(d.glob("p*.yaml")):
            if f.stem in SLOTS:
                md = d / f"{f.stem}.md"
                members[f.stem] = member_payload(yaml.safe_load(f.read_text(encoding="utf-8")) or {},
                                                 md.read_text(encoding="utf-8") if md.exists() else "")
        out.append({"key": d.name, "title": (meta or {}).get("title", d.name),
                    "description": (meta or {}).get("description", ""), "members": members})
    return {"ok": True, "templates": out}


def team_error(members) -> str | None:
    """存檔前的驗證：回錯誤原因（給人看的），None＝可以存。"""
    if not isinstance(members, list) or not members:
        return "至少要有 1 個人"
    if len(members) > len(SLOTS):
        return f"這間辦公室只有 {len(SLOTS)} 個位子"
    seen_slot, seen_name, seen_slug = set(), set(), set()
    for m in members:
        if not isinstance(m, dict):
            return "成員格式不對"
        sid, name = str(m.get("slot") or ""), str(m.get("name") or "").strip()
        if sid not in SLOTS:
            return f"沒有這個工位：{sid or '（空）'}"
        if sid in seen_slot:
            return f"工位 {SLOTS[sid].get('label', sid)} 重複了"
        if not name or len(name) > 20:
            return f"{SLOTS[sid].get('label', sid)}：名字必填，最多 20 個字"
        if name in seen_name or name == agents[KANBAN].name:
            return f"名字「{name}」重複了（名字也是 cogito 具名 agent 的檔名，不能撞）"
        if not str(m.get("role") or "").strip():
            return f"{name}：職務必填"
        slug = str(m.get("slug") or "").strip()
        if slug and not SLUG_RE.match(slug):
            return f"{name}：代號只能用小寫英文、數字、連字號（Claude Code 的規定）"
        if slug and slug in seen_slug:
            return f"代號「{slug}」重複了"
        if str(m.get("engine") or "") not in ("", "cogito", ENGINE_CLI, ENGINE_CODEX):
            return f"{name}：不認識的引擎 {m.get('engine')}"
        if any(len(str(m.get(k) or "")) > 500 for k in TEAM_FIELDS) or len(str(m.get("md") or "")) > 8000:
            return f"{name}：欄位太長了"
        seen_slot.add(sid); seen_name.add(name); seen_slug.add(slug)
    return None


@app.post("/office/team")
async def office_team_save(d: dict):
    """存團隊：寫 backend/team/ → 重載名冊（不用重啟）→ 同步人設到各引擎 → 重開畫面上的生活迴圈。"""
    members = d.get("members")
    if why := team_error(members):
        return {"ok": False, "error": why}
    if working := [agents[a].name for a in npcs() if a in busy or a in pending_approval]:
        return {"ok": False, "error": f"{'、'.join(working)} 正在工作中——收工後再調整團隊（改名冊會讓進行中的任務找不到人）"}
    TEAM_DIR.mkdir(parents=True, exist_ok=True)
    keep = {str(m["slot"]) for m in members}
    for sid in SLOTS:
        if sid not in keep:
            for ext in ("yaml", "md"):
                (TEAM_DIR / f"{sid}.{ext}").unlink(missing_ok=True)   # 工作紀錄、頻道資料夾都留著：再啟用就回來
    for m in members:
        sid = str(m["slot"])
        p = {k: str(m.get(k) or "").strip() for k in TEAM_FIELDS if str(m.get(k) or "").strip()}
        if p.get("engine") == "cogito":
            p.pop("engine")          # cogito 是預設引擎，人設不寫
        p.setdefault("slug", f"member-{sid}")
        if m.get("readonly"):
            p["readonly"] = True
        if subs := [str(r) for r in m.get("sub_roles") or [] if str(r).strip()]:
            p["sub_roles"] = subs
        (TEAM_DIR / f"{sid}.yaml").write_text(yaml.safe_dump(p, allow_unicode=True, sort_keys=False), encoding="utf-8")
        (TEAM_DIR / f"{sid}.md").write_text(str(m.get("md") or f"# {p['name']} · {p['role']}\n").rstrip() + "\n", encoding="utf-8")
    meta = {"template": str(d.get("template") or team_meta().get("template") or ""),
            "saved_at": time.strftime("%Y-%m-%d %H:%M")}
    (TEAM_DIR / "team.yaml").write_text(yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8")
    load_roster()
    sync_souls(); sync_agents(); prune_agent_docs()
    if viewers and waypoint_list:   # 畫面在線：照新名冊重開生活迴圈，並顯示／隱藏角色
        stop_agents()
        start_agents(list(unity_ids), list(waypoint_list))
    await sync_visibility()
    audit("team.saved", "", members=[f"{m['slot']}:{str(m.get('name')).strip()}" for m in members], template=meta["template"])
    notify("roster")
    return {"ok": True, "count": len(members)}


def prune_agent_docs() -> int:
    """cogito 具名 agent 檔是用【名字】命名的：改名或拿掉的人，舊檔會留著、主持人還點得到。
    只收我們產生的（有 SOUL_MARK），手寫的不碰。"""
    dst_dir = agents_dir()
    if dst_dir is None or not dst_dir.exists():
        return 0
    names = {f"{a.name}.md" for a in npcs().values()}
    gone = 0
    for f in dst_dir.glob("*.md"):
        try:
            if f.name not in names and SOUL_MARK in f.read_text(encoding="utf-8"):
                f.unlink(); gone += 1
        except OSError:
            pass
    return gone


async def sync_visibility() -> None:
    """場景裡預烘了 8 個角色：沒啟用的工位把角色藏起來，啟用的顯示（Unity 的 visible 指令，docs/team-setup.md 階段三）。"""
    for aid in unity_ids:
        await send_cmd({"agent_id": aid, "action": "visible", "target": "1" if aid in npcs() else "0"})


# ── 產出預覽：把任務卡的工作目錄唯讀開一個窗，讓圖片／PDF 直接在工作串裡看得到。
# ⚠ 這是唯一會把磁碟內容送出去的地方，三道界線：
#   ①路徑一律以「卡號查出來的工作目錄」為根，客戶端只能給相對路徑；解析後必須仍在根底下（擋 ../）
#   ②副檔名白名單；③大小上限。HTML 一律以純文字送出（見 PREVIEW_TYPES 的註解）。
PREVIEW_MAX = 5 << 20   # 5 MB：再大的產物請開資料夾看
PREVIEW_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "svg": "image/svg+xml", "pdf": "application/pdf",
    # 文字類一律 text/plain：HTML/JS 若以 text/html 送出，就是在橋的來源上執行 agent 產生的程式碼
    # （agent 會被 prompt injection 影響），這條線先不跨——要真的預覽網頁見「沙箱預覽」的討論。
    **{e: "text/plain; charset=utf-8" for e in
       ("txt", "md", "py", "js", "ts", "go", "html", "css", "json", "yaml", "yml", "sh", "csv", "sql")},
}


def workdir_ok(wd: str) -> bool:
    """卡片的工作目錄能不能拿來【讀檔、列目錄、用 Finder 打開】：必須在員工工作區（CHANNELS_DIR）底下，
    而且路徑裡沒有 .app 套件（macOS 對 .app 目錄 `open` 會直接啟動它）。
    2026-09-17 安全稽核 High #6：start 事件的 detail 原本直接成為檔案服務的根目錄，同機程式送一個事件就能讀任意檔案。
    檢查放在【讀的那一刻】而不是只在寫入時：狀態檔裡的舊卡、或任何繞過寫入檢查的路徑都一樣擋得住。"""
    if not wd or CHANNELS_DIR is None:
        return False
    try:
        p, root = Path(wd).resolve(), CHANNELS_DIR.resolve()
    except (OSError, RuntimeError):
        return False
    if not p.is_relative_to(root) or any(part.lower().endswith(".app") for part in p.parts):
        return False
    return p.is_dir()


def card_dir(aid: str, cid) -> Path | None:
    wd = (find_card(aid, cid) or {}).get("workdir", "")
    return Path(wd) if workdir_ok(wd) else None


def agent_dir(aid: str) -> Path | None:
    """這位員工的工作區根目錄：優先用最近一張帶 workdir 的卡（那是 cogito 自己報的路徑），
    沒有卡就退回 OFFICE_WORKSPACES/office_<aid>（還沒接過任務的新人也看得到自己的資料夾）。"""
    for card in reversed(history.get(aid, [])):
        wd = card.get("workdir", "")
        if workdir_ok(wd):
            return Path(wd)
    if CHANNELS_DIR:
        d = CHANNELS_DIR / f"office_{aid}"
        if d.is_dir():
            return d
    return None


def resolve_in(base: Path, rel: str) -> Path | None:
    """把客戶端給的相對路徑鎖在 base 底下（解析後必須仍在 base 內，擋 ../ 與符號連結）。"""
    try:
        f = (base / rel).resolve() if rel else base.resolve()
        f.relative_to(base.resolve())
        return f
    except (ValueError, OSError):
        return None


# 基礎設施檔：橋自己同步進工作區的東西，不是 agent 的產出。列檔的兩條路徑（卡片產出清單、
# 工作區瀏覽）共用這個判斷——兩邊各寫一份的話，改一邊忘另一邊只是時間問題。
# 只在【工作區根目錄】適用：子目錄裡的同名檔是 agent 自己寫的，那就是產出。
INFRA_FILES = {"AGENTS.md", "CLAUDE.md"}   # ＝SOUL_FILES；那個常數定義在後面，這裡寫死避免順序依賴


def infra_file(name: str) -> bool:
    return name in INFRA_FILES


# ── git 鏡頭：工作區列表在 worktree 裡改看「他改了什麼」───────────────────────
# 為什麼需要換鏡頭：工作區原本的權威是 mtime（「這輪剛產出的檔案」標黃），那對員工【產出】
# 的檔案成立——它們本來不存在。但 worktree 裡的檔案本來就在，而且 `git worktree add` 的
# checkout 會把每個檔案的 mtime 蓋成當下（實測：原檔 08/01 → worktree 09/02 11:20）。
# 於是綁完 repo 的十分鐘內，整個專案幾千個檔案全部標黃——訊號在最需要的時刻變成噪音。
#
# 同一棵樹、兩個鏡頭：worktree 外看 mtime（產出了什麼），worktree 內看 git（改了什麼）。
# 後者同時把驗收從「自己開終端機比對」變成一眼可見。
GIT_BASE_KEY = "office.base"   # worktree 的出發點 commit，bind_repo 當下寫進 git config
GIT_STAT_MAX = 3000            # 改動檔案數上限：超過就只給總結，不逐檔標（那多半是誤操作）


def git_out(d: Path, *args: str, timeout: int = 10) -> str | None:
    """在 d 跑一個唯讀 git 指令。失敗（非 repo／git 不在／逾時）一律回 None——
    鏡頭是加值層，壞了就退回 mtime 鏡頭，絕不讓工作區瀏覽整個失敗。

    core.quotePath=false 是必要的：git 預設把非 ASCII 路徑轉義成 "\\350\\210\\207…"，
    於是中文檔名一個都對不上（測試抓到——而 agent 產出的報告幾乎都是中文檔名）。"""
    try:
        r = subprocess.run(["git", "-C", str(d), "-c", "core.quotePath=false", *args],
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def git_lens(d: Path, base: Path) -> dict | None:
    """d 若位於【工作區底下的某個 worktree】內，回這個 worktree 的改動狀態；否則 None。

    比對基準是 bind_repo 記下的出發點（office.base）。沒有它就答不出「他改了什麼」——
    此時只回分支名與一句說明，不猜（猜錯的 diff 比沒有 diff 更糟）。
    """
    top = git_out(d, "rev-parse", "--show-toplevel")
    if not top:
        return None
    root = Path(top.strip())
    # 必須是【工作區底下的】repo。工作區本身若剛好是個 repo（或員工自己 git init 了根目錄），
    # 那不是我們掛的 worktree，不套這個鏡頭。
    if root == base.resolve() or base.resolve() not in root.parents:
        return None
    lens: dict = {"repo": root.name, "_root": str(root),
                  "branch": (git_out(root, "branch", "--show-current") or "").strip(),
                  "changed": {}}
    sha = (git_out(root, "config", "--get", GIT_BASE_KEY) or "").strip()
    if not sha:
        lens["note"] = "找不到出發點（這個 worktree 建立於此功能之前），只能顯示分支"
        return lens
    lens["base"] = sha[:8]
    lens["commits"] = len((git_out(root, "rev-list", f"{sha}..HEAD") or "").split())
    # 已提交＋未提交一起算：員工被要求 commit 到分支上，但收工當下也可能還有沒 commit 的。
    # 兩者對老闆是同一件事——「跟我給他的版本比，現在差在哪」。
    names = git_out(root, "diff", "--name-status", sha) or ""
    untracked = git_out(root, "ls-files", "--others", "--exclude-standard") or ""
    changed: dict[str, str] = {}
    for line in names.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            changed[parts[-1]] = parts[0][:1]   # M/A/D/R…
    for line in untracked.splitlines():
        if line.strip():
            changed[line.strip()] = "?"
    lens["total"] = len(changed)
    if len(changed) <= GIT_STAT_MAX:
        lens["changed"] = changed
    if stat := (git_out(root, "diff", "--shortstat", sha) or "").strip():
        lens["stat"] = stat   # 如「3 files changed, 120 insertions(+), 8 deletions(-)」
    return lens


def apply_lens(r: dict, lens: dict, base: Path) -> None:
    """把 git 狀態標到列表的每一筆上。檔案標自己的狀態；資料夾標底下有幾個檔改過
    ——不然「改動藏在三層目錄裡」這件事在列表上完全看不出來，只能一層層點進去找。

    列表項的 path 是相對【工作區根】（listing 的 base），git 的路徑是相對 worktree 根，
    兩者差一段前綴，所以要換算過去。"""
    changed = lens.get("changed") or {}
    root = lens.get("_root")
    if not changed or not root:
        return
    top = Path(root)
    for e in r.get("entries", []):
        try:
            rel = str((base / e["path"]).resolve().relative_to(top))
        except ValueError:
            continue   # 不在這個 worktree 底下（同層還有工作區自己的產出檔）
        if e.get("dir"):
            if n := sum(1 for p in changed if p.startswith(rel + "/")):
                e["git_n"] = n
        elif st := changed.get(rel):
            e["git"] = st


def listing(base: Path, rel: str) -> dict:
    """列一層目錄：資料夾在前、檔名排序；隱藏檔跳過；不在白名單的副檔名只列不給預覽。"""
    d = resolve_in(base, rel)
    if d is None or not d.is_dir():
        return {"ok": False, "error": "路徑越界或不是資料夾"}
    base = base.resolve()   # iterdir() 給的是實體路徑；macOS 的 /var→/private/var 會讓
    dirs, files = [], []    # relative_to 對不上（測試抓到的）
    for f in sorted(d.iterdir(), key=lambda x: x.name.lower()):
        if f.name.startswith(".") or (not rel and infra_file(f.name)):
            continue
        r = str(f.relative_to(base))
        # 改動時間：agent 是【邊做邊寫檔】的，哪些是這次任務剛產出的、哪些是上週留下來的，
        # 光看檔名分不出來。送秒級 epoch 讓前端自己決定要顯示絕對時間還是「3 分鐘前」——
        # 格式化交給看得到使用者時區的那一端做。
        #
        # 只給 mtime 不給 ctime：POSIX 的 st_ctime 是 inode 變更時間（改權限也會動），
        # 不是「建立時間」；真正的建立時間 st_birthtime 只有部分平台有。與其送一個
        # 在 Linux 上會默默變成別的意思的欄位，不如只送一個到處都對的。
        try:
            st = f.stat()
        except OSError:   # 失效的符號連結、列舉中途被刪掉的檔：跳過這一筆，其他照列（codex review 抓到）
            continue
        if f.is_dir():
            dirs.append({"name": f.name, "path": r, "dir": True, "mtime": int(st.st_mtime)})
        else:
            ext = f.suffix.lstrip(".").lower()
            files.append({"name": f.name, "path": r, "dir": False, "ext": ext,
                          "size": st.st_size, "mtime": int(st.st_mtime),
                          "kind": "image" if PREVIEW_TYPES.get(ext, "").startswith("image")
                                  else "pdf" if ext == "pdf"
                                  else "text" if ext in PREVIEW_TYPES else "raw"})
        if len(dirs) + len(files) >= 200:   # 目錄爆量時只列前 200 筆
            break
    up = str(Path(rel).parent) if rel and str(Path(rel).parent) != "." else ("" if rel else None)
    return {"ok": True, "path": rel, "up": up, "entries": dirs + files}


def serve_file(base: Path, rel: str, render: int):
    f = resolve_in(base, rel)
    if f is None:
        return {"ok": False, "error": "路徑越界"}
    ext = f.suffix.lstrip(".").lower()
    if not f.is_file() or ext not in PREVIEW_TYPES:
        return {"ok": False, "error": "不支援預覽這種檔案"}
    if f.stat().st_size > PREVIEW_MAX:
        return {"ok": False, "error": f"檔案超過 {PREVIEW_MAX >> 20} MB，請開資料夾看"}
    headers = {"X-Content-Type-Options": "nosniff"}
    media = PREVIEW_TYPES[ext]
    if render and ext in ("html", "svg"):
        media = "text/html; charset=utf-8" if ext == "html" else media
        headers["Content-Security-Policy"] = "sandbox allow-scripts"
    elif ext == "svg":
        # 不渲染時 SVG 仍以 image/svg+xml 送出：直接在分頁開啟就會在橋的來源執行它裡面的 script（稽核 Medium #9）。
        # 加 sandbox（不含 allow-scripts）：<img> 顯示不受影響，直接開啟時腳本不跑、也拿不到本站來源
        headers["Content-Security-Policy"] = "sandbox"
    # 檔名交給 FileResponse 編碼：自己塞進 header 的話，「趨勢報告.md」這種非 latin-1 檔名會 UnicodeEncodeError（codex review 抓到）
    return FileResponse(f, media_type=media, headers=headers, filename=f.name, content_disposition_type="inline")


@app.delete("/office/history/{aid}")
def office_clear_day(aid: str, day: str = "", scope: str = "day"):
    """清掉任務卡。scope=day（預設）只清某一天（day=""＝沒有日期欄位的舊卡）；scope=all 清全部。

    ⚠ 進行中的卡不刪：那是還在跑的任務，刪了畫面與事件流就對不上（事件還會繼續進來，
    又會被 log_ev 開一張新的雜項卡）。等它收工再清。
    """
    cards = history.get(aid)
    if not cards:
        return {"ok": False, "error": "這位員工沒有工作紀錄"}
    keep, removed, skipped = [], 0, 0
    for t in cards:
        if scope != "all" and t.get("day", "") != day:
            keep.append(t)
        elif t["status"] == "working":
            keep.append(t)
            skipped += 1
        else:
            removed += 1
    if not removed:
        where = "沒有可清的卡" if scope == "all" else "那一天沒有可清的卡"
        return {"ok": False, "error": where + ("（都還在進行中）" if skipped else "")}
    history[aid] = deque(keep, maxlen=20)
    # 最新卡指標要跟著移動；整串被清空就連指標一起收掉
    if keep:
        last_report[aid] = keep[-1]
    else:
        last_report.pop(aid, None)
    notify("agent", aid)
    return {"ok": True, "removed": removed, "skipped": skipped, "left": len(keep)}


@app.get("/office/ws/{aid}")
def office_ws(aid: str, p: str = ""):
    """員工工作區瀏覽：可進子目錄（卡片的產出清單只列第一層，那是給任務看的）。"""
    base = agent_dir(aid)
    if base is None:
        return {"ok": False, "error": "這位員工還沒有工作區"}
    r = listing(base, p)
    if r.get("ok"):
        r["root"] = base.name
        # git 鏡頭：這一層若在掛進來的 worktree 內，改用「他改了什麼」而不是 mtime
        if (d := resolve_in(base, p)) and (lens := git_lens(d, base)):
            apply_lens(r, lens, base)
            lens.pop("changed", None)   # 逐檔狀態已經標在列表上了，不必再送一份
            lens.pop("_root", None)     # 內部欄位：絕對路徑不外送
            r["git"] = lens
    return r


# ── 看板投影：把協作任務的狀態畫成四欄。
# 資料來源是 kanban 頻道工作區裡的 board.json——【agent 寫、人只看】。所以這裡沒有拖拉、沒有
# 版本號、沒有並發控制：卡片是被主持人移動的，不是被使用者拖的。
#
# 「等待相依」不是一個要 agent 自己維護的狀態，而是【算出來的】：todo 且相依還沒全部完成＝等待。
# 少一個狀態就少一種寫錯的可能——agent 只要維護 todo/doing/done 三種。
BOARD_COLUMNS = [("todo", "待辦"), ("blocked", "等待相依"), ("doing", "進行中"), ("done", "完成")]


def board_column(task: dict, done_ids: set[str]) -> str:
    st = task.get("status", "todo")
    if st in ("doing", "done"):
        return st
    deps = task.get("deps") or []
    return "blocked" if any(d not in done_ids for d in deps) else "todo"


def meeting_progress() -> dict | None:
    """會議進度：這一輪派了誰、回來幾個。沒有在開會就回 None。

    為什麼要這一段：上板【之前】的會議是整個流程裡最久也最貴的一段，而那段時間任務板
    是空的——使用者只能看著工作串一直捲，不知道還要等多久、誰還沒回。

    資料全部來自已經存在的委派紀錄（誰被派、子卡收了沒），不是另外編一個進度條——
    空板子是雜訊，假進度更糟。
    """
    card = last_report.get(KANBAN)
    if not card or card["status"] != "working":
        return None
    people = []
    for e in card["events"]:
        ref = e.get("sub")
        if not ref:
            continue
        child = find_card(ref["agent"], ref["id"])
        people.append({
            "name": agents[ref["agent"]].name if ref["agent"] in agents else ref["agent"],
            "done": bool(child) and child["status"] != "working",
            "ok": bool(child) and child["status"] == "ok",
        })
    if not people:
        return None            # 還沒派任何人＝主持人還在讀資料，沒有進度可報
    return {"ok": True, "mode": "meeting", "task": card["task"], "live": KANBAN in busy,
            "people": people, "done": sum(1 for p in people if p["done"]), "total": len(people)}


@app.get("/office/board")
def office_board(f: str = ""):
    """看板快照。還沒上板時退回【會議進度】；連會都還沒開就整個不顯示。

    f=<board.時間.json> 可以指定看某一塊【封存板】。回應一律附上封存清單，讓外殼
    在「目前沒有活板」時也開得了門——不然收掉最後一塊之後，整個面板連同封存入口
    一起消失，那些紀錄等於被鎖在磁碟上。

    ⚠ 會議進度【不需要工作區】——它的資料全來自任務卡。先前這裡在 agent_dir 為 None 時
    就提早回傳，等於「還沒建過工作區就永遠看不到進度」，順序放錯了。
    """
    arch = archived_boards()
    if f:
        # 只認清單裡的檔名。不接受路徑、不做拼接——這是照使用者輸入去讀磁碟的入口，
        # 白名單比任何字串檢查都可靠。
        picked = next((a["_path"] for a in arch if a["file"] == f), None)
        if picked is None:
            return {"ok": False, "error": "找不到這塊封存板", "archives": public_arch(arch)}
        return board_snapshot(picked, public_arch(arch), archived=f)
    live = board_file()
    if live is None:
        r = meeting_progress() or {"ok": False, "error": "還沒有進行中的協作任務"}
        r["archives"] = public_arch(arch)
        return r
    return board_snapshot(live, public_arch(arch))


def public_arch(arch: list[dict]) -> list[dict]:
    """封存清單送給外殼時不帶磁碟路徑（_path 只給橋自己找檔用）。"""
    return [{k: v for k, v in a.items() if k != "_path"} for a in arch]


def board_snapshot(f: Path, arch: list[dict], archived: str = "") -> dict:
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"{f.name} 讀不動：{type(e).__name__}"}
    tasks = data.get("tasks") or []
    done_ids = {t.get("id") for t in tasks if t.get("status") == "done"}
    cols = {k: [] for k, _ in BOARD_COLUMNS}
    for t in tasks:
        col = board_column(t, done_ids)
        # owner 兩種寫法都吃：守則要求寫【人名】，但早期的板子存的是 persona id。
        # 一律回「看得懂的名字」＋「可跳轉的 id」——前端要靠 owner_id 才點得進那個人的工作串，
        # 只有名字的話還得在前端反查一次名冊，那是把同一個對照表寫兩份。
        owner = t.get("owner")
        owner_id = owner if owner in agents else npc_by_name(owner) if owner else None
        cols[col].append({
            "id": t.get("id", ""), "title": t.get("title") or t.get("id", ""),
            "deps": t.get("deps") or [],
            "owner": agents[owner_id].name if owner_id else owner,
            "owner_id": owner_id,
            "out": t.get("out"),
        })
    # live＝主持人現在真的在推進這塊板。board.json 只有主持人在跑時才會更新，它一收工
    # 「進行中」那欄就永遠停在原地——畫面上看起來有人在做，實際沒有。投影不能說謊：
    # 板子是不是活的，橋知道，就要講出來。
    # 封存板【永遠】不是活的：它是一份紀錄，不是現在的狀態。就算主持人此刻正在跑，
    # 這塊板上的「進行中」也早就停在收掉的那一刻——標成 live 就是說謊。
    return {"ok": True, "task": data.get("task", ""), "live": (not archived) and KANBAN in busy,
            "archived": archived, "archives": arch,
            "columns": [{"key": k, "name": n, "cards": cols[k]} for k, n in BOARD_COLUMNS]}


@app.delete("/office/board")
def office_board_clear():
    """收掉目前這塊板。改名成 board.<時間>.json 而不是刪除——那是一次協作的完整紀錄，
    主持人也可能還想回頭看；真的不要了再自己去工作區刪。"""
    f = board_file()
    if f is None:
        return {"ok": False, "error": "目前沒有板子"}
    name = archive_board(f)
    notify("agent", KANBAN)
    return {"ok": True, "archived": name}


@app.get("/office/wsfile/{aid}")
def office_wsfile(aid: str, p: str, render: int = 0):
    base = agent_dir(aid)
    if base is None:
        return {"ok": False, "error": "這位員工還沒有工作區"}
    return serve_file(base, p, render)


@app.get("/office/files/{aid}/{cid}")
def office_files(aid: str, cid: int):
    """任務卡的產出清單（只列第一層、只列白名單副檔名、最多 40 筆）。"""
    base = card_dir(aid, cid)
    if base is None:
        return {"ok": False, "error": "這張卡沒有產出目錄"}
    out = []
    for f in sorted(base.iterdir()):
        ext = f.suffix.lstrip(".").lower()
        if not f.is_file() or f.name.startswith(".") or ext not in PREVIEW_TYPES or infra_file(f.name):
            continue
        out.append({"name": f.name, "size": f.stat().st_size, "ext": ext,
                    "kind": "image" if PREVIEW_TYPES[ext].startswith("image") else
                            "pdf" if ext == "pdf" else "text"})
        if len(out) >= 40:
            break
    return {"ok": True, "files": out}


@app.get("/office/file/{aid}/{cid}")
def office_file(aid: str, cid: int, p: str, render: int = 0):
    """render=1 且是 HTML → 以 text/html 送出，供【沙箱 iframe】渲染。
    這條路等於執行 agent 寫的程式碼，所以：①必須由使用者顯式點下去（前端不預設渲染）
    ②回應帶 CSP sandbox allow-scripts——就算 iframe 的 sandbox 屬性被漏掉，瀏覽器仍以
    不透明來源執行它（拿不到本站 cookie/localStorage、不能發同源請求）。"""
    base = card_dir(aid, cid)
    if base is None:
        return {"ok": False, "error": "這張卡沒有產出目錄"}
    return serve_file(base, p, render)


@app.post("/office/open")
def office_open(d: dict):
    """點任務卡的 📁 → 用系統檔案總管打開那個產出目錄（產出多半是一整包檔案，
    逐個下載沒意義，直接進資料夾比較快）。
    只吃 agent + 卡號、路徑由橋自己查——不接受客戶端傳路徑，否則這就是個任意路徑開啟器。"""
    card = find_card(d.get("agent", ""), d.get("card"))
    wd = (card or {}).get("workdir", "")
    if not workdir_ok(wd):
        return {"ok": False, "error": "這張卡沒有產出目錄（或目錄已不在、不在員工工作區內）"}
    try:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", wd])
    except OSError as e:
        return {"ok": False, "error": f"開啟失敗：{e}"}
    return {"ok": True, "workdir": wd}


@app.get("/office/status")
def office_status():
    """畫面/派工鏈路健康度——WebGL 分頁被瀏覽器凍結時 WS 仍開著，指令會送進黑洞，
    這個旗標讓外殼直接顯示「畫面未連線」而不是讓人猜為什麼 NPC 不動。"""
    return {"canvas": len(viewers), "stale": canvas_stale,
            "live": bool(loops), "dispatch": bool(COGITO_HTTP),
            # SSE 訂閱數：接近 6 就代表瀏覽器的連線額度快被背景分頁吃光（fetch 會開始無限排隊）
            "streams": len(subscribers)}


@app.get("/office/stream")
async def office_stream():
    """SSE：狀態失效通知（roster / agent）。畫面收到再回抓 /agents、/office/report。"""
    q: asyncio.Queue = asyncio.Queue()
    subscribers.add(q)

    async def gen():
        try:
            yield 'data: {"type":"hello"}\n\n'
            while True:
                ev = await q.get()
                yield f"data: {json.dumps(ev)}\n\n"
        finally:
            subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


# 協作人數上限：外殼只送一個數字，怎麼講給主持人聽由橋決定——措辭跟 personas/kanban.md
# 的「開會的規矩」是一份合約的兩半，散在前端會慢慢對不上。
#
# 用【附加一行】而不是改 persona：人數是這一次任務的參數，不是這個角色的長期設定。
# 寫進 persona 就變成每一次都適用，下一題還得記得改回來。
def with_headcount(text: str, people: int) -> str:
    if people == 1:
        return (f"{text}\n\n【協作限制】這次只找 1 位成員（不含你這位主持人）——"
                "不必開會，直接請他給意見即可。spec.md、board.json、板子寫好停一次問老闆，"
                "這些一律照舊。")
    return (f"{text}\n\n【協作限制】這次最多找 {people} 位成員參與（不含你這位主持人）。"
            "人選由你判斷，但總數不得超過這個數。")


# ── 任務綁定真實 repo（Devin 對照筆記 ①）───────────────────────────────
# 員工平常在頻道工作區（沙箱）幹活——那不是你的專案。這裡把「這個任務在 repo X 上做」
# 做成派工的一等參數：真實 repo 以 git worktree 掛進員工的工作區。
REPOS_DIR = os.environ.get("OFFICE_REPOS_DIR", "")


def repo_touched(p: Path) -> int:
    """這個 repo 最近一次「有事發生」的時間。

    取 .git 的目錄 mtime：commit／add／checkout／fetch 都會改寫裡面的 index 或 refs
    （git 一律走臨時檔 + rename，所以目錄本身的 mtime 會動），一次 stat 就問得到。
    量過幾個真實 repo：它總是 ≥ 最後一次 commit 的時間，而且反映得到「拉了但沒 commit」。
    跑 `git log` 才準，但 288 個 repo 等於 288 次 subprocess——不值得。
    """
    try:
        return int(max(p.stat().st_mtime, (p / ".git").stat().st_mtime))
    except OSError:
        return 0


def local_repos() -> list[dict]:
    """OFFICE_REPOS_DIR 底下的 git 專案。沒設＝功能不存在（入口資料驅動，外殼不畫欄位）。"""
    if not REPOS_DIR:
        return []
    root = Path(REPOS_DIR).expanduser()
    if not root.is_dir():
        return []
    return [{"name": p.name, "path": str(p), "mtime": repo_touched(p)}
            for p in sorted(root.iterdir()) if (p / ".git").exists()]


def worktree_path(aid: str, name: str) -> Path | None:
    """這位員工掛這個 repo 的 worktree 落點。bind_repo 與「進行中」判斷共用，避免兩邊漂掉。"""
    return None if CHANNELS_DIR is None else CHANNELS_DIR / f"office_{aid}" / name


@app.get("/office/repos")
def office_repos(agent: str = "", sort: str = "recent"):
    """可派工的 repo 清單。帶 agent 時，這位員工【已經在上面工作過的】（worktree 還在）排最前面。

    「這位員工在做的」不記在瀏覽器：磁碟上的 worktree 就是真實狀態——換瀏覽器、清快取、
    重灌都還在，而且天生 per-員工（老徐養文件的 repo 跟小葵改前端的本來就不同）。

    sort：`recent`（預設，最近動過的在前）或 `name`。兩百多個 repo 時，字母序等於要你
    先知道名字才找得到；預設用時間，是因為多數時候你要派的就是手上正在動的那個。
    【進行中的一律置頂】，那是另一個維度（相關性），不受排序選擇影響。
    """
    repos = local_repos()
    order = (lambda r: r["name"].lower()) if sort == "name" else (lambda r: -r["mtime"])
    if agent in agents:
        for r in repos:
            wt = worktree_path(agent, r["name"])
            r["bound"] = bool(wt and wt.exists())
        repos.sort(key=lambda r: (not r["bound"], order(r)))
    else:
        repos.sort(key=order)
    return {"ok": True, "root": REPOS_DIR, "repos": repos, "sort": sort}


def git_rc(path, *args: str, timeout: int = 30) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return r.returncode, (r.stdout or "").strip()


def repo_base(src: str) -> str:
    """新工作從哪裡開：先 fetch，用 origin 的預設分支（origin/main 之類）；沒有 remote、或 fetch 不到就用原 repo 目前的 HEAD。
    以前一律從原 repo 的 HEAD 開——那個目錄可能停在舊 commit、甚至別的分支上，員工一開工就落後。"""
    git_rc(src, "fetch", "-q", "origin", timeout=60)   # 失敗（沒網路、沒 remote）就用手上已有的 refs
    rc, ref = git_rc(src, "rev-parse", "--abbrev-ref", "origin/HEAD")
    return ref if rc == 0 and ref.startswith("origin/") else "HEAD"


def freshen_worktree(src: str, dst: Path, base: str) -> tuple[str, str]:
    """沿用既有 worktree 前，讓它跟上 base。回 (動作, 給員工的說明)；動作 recycle＝呼叫端要收掉重開。
    - 沒有自己的 commit：快轉到 base（分支名不變）
    - 自己的 commit 都已經在 base 裡（PR 合併了）：recycle——舊分支已完成任務，新工作用新分支名從 base 開
    - 有還沒合併的 commit：把 base 合併進來；有衝突就還原、照實講
    - 有沒 commit 的修改（含沒追蹤的檔）：不動它，只講落後幾個 commit——那是員工做到一半的東西"""
    _, branch = git_rc(dst, "branch", "--show-current")
    _, behind = git_rc(dst, "rev-list", "--count", f"HEAD..{base}")
    behind_n = int(behind) if behind.isdigit() else 0
    if behind_n == 0:
        return "keep", ""
    _, dirty = git_rc(dst, "status", "--porcelain")
    if dirty:
        return "keep", (f"⚠ 這條分支落後 {base} {behind_n} 個 commit，而且有沒 commit 的修改，橋沒有動它——"
                        f"先 commit，再 `git merge {base}` 跟上（有衝突就停下來回報）。")
    _, start = git_rc(dst, "config", GIT_BASE_KEY)
    _, head = git_rc(dst, "rev-parse", "HEAD")
    if git_rc(dst, "merge-base", "--is-ancestor", "HEAD", base)[0] == 0:
        if head and start and head != start:
            return "recycle", f"上一條分支 {branch} 的工作已經併進 {base}，這次從最新的 {base} 開新分支。"
        if git_rc(dst, "merge", "--ff-only", "-q", base)[0] == 0:
            git_rc(dst, "config", GIT_BASE_KEY, git_rc(dst, "rev-parse", "HEAD")[1])
            return "keep", f"已把這條分支快轉到最新的 {base}（原本落後 {behind_n} 個 commit）。"
    if git_rc(dst, "merge", "--no-edit", "-q", base, timeout=60)[0] == 0:
        git_rc(dst, "config", GIT_BASE_KEY, git_rc(dst, "rev-parse", base)[1])   # 之後的「改了什麼」從 base 算，不把合併進來的別人的改動算成他的
        return "keep", f"這條分支落後 {base} {behind_n} 個 commit，已自動把 {base} 合併進來。"
    git_rc(dst, "merge", "--abort")
    return "keep", (f"⚠ 這條分支落後 {base} {behind_n} 個 commit，自動合併有衝突、已還原——"
                    f"動手前先 `git merge {base}` 把衝突解掉（解不了就停下來回報）。")


def bind_repo(aid: str, repo: dict) -> tuple[str, str, str] | str:
    """把真實 repo 以 git worktree 掛進員工的頻道工作區。回 (目錄名, 分支, 給員工的說明)；str＝錯誤訊息。

    為什麼是 worktree 而不是 clone：worktree 與原 repo 共用物件庫，員工 commit 完，
    分支【立刻】出現在你的 repo 裡——驗收合併不必 fetch。也刻意不讓員工直接進原目錄：
    cogito 的檔案工具 rooted 在頻道工作區（越界是工具層硬擋），這條防線不拆。
    已掛過就沿用同一個 worktree／分支——同一位員工對同一個 repo 的工作是連續的；但沿用前先跟上 origin 的預設分支
    （freshen_worktree）：2026-10-31 PR #17 合併後，看板的 worktree 還停在舊分支，下一輪會在落後 main 的程式碼上動工。
    """
    dst = worktree_path(aid, repo["name"])
    if dst is None:
        return "未設 OFFICE_WORKSPACES，找不到員工的頻道工作區"
    base = repo_base(repo["path"])
    note, old = "", ""
    if dst.exists():
        act, note = freshen_worktree(repo["path"], dst, base)
        _, old = git_rc(dst, "branch", "--show-current")
        if act == "keep":
            return repo["name"], (old or "（沿用既有 worktree）"), note
        if git_rc(repo["path"], "worktree", "remove", str(dst))[0] != 0:
            return repo["name"], old, "⚠ 舊分支的工作已經併進主線，但 worktree 收不掉，這次照舊沿用。"
        if old:
            git_rc(repo["path"], "branch", "-D", old)   # 已確認它的 commit 全在 base 裡，刪掉不會少任何東西
    dst.parent.mkdir(parents=True, exist_ok=True)
    branch = stem = f"office/{aid}-{time.strftime('%m%d-%H%M')}"
    n = 1
    while branch == old or git_rc(repo["path"], "rev-parse", "--verify", "-q", f"refs/heads/{branch}")[0] == 0:
        n += 1
        branch = f"{stem}-{n}"   # 同一分鐘內重開（或撞到既有分支）：新工作要一眼看得出是新分支
    r = subprocess.run(["git", "-C", repo["path"], "worktree", "add", "-b", branch, str(dst), base],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return f"worktree 開不出來：{(r.stderr or r.stdout).strip()[-120:]}"
    # 記下【出發點】：驗收時要問的是「他改了什麼」，那需要一個基準 commit。
    # 事後推不出來——分支名不帶來源、reflog 會過期、預設分支名各家不同。當下寫死最可靠，
    # 存在 worktree 自己的 git config 裡：跟著 worktree 走，刪掉 worktree 就一起消失。
    if (sha := subprocess.run(["git", "-C", str(dst), "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=10)).returncode == 0:
        subprocess.run(["git", "-C", str(dst), "config", GIT_BASE_KEY, sha.stdout.strip()],
                       capture_output=True, text=True, timeout=10)
    return repo["name"], branch, note


def with_repo(text: str, name: str, src: str, branch: str) -> str:
    """跟 with_headcount 同一個道理：repo 是這一次任務的參數，用附加一行講給 agent 聽。"""
    return (f"{text}\n\n【工作 repo】./{name}/ ——這是真實專案 {src} 的 git worktree"
            f"（分支 {branch}，與原 repo 共用歷史）。所有讀寫都在 ./{name}/ 底下進行；"
            "改完 commit 到這個分支即可，【不要 push、不要碰原目錄】——老闆會自己驗收合併。")


# ── CLI 模式（munder-difflin 的核心賣點：用你已經在付的訂閱，而不是按次計費的 API）──
#
# 【為什麼可行】cogito 與 Claude Code CLI 產生的是同一種東西——一串「思考／用工具／
# 拿到結果／回報／收工」的事件。辦公室要的就只有這串事件。所以 CLI 模式不是另一套系統，
# 是【另一個 office 事件的產生者】：走位、泡泡、工作串、報告卡、git 鏡頭全部零改動。
#
# 【實測確認過的形狀】claude -p --output-format stream-json --verbose 吐 NDJSON：
#   system/init          → 開場（模型、工具數、cwd）
#   assistant.tool_use   → 要用某個工具
#   user.tool_result     → 那個工具的結果（is_error 標成敗）
#   assistant.text       → 對人說的話
#   result               → 收工（is_error / num_turns / total_cost_usd）
#   rate_limit_event     → 訂閱額度的訊號（munder 說的「on their hourly limits」）
#
# 【刻意不用 --bare】它會讓 CLI 變成未登入（實測回 "Not logged in · Please run /login"）。
CLI_CMD = os.environ.get("OFFICE_CLI_CMD", "claude")
# 權限模式：-p 模式沒有人可以回答提問，所以必須先講好。預設 acceptEdits（可改檔、
# 但高風險操作會被拒而不是卡住）；要完全放手自己設 bypassPermissions——那等於把這台機器
# 交給 agent，與 cogito 跑 host 模式 bash 是同一級的信任決定。
CLI_PERMISSION = os.environ.get("OFFICE_CLI_PERMISSION", "acceptEdits")
CLI_TIMEOUT = float(os.environ.get("OFFICE_CLI_TIMEOUT", "1800"))  # 這麼久沒收工就砍掉

cli_procs: dict[str, asyncio.subprocess.Process] = {}   # aid -> 執行中的 CLI（供中止）
cli_model: dict[str, str] = {}   # aid -> CLI 上次實際跑的模型（system/init 會報，供介面揭露）
cli_caps: dict = {}              # CLI 上次回報的能力（工具/技能/MCP）——init 全都帶了


# 員工子行程（Claude Code、Codex，以及它們啟動的 MCP）只拿得到這些環境變數。先前是黑名單（只濾 ANTHROPIC_* 等計費金鑰），
# 橋 .env 裡的 TELEGRAM_BOT_TOKEN、SLACK_BOT_TOKEN、COGITO_HTTP_TOKEN、COGITO_HTTP_APPROVER_TOKEN 全部被繼承——
# 被提示注入的員工一行 printenv 就拿到，有審批金鑰還能自己核准高危操作（2026-09-17 安全稽核 High #3）。
# 白名單：新加的秘密預設就不會外流；真的需要傳某個變數，就加進 OFFICE_AGENT_ENV_PASS（逗號分隔的名稱）。
AGENT_ENV_KEEP = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TZ", "TERM", "COLORTERM", "LANG",
                  "__CF_USER_TEXT_ENCODING", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
                  "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
                  "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"}


def agent_env() -> dict[str, str]:
    keep = AGENT_ENV_KEEP | {k.strip() for k in os.environ.get("OFFICE_AGENT_ENV_PASS", "").split(",") if k.strip()}
    return {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}


def cli_available() -> bool:
    """CLI 找得到才在介面上給這個選項——入口資料驅動，跟 repo 那排同一個原則。"""
    return shutil.which(CLI_CMD) is not None


def cli_agents_json() -> str:
    """七個員工的人設 → Claude Code 的 --agents JSON（session-only，隨派工帶上，永遠跟人設同步）。
    為什麼不寫檔：~/.claude/agents 不吃 CLAUDE_CONFIG_DIR，project 層又得每個工作區各放一份；
    帶在 argv 上零檔案、零漂移。subagent_type 只准小寫英文，所以用 persona 的 slug。"""
    out: dict[str, dict] = {}
    for aid, a in npcs().items():
        slug = str(a.persona.get("slug") or "").strip()
        if not slug:
            continue
        body = persona_body(aid)
        p = a.persona
        head = f"# 你是{p.get('name', aid)}（{p.get('role', '員工')}）" + (f"\n\n個性：{p['personality']}" if p.get("personality") else "") + \
               (f"\n說話風格：{p['style']}" if p.get("style") else "")
        d = {"description": "；".join(x for x in (p.get("role", ""), p.get("personality", "")) if x),
             "prompt": f"{head}\n\n{body.strip()}\n\n你是辦公室裡的子 agent：回答限 300 字內，只給結論與理由，有疑慮直說；讀檔給路徑就自己讀，不要求主持人貼內容。"}
        # 不寫 model：子 agent 預設繼承主 agent（預設 Opus），主 agent 每次派工依難度帶 model 參數覆蓋
        # （2026-09-15 實測：Agent 工具的 model 參數會蓋過定義裡的 model）。寫死在這裡的話，難度判斷就被人設綁架了。
        out[slug] = d
    return json.dumps(out, ensure_ascii=False)


def slug_to_name(slug: str) -> str:
    """Claude Code 的 subagent_type（xiaomei）→ 人名（小美）；不認得就原樣回，橋會退成探路者。"""
    for a in npcs().values():
        if str(a.persona.get("slug") or "") == slug:
            return a.name
    return slug


def cli_events(d: dict, tool_names: dict[str, str], subs: dict | None = None) -> list[dict]:
    """一筆 CLI 事件 → 零到多筆 office 事件。tool_names 記 tool_use_id → 工具名，
    因為結果事件只帶 id，而辦公室要顯示「哪個工具回來了」。

    subs：子 agent 狀態（Agent 工具的 tool_use_id → {name, text}）。Claude Code 的子 agent事件形狀（實測）：
      system/task_started {tool_use_id, subagent_type, description, is_backgrounded} → 委派上工
      帶 parent_tool_use_id 的 assistant／user → 子 agent 自己的工具與發言（要 --forward-subagent-text）
      system/task_notification {tool_use_id, status} → 背景子 agent 交件（成果＝它最後那段文字）
      主串流裡 Agent 的 tool_result「Async agent launched successfully」只是啟動回執，不是交件
    這裡把它們翻成橋已經懂的 cogito 詞彙：spawn_subagent:<名>、[Subagent:<名>] …、subagent_await 的收件格式，
    投影（起身入座、冒泡、子卡、交付戲）一行都不用改。"""
    out: list[dict] = []
    t = d.get("type")
    subs = subs if subs is not None else {}
    parent = d.get("parent_tool_use_id")
    if t == "system":
        st = d.get("subtype")
        if st == "task_started" and d.get("tool_use_id"):
            name = slug_to_name(str(d.get("subagent_type") or ""))
            subs[str(d["tool_use_id"])] = {"name": name, "text": ""}
            out.append({"kind": "tool", "label": f"spawn_subagent:{name}", "detail": str(d.get("description") or "")[:400],
                        "sub_id": str(d["tool_use_id"])})
        elif st == "task_notification" and str(d.get("tool_use_id")) in subs:
            sub = subs.pop(str(d["tool_use_id"]))
            ok = str(d.get("status") or "") == "completed"
            head = (f"背景子 agent {d.get('task_id') or '-'} [{sub['name']}]：✅ 已完成\n" if ok
                    else f"背景子 agent {d.get('task_id') or '-'} [{sub['name']}]：⚪ 已結束（失敗：{d.get('status')}）")
            out.append({"kind": "result", "label": "subagent_await", "detail": head + (sub["text"] if ok else ""),
                        "sub_id": str(d["tool_use_id"])})
        return out
    if parent and str(parent) in subs:   # 子 agent 自己的事件：掛到扮演它的人身上
        name = subs[str(parent)]["name"]
        tag = {"sub_id": str(parent)}   # 同名並行時靠它分得出是哪一個（#14）
        if (mu := str((d.get("message") or {}).get("model") or "")) and "model" not in subs[str(parent)]:
            subs[str(parent)]["model"] = mu   # 實際跑的，不是主 agent 要求的——兩者不一致時信這個
            out.append({"kind": "msg", "label": f"[Subagent:{name}] 🧠 模型：{mu}", "sub_model": mu, "sub_name": name, **tag})
        for c in (d.get("message") or {}).get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                tool_names[str(c.get("id", ""))] = str(c.get("name", "tool"))
                out.append({"kind": "tool", "label": f"[Subagent:{name}] {c.get('name', 'tool')}",
                            "detail": json.dumps(c.get("input"), ensure_ascii=False), **tag})
            elif c.get("type") == "tool_result":
                body = c.get("content")
                if isinstance(body, list):
                    body = " ".join(str(x.get("text", "")) for x in body if isinstance(x, dict))
                out.append({"kind": "error" if c.get("is_error") else "result",
                            "label": f"[Subagent:{name}] {tool_names.get(str(c.get('tool_use_id', '')), 'tool')}",
                            "detail": str(body or "")[:400], **tag})
            elif c.get("type") == "text" and str(c.get("text", "")).strip():
                subs[str(parent)]["text"] = c["text"]   # 最後一段文字＝它的交付
                out.append({"kind": "msg", "label": f"[Subagent:{name}] {c['text']}", **tag})
        return out
    if t == "assistant":
        for c in (d.get("message") or {}).get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and str(c.get("text", "")).strip():
                out.append({"kind": "msg", "label": c["text"]})
            elif c.get("type") == "thinking":
                out.append({"kind": "think", "label": ""})
            elif c.get("type") == "tool_use":
                name = str(c.get("name", "tool"))
                tool_names[str(c.get("id", ""))] = name
                if name in ("Agent", "Task"):
                    continue   # 委派由 system/task_started 投影（那裡才有 subagent_type），這顆工具事件是重複的
                out.append({"kind": "tool", "label": name,
                            "detail": json.dumps(c.get("input"), ensure_ascii=False)})
    elif t == "user":
        for c in (d.get("message") or {}).get("content") or []:
            if not isinstance(c, dict) or c.get("type") != "tool_result":
                continue
            body = c.get("content")
            if isinstance(body, list):   # 內容可能分段（文字＋圖片）
                body = " ".join(str(x.get("text", "")) for x in body if isinstance(x, dict))
            tid = str(c.get("tool_use_id", ""))
            if tool_names.get(tid) in ("Agent", "Task"):
                if tid in subs and "Async agent launched" not in str(body or ""):
                    # 前景子 agent：這個 tool_result 就是交件（背景的走 task_notification）
                    sub = subs.pop(tid)
                    out.append({"kind": "error" if c.get("is_error") else "result",
                                "label": f"spawn_subagent:{sub['name']}", "detail": str(body or "")[:400], "sub_id": tid})
                continue   # 背景啟動回執「Async agent launched…」不是交件，不投影
            out.append({"kind": "error" if c.get("is_error") else "result",
                        "label": tool_names.get(tid, "tool"),
                        "detail": str(body or "")[:400]})
    elif t == "rate_limit_event":
        if line := rate_limit_line(d.get("rate_limit_info") or {}):
            out.append({"kind": "msg", "label": line})
    return out


# 額度警戒線：低於這個用量不吵。90% 是「還能做完手上這件、但該知道了」的位置。
RATE_WARN = 0.9

# 訂閱用量（2026-11-14，對照 Habblaud 的帳號用量條）：員工每次呼叫模型，事件串流都會順帶回報這個帳號的用量——
# 以前只在超過 90% 時講一句，平常看不到還剩多少。現在記下最新那筆，左欄常駐一條。
# 實測形狀（Claude Code 2.1.319）：rate_limit_info.unifiedWindows.{five_hour,seven_day}.{utilization, resetsAt, status}；
# Codex app-server：account/rateLimits/updated 的 rateLimits.{primary,secondary}.{usedPercent, windowDurationMins, resetsAt}＋planType。
sub_usage: dict[str, dict] = {}   # "claude"／"codex" -> {at, agent, plan, windows: {名稱: {util, resets_at, status}}}（隨 state 持久化）
CODEX_WINDOW = {300: "five_hour", 10080: "seven_day"}


def note_usage(kind: str, aid: str, windows: dict, plan: str = "") -> None:
    global _dirty
    if not windows:
        return
    sub_usage[kind] = {"at": time.time(), "agent": aid, "plan": plan, "windows": windows}
    _dirty = True
    notify("usage")


def claude_usage_windows(info: dict) -> dict:
    out = {}
    for name, w in ((info or {}).get("unifiedWindows") or {}).items():
        try:
            out[str(name)] = {"util": float((w or {}).get("utilization") or 0), "resets_at": float((w or {}).get("resetsAt") or 0),
                              "status": str((w or {}).get("status") or "allowed")}
        except (TypeError, ValueError):
            continue
    return out


def codex_usage_windows(rl: dict) -> dict:
    out = {}
    for key in ("primary", "secondary"):
        w = (rl or {}).get(key)
        if not isinstance(w, dict):
            continue
        try:
            mins = int(w.get("windowDurationMins") or 0)
            out[CODEX_WINDOW.get(mins, f"{mins // 1440}d" if mins >= 1440 else f"{mins}m")] = {
                "util": float(w.get("usedPercent") or 0) / 100, "resets_at": float(w.get("resetsAt") or 0), "status": "allowed"}
        except (TypeError, ValueError):
            continue
    return out


@app.get("/office/usage")
def office_usage():
    """員工用的訂閱各用了多少（最新一筆、多久以前回報的）。沒有員工跑過就是空的。"""
    now = time.time()
    return {"ok": True, **{k: {**v, "age_s": round(now - v["at"])} for k, v in sub_usage.items()}}


def rate_limit_line(info: dict) -> str:
    """額度事件 → 要不要講、講什麼。不該講就回空字串。

    【踩過的坑】這個事件是【例行回報】，每次呼叫都可能來一筆，實測內容是
    status=allowed、utilization=0.05——我原本把每一筆都翻譯成「觸到上限」，
    等於在畫面上說謊，而且是那種看起來很像真的的謊。

    真正值得講的只有兩種：真的被擋下來（status 不是 allowed），以及快用完了
    （用量過警戒線）。其餘一律安靜——投影誠實不只是「不要假裝成功」，
    也包括「不要假裝有事發生」。
    """
    if not isinstance(info, dict):
        return ""
    when = ""
    if ts := info.get("resetsAt"):
        try:
            when = f"，約 {time.strftime('%H:%M', time.localtime(float(ts)))} 重置"
        except (TypeError, ValueError, OSError):
            when = ""
    kind = {"five_hour": "5 小時", "seven_day": "7 日"}.get(str(info.get("rateLimitType")), "")
    if str(info.get("status", "allowed")).lower() != "allowed":
        return f"⏳ 訂閱額度已達上限（{kind or '額度'}窗）{when}——等額度恢復中"
    # 還能用，但快滿了才提醒。取兩個窗裡用得最兇的那個。
    worst_name, worst = "", 0.0
    for name, w in (info.get("unifiedWindows") or {}).items():
        try:
            u = float((w or {}).get("utilization", 0))
        except (TypeError, ValueError):
            continue
        if u > worst:
            worst_name, worst = name, u
    if worst >= RATE_WARN:
        label = {"five_hour": "5 小時", "seven_day": "7 日"}.get(worst_name, worst_name)
        return f"⚠ 訂閱額度已用 {worst:.0%}（{label}窗）{when}"
    return ""


def cli_session_id(aid: str, cwd: Path) -> str:
    """這位員工在這個工作目錄的【固定】session id。

    為什麼要固定：CLI 每次派工都是一個新行程。沒有 --session-id 就等於每次都失憶——
    使用者按了中止再下「繼續」，它根本不知道要繼續什麼，只好自己鑽研那兩個字（實際回報）。
    cogito 那條本來就是一個頻道一條 session（磁碟上 office_p17 累積了 44 則、跨多個任務），
    兩個引擎在同一個介面下行為不同、而使用者看不出來，比單純沒有記憶更糟。

    【綁 cwd】是因為 Claude Code 的 session 是按專案目錄收納的
    （~/.claude/projects/<cwd 編碼>/<id>.jsonl，實地確認過：office-p01 與
    office-p01-shop-coupon 各自一個目錄）。所以連續性的粒度是「同一個人 × 同一個工作
    目錄」——換工作 repo 會另起一條。這跟 cogito 的「一個頻道一條」有出入，但那是工具
    的收納方式決定的，硬要跨目錄共用只會在 resume 時找不到。
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pixffice/cli/{aid}/{cwd}"))


# Claude Code 收納 session 的地方（<這裡>/<cwd 編碼>/<id>.jsonl）。認 CLAUDE_CONFIG_DIR：
# 搬過 config 的人如果找不到檔案，每次派工都會被判成「沒有舊對話」→ 永遠重開一條。
CLI_SESSION_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "projects"


def cli_session_args(aid: str, cwd: Path) -> list[str]:
    """接回這位員工在這個目錄的對話：沒有就用固定 id 開一條，有就續上去。

    【實測，不是猜的】--session-id 只負責【建立】。對已經存在的 id 再用一次會直接死：
        Error: Session ID <id> is already in use.（退出碼 1）
    所以兩種情況要用不同旗標，靠磁碟上有沒有那個 session 檔來判斷。

    用 glob 搜 id 而不是自己拼目錄名：Claude Code 把 cwd 編碼成目錄
    （/ 和 _ 都變成 -，非 ASCII 也是），這個規則沒有文件、拼錯就等於每次都重開一條
    ——那正是這次要修的病。id 本身已經含了 cwd、全域唯一，直接搜它最穩；
    session 檔被清掉時也會自動退回「開一條新的」，不會卡在 resume 失敗。
    """
    sid = cli_session_id(aid, cwd)
    known = next(CLI_SESSION_DIR.glob(f"*/{sid}.jsonl"), None)
    return ["--resume", sid] if known else ["--session-id", sid]


def cli_done_events(d: dict) -> list[dict]:
    """CLI 的 result → 收工事件。is_error 只說 CLI 行程有沒有炸，不說任務有沒有交付。

    實測（卡 233）：-p 模式下 Write 被 ask 規則擋掉，CLI 仍以 is_error=false、subtype=success 收工，
    橋照抄就把一張檔案根本不存在的卡標成「✔ 任務完成」。result 其實帶 permission_denials
    （[{tool_name, tool_use_id, tool_input}]），只是先前沒人看。規則：
    - 檔案類工具被擋 → 交付物大概沒寫出去 → label=error，工作串多一行 ⛔ 明講被擋了什麼
    - 其他工具被擋（Bash/WebFetch）→ CLI 多半自己繞過（卡 234 把複合 Bash 拆三條重來）→
      維持 CLI 的判斷，但工作串留一行 ⚠，讓人看得到有東西被擋
    寧可把一張其實成功的卡標成有疑慮，也不要把一張沒交付的卡標成完成。
    """
    denials = [str(x.get("tool_name") or "?") for x in (d.get("permission_denials") or []) if isinstance(x, dict)]
    blocked_write = [t for t in denials if t in CLI_WRITE_TOOLS]
    label = "error" if (d.get("is_error") or blocked_write) else "ok"
    out: list[dict] = []
    if denials:
        counts = "、".join(f"{t}×{denials.count(t)}" for t in dict.fromkeys(denials))
        out.append({"kind": "error", "label": (f"⛔ 交付被權限擋下：{counts}——檔案沒寫出去" if blocked_write
                                               else f"⚠ {len(denials)} 個操作被權限擋下：{counts}")})
    done: dict = {"kind": "done", "label": label, "detail": str(d.get("result") or "")[:120]}
    # token 用量是真的（訂閱制扣的是額度，不是錢）；total_cost_usd 是「換算成 API 會是多少」——
    # 兩個都帶上，但名字就叫 usage／api_equiv，不叫 cost：卡上與帳上都不能長得像實花。
    u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
    tok = {k: int(u.get(src) or 0) for k, src in (("in", "input_tokens"), ("out", "output_tokens"),
                                                  ("cache_read", "cache_read_input_tokens"), ("cache_create", "cache_creation_input_tokens"))}
    if any(tok.values()):
        done["usage"] = tok
    if isinstance(d.get("total_cost_usd"), (int, float)) and not isinstance(d.get("total_cost_usd"), bool) and d["total_cost_usd"] > 0:
        done["api_equiv"] = round(float(d["total_cost_usd"]), 4)
    out.append(done)
    return out


def cli_extra_dirs(aid: str, base: Path) -> list[str]:
    """在 worktree 裡跑（cwd 在員工頻道目錄底下的子目錄）時，把頻道目錄本身加進可讀寫範圍；其他情況不加。"""
    home = CHANNELS_DIR / f"office_{aid}" if CHANNELS_DIR else None
    if home is None or not home.is_dir():
        return []
    b, h = base.resolve(), home.resolve()
    return ["--add-dir", str(home)] if b != h and b.is_relative_to(h) else []


def cli_plan_guard(aid: str, text: str, base: Path) -> list[str]:
    """看板開會那一輪（老闆還沒說開工）而且綁了 repo：repo 唯讀——改檔、git add／commit／push、開 PR 一律拒絕。
    「板子寫好停一次問老闆」原本只是守則約定，主持人覺得題目小就自己動手改了（2026-11-02 實跑）；現在是程式擋。
    會議紀錄、spec、板子在頻道根目錄，不受影響。實測（2026-11-03）：deny 規則壓過 acceptEdits，Edit 規則也擋 Write。
    ponytail: Bash 的重新導向寫檔（echo > 檔）擋不到——沙箱允許寫 cwd；要全擋得在開會那輪換掉 cwd。"""
    if aid != KANBAN or kanban_go(aid, text) or not cli_extra_dirs(aid, base):
        return []
    return ["--disallowedTools", f"Edit(/{base}/**)", "Bash(git add:*)", "Bash(git commit:*)", "Bash(git push:*)",
            "mcp__office_git__open_pull_request"]


async def run_cli_task(aid: str, text: str, cwd: Path | None = None, model: str = "", fresh: bool = False,
                       effort: str = "", notes: tuple = (), timeout: float = 0) -> None:
    """在員工的工作區跑 CLI，把它的事件流轉成 office 事件。

    刻意重用 office_event 而不是自己改狀態：投影只能有一條路徑，兩條遲早會漂。
    人設也是免費的——CLAUDE.md 已經同步在那個工作區，Claude Code 會讀（它不讀 AGENTS.md，實測過）。

    cwd：綁了工作 repo 時直接【進到 worktree 裡】跑，而不是待在頻道工作區靠一句話
    叫它 cd 進去。理由是 Claude Code 會【自己判斷處境】——往上找 CLAUDE.md/AGENTS.md、
    用 git rev-parse 找 repo 根。頻道工作區在 cogito 的 workspace 底下（那本身是個
    git repo、還有自己的 AGENTS.md），所以待在那裡的 CLI 會合理地認定「我在 cogito-agent」
    ——實際回報過。把它放進 worktree，那些訊號就全部指向正確的專案。
    """
    base = cwd or agent_dir(aid) or (CHANNELS_DIR / f"office_{aid}" if CHANNELS_DIR else None)
    if base is None:
        await office_event({"v": 1, "agent": aid, "kind": "start", "label": text[:80]})
        await office_event({"v": 1, "agent": aid, "kind": "done", "label": "error",
                            "detail": "未設 OFFICE_WORKSPACES，沒有工作區可跑"})
        return
    base.mkdir(parents=True, exist_ok=True)
    # 老闆派的活接回上一次的對話（「繼續」才有東西可繼續）；班表的例行事每次開新的——
    # 它靠工作區檔案接續（先讀昨天那份），不靠對話；固定 session 每天疊一次，老徐跑一次就 130K，
    # 疊到 compact 只會讓它記得「做過趨勢報告」，不會因此更會做。
    sess_args = ["--session-id", str(uuid.uuid4())] if fresh else cli_session_args(aid, base)
    cli_session_of[aid] = sess_args[1]
    # 提示不放 argv、改從 stdin 送（stream-json 輸入）：stdin 開著，任務中才能插話（/steer）。
    # 實測：第二則訊息會排隊、各自有一個 result；stdin 關掉行程才結束。
    # --permission-prompts none：實測【沒有它 PermissionRequest hook 根本不會被問】——-p 沒有人可提問時直接拒，
    # 帶了才會先問 hook（也就是問辦公室）、hook 不放行才拒。這不是「關掉提問」，是「提問改由 hook 回答」。
    # 綁 repo 時 cwd 是 worktree，但看板的板子、會議檔、spec 照守則寫在頻道根目錄（不能進 repo）——那裡本來就是他的工作區，
    # 不加進來的話每讀寫一次都要老闆審批（2026-10-31 實跑：一場十幾張）。只加他自己的頻道目錄，不擴大到工作區以外。
    extra = cli_extra_dirs(aid, base) + cli_plan_guard(aid, text, base)
    argv = [CLI_CMD, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--permission-mode", CLI_PERMISSION, "--permission-prompts", "none", *extra, *cli_memory_args(aid),
            # 子 agent：人設隨派工帶上（session-only，永遠跟人設同步）；子 agent 的文字要轉發，橋才投影得出誰在說什麼
            "--agents", cli_agents_json(), "--forward-subagent-text", *sess_args]
    # --model 吃完整 id（claude-opus-5）或別名（opus）。沒指定就用 CLI 自己的設定——
    # 那是它的預設，不是我們該替它決定的事。
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]   # 同理：沒選就不帶，用 Claude Code 自己的預設
    argv += cli_permit_args(aid)   # 老闆批過的常駐許可（只給這個人）。放最後：--allowedTools 會吃掉後面所有不是旗標的參數
    await office_event({"v": 1, "agent": aid, "kind": "start",
                        "label": text[:80], "detail": str(base),
                        "engine": ENGINE_CLI, "session": cli_session_of[aid], "effort": effort})   # 回溯用
    for n in notes:   # 派工時的說明（型號、力度沒照選的用）：要等這張卡開了才寫得進來，派工當下寫會掛到上一張卡
        log_ev(aid, n)
    # 這一次執行＝剛開出來的那張卡（稽核筆記 P0）。之後每個事件都帶著它：中止後才到的收尾、
    # 被砍掉的舊行程吐出來的 done，都只能作用在自己那張卡，碰不到老闆接著派的新任務。
    run = (last_report.get(aid) or {}).get("id")
    try:
        # 員工 CLI 走訂閱（office profile 的登入），【不能】把橋自己的 ANTHROPIC_* 帶給它：Claude Code 看到
        # ANTHROPIC_API_KEY 會優先用 API key 計費。實際踩到：一場會議的子 agent 被「Credit balance is too low」打掉——
        # 帳算到 console 的餘額上，訂閱額度根本沒用到。
        env = agent_env()   # 白名單（見 AGENT_ENV_KEEP）：ANTHROPIC_* 自然不在裡面，員工走訂閱不走 API 計費
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(base), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=1 << 22)   # 單行可能很長（工具參數）
    except OSError as e:
        await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                            "detail": f"起不了 CLI（{CLI_CMD}）：{e}"})
        return
    cli_procs[aid] = proc
    cli_turns[aid] = 1
    if not await cli_send(aid, text):   # 提示送不進去＝這個 CLI 不吃 stdin，明講，不假裝派了
        await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                            "detail": "提示送不進 CLI 的 stdin（行程一起來就結束？）"})
        cli_procs.pop(aid, None)
        return
    tool_names: dict[str, str] = {}
    subs: dict[str, dict] = {}        # 子 agent 狀態（見 cli_events）
    bg_tasks: set[str] = set()        # 還在跑的背景子 agent：它們沒回來之前，result 不是收工
    warned: set[str] = set()
    nudged = False   # 主持人自己寫交付物：一輪只提醒一次
    done_sent = False
    try:
        async def pump() -> None:
            nonlocal done_sent, nudged
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "system" and d.get("subtype") == "init":
                    # CLI 用它【自己的】設定選模型，我們無從指定——但可以【講出來】。
                    # 先前的做法是把模型那排整個藏掉，結果看起來像功能不見了（實際回報）。
                    if m := str(d.get("model") or ""):
                        cli_model[aid] = m
                    # init 連工具/技能/MCP 都帶了。先前整包丟掉，於是 CLI 模式下
                    # 能力面板只剩「取不到能力清單」——那不是沒有能力，是我沒收下來。
                    if tools := [t for t in (d.get("tools") or []) if isinstance(t, str)]:
                        globals()["_dirty"] = True   # 讓存檔器把它寫下來（跨重啟要留著）
                        cli_caps.update({
                            "at": time.strftime("%H:%M"), "agent": aid,
                            "tools": [{"name": t, "description": ""} for t in tools],
                            "skills": [{"name": str(x.get("name") or x), "description": str(x.get("description") or "")}
                                       if isinstance(x, dict) else {"name": str(x), "description": ""}
                                       for x in (d.get("skills") or [])],
                            "mcp": [{"name": str(m2.get("name") or ""),
                                     "description": f"狀態：{m2.get('status') or '未知'}"}
                                    for m2 in (d.get("mcp_servers") or []) if isinstance(m2, dict)],
                            # 指令頁要列「CLI 支援哪些指令」：init 本來就帶，先前沒收（實際回報：想看員工的 CLI 有什麼）
                            "slash": [str(x) for x in (d.get("slash_commands") or []) if isinstance(x, str)],
                            "terminal_only": [str(x) for x in (d.get("terminal_slash_commands") or []) if isinstance(x, str)],
                            "agents": [str(x) for x in (d.get("agents") or []) if isinstance(x, str)],
                            "plugins": [str(x.get("name") or "") for x in (d.get("plugins") or []) if isinstance(x, dict)],
                        })
                    continue
                if d.get("type") == "system" and d.get("subtype") == "background_tasks_changed":
                    bg_tasks.clear()
                    bg_tasks.update(str(x.get("task_id")) for x in (d.get("tasks") or []) if isinstance(x, dict))
                if d.get("type") == "result":
                    if bg_tasks:   # 背景子 agent 還在跑：-p 會等它們回來再跑一輪，這個 result 不是收工
                        continue
                    if not cli_turn_done(aid):   # 插話排隊中：這輪的 result 不是收工，CLI 接著處理下一則
                        continue
                    done_sent = True
                    for x in d.get("permission_denials") or []:
                        if isinstance(x, dict):
                            audit("permission.denied", aid, tool=str(x.get("tool_name") or "?"),
                                  params=json.dumps(x.get("tool_input"), ensure_ascii=False)[:300], engine=ENGINE_CLI)
                    # total_cost_usd 是「換算成 API 會是多少錢」，訂閱制並不會這樣扣。
                    # 標成花費就是說謊，所以不送 cost——額度用量另外講（見 msg）。
                    for ev in cli_done_events(d):   # 被權限擋下的交付不算完成（見函式說明）
                        await office_event({"v": 1, "agent": aid, "run": run, **ev})
                    if proc.stdin is not None and not proc.stdin.is_closing():
                        proc.stdin.close()       # 關 stdin，行程才會結束
                    continue
                if d.get("type") == "rate_limit_event":   # 每次呼叫都回報一次：記下最新的用量（左欄的訂閱用量條）
                    note_usage("claude", aid, claude_usage_windows(d.get("rate_limit_info") or {}))
                for ev in cli_events(d, tool_names, subs):
                    if ev.get("sub_model"):   # 子 agent 用了哪個模型：主 agent 依難度選的，要留得下證據
                        audit("subagent.model", aid, sub=ev.get("sub_name"), model=ev["sub_model"], engine=ENGINE_CLI)
                        ev = {k: v for k, v in ev.items() if k not in ("sub_model", "sub_name")}
                    # 額度提醒每次 API 呼叫都會來一筆，同一句話講一次就夠
                    if ev["kind"] == "msg" and ev["label"].startswith(("⏳", "⚠")):
                        # 頭上掛額度警示。這是目前【唯一】完全沒有身體投影的狀態：
                        # 先前只有工作串一行字，畫面上跟正常工作一模一樣。
                        rate_state[aid] = "alert" if ev["label"].startswith("⏳") else "warn"
                        await sync_emote(aid)
                        if ev["label"] in warned:
                            continue
                        warned.add(ev["label"])
                    await office_event({"v": 1, "agent": aid, "run": run, **ev})
                    if (aid == KANBAN and not nudged and (last_report.get(aid) or {}).get("phase") == "exec"   # 開會那輪 repo 本來就唯讀
                            and (rel := host_deliverable(ev))):
                        nudged = True
                        await kanban_host_wrote(aid, rel)
        await asyncio.wait_for(pump(), timeout=timeout or CLI_TIMEOUT)
        await proc.wait()
    except asyncio.TimeoutError:
        kill_tree(proc.pid)
        await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                            "detail": f"CLI 超過 {int(timeout or CLI_TIMEOUT)} 秒未收工，已中止"})
        done_sent = True
    except asyncio.CancelledError:
        kill_tree(proc.pid)              # 老闆按了中止——或橋正在關閉、把還在跑的任務一起取消
        await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                            "detail": "老闆中止了這個任務" if aid in stopped else "橋關閉或任務被取消，CLI 行程被中斷（不是老闆按的）"})
        done_sent = True
        raise
    finally:
        # 只收【自己的】：中止之後老闆可能已經派了新任務，cli_procs 裡放的是新的那個行程——
        # 以前這裡照單全收，新任務的 /stop、/steer 從此失靈，等著的審批也被這裡駁回（稽核筆記 P0）
        if cli_procs.get(aid) is proc:
            cli_procs.pop(aid, None)
            cli_turns.pop(aid, None)
            if fut := cli_permission.get(aid):        # 行程沒了，等著的審批也沒有意義
                if not fut.done():
                    fut.set_result((False, "CLI 行程已結束"))
        if not done_sent:
            # CLI 沒吐 result 就死了（崩潰、被殺、輸出壞掉）。不補這一筆的話，
            # 卡片會永遠停在「進行中」、NPC 永遠不回座位——watchdog 五分鐘後才兜底。
            err = ""
            if proc.stderr is not None:
                err = (await proc.stderr.read())[-200:].decode("utf-8", "replace").strip()
            what = "CLI 行程已結束" if aid in stopped else "CLI 異常結束"   # 中止後的 -9 是我們自己砍的，不是異常
            await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                                "detail": f"{what}（退出碼 {proc.returncode}）{('：' + err) if err else ''}"})


# ── Codex CLI：第三個引擎（OpenAI Codex，ChatGPT 訂閱登入）────────────────────────────
# 2026-09-17 Aaron 有了 Codex Pro，照 Claude Code 那條的做法接進來：`codex exec --json` 非互動、事件是 JSONL，
# 橋翻成 office 事件，投影（走位、泡泡、工作串、卡片、稽核、花費）一行不改。實測（0.154.0）：
#   thread.started {thread_id}｜turn.started｜item.started／item.completed {item:{type, …}}｜turn.completed {usage}
#   error {message}｜turn.failed {error:{message}}；item.type 見過 agent_message、command_execution、error（警告）
# - 人設：Codex 讀工作區的 AGENTS.md——橋本來就同步了那個檔，不用另外帶。
# - 接續：`codex exec resume <thread_id>`；老闆派的活接同一條（跟 Claude Code 的固定 session 同一個語意），班表每次開新的。
#   resume 不帶 -m 會換成 Codex 的「目前預設」（實測從 gpt-5.6-sol 被換成 gpt-6-astra 並警告），所以 resume 時帶回那條 thread 記錄的模型。
# - 訂閱計費：跟 Claude Code 同一個坑——子行程不帶 OPENAI_API_KEY／CODEX_API_KEY，免得它改走 API 計費。
# 2026-11-04 改走 `codex app-server`（JSON-RPC over stdio；openbot、t3code 也都這樣接 Codex），補上 exec 沒有的兩樣：
# - 插話：turn/steer（帶 expectedTurnId）把老闆的話塞進進行中的這一輪。實測 0.154：模型照做、同一輪收工。
# - 審批：approvalPolicy=on-request。實測 MCP 工具沒放行時來 mcpServer/elicitation/request（_meta.codex_approval_kind=
#   mcp_tool_call）→ 開審批卡等老闆。跳出沙箱的請求（指令／改檔／加權限）照舊一律拒：Claude Code 員工的
#   allowUnsandboxedCommands 是 false、shell 不連網是稽核 #2 的決定，換成 Codex 不能變成「老闆按一下就全開」。
#   （granular 政策能叫 Codex 自己不問，但要 experimentalApi，不用。）
# - 一個任務一支 app-server 行程，收工就收掉：跟 exec 一樣的生命週期，中止、逾時、接續 thread 的邏輯都不變。
CODEX_CMD = os.environ.get("OFFICE_CODEX_CMD", "codex")
CODEX_SANDBOX = os.environ.get("OFFICE_CODEX_SANDBOX", "workspace-write")   # read-only｜workspace-write（danger-full-access 由 codex_blocked 拒絕）
ENGINE_CODEX = "codex"
codex_model: dict[str, str] = {}     # aid -> Codex 上次實際跑的模型（從 rollout 的 turn_context 讀，供介面揭露）
codex_threads: dict[str, str] = {}   # "<aid>|<工作目錄>" -> thread id：老闆派的活接著同一條（隨 state 持久化）
codex_model_sent: dict[str, str] = {}   # aid -> 外殼替 Codex 選的模型（跟 Claude 那份 model_sent 分開：型號互不相通）


def codex_available() -> bool:
    return shutil.which(CODEX_CMD) is not None and not codex_blocked()


CODEX_HOME_DEFAULT = Path.home() / ".codex-office"


def codex_home() -> Path:
    """員工用的 CODEX_HOME：OFFICE_CODEX_HOME 有設就用它，否則 ~/.codex-office——不用改 .env，登入在外殼按一下就好。
    不會是你本人的 ~/.codex（codex_setup_problem 會擋）。"""
    return Path(os.environ.get("OFFICE_CODEX_HOME", "").strip() or CODEX_HOME_DEFAULT).expanduser()


def codex_logged_in() -> bool:
    return (codex_home() / "auth.json").exists()   # 實測 0.154：ChatGPT 登入存成 CODEX_HOME/auth.json（沒設 keyring）


def codex_setup_problem() -> str:
    """登入以外、使用者在畫面上解決不了的問題（空字串＝沒有）。2026-09-17 安全稽核 High #8：
    - 員工不能共用你本人的 ~/.codex：你的 ChatGPT 登入、把 /Users/mac 標成 trusted 的設定都會跟著走。
    - OFFICE_CODEX_SANDBOX=danger-full-access：完全關掉沙箱，跳出沙箱的請求又一律自動拒——沒有沙箱就沒有東西可拒，等於把機器交出去。"""
    if shutil.which(CODEX_CMD) is None:
        return "找不到 codex 指令"
    if CODEX_SANDBOX not in ("read-only", "workspace-write"):
        return f"OFFICE_CODEX_SANDBOX={CODEX_SANDBOX} 不允許（只接受 read-only 或 workspace-write）"
    try:
        if codex_home().resolve() == (Path.home() / ".codex").resolve():
            return "OFFICE_CODEX_HOME 指到你本人的 ~/.codex，請換一個獨立目錄"
    except OSError:
        pass
    return ""


def codex_blocked() -> str:
    """Codex 引擎為什麼不能用（空字串＝可以用）。"""
    if why := codex_setup_problem():
        return why
    return "" if codex_logged_in() else "還沒登入 Codex——在引擎選單旁按「登入 Codex」"


# ── Codex 登入：在外殼完成，不用開終端機 ──────────────────────────────────────────
# 走 `codex login --device-auth`：橋在員工的 CODEX_HOME 起登入行程，把它印的網址與一次性驗證碼交給外殼，
# 你在瀏覽器登入 ChatGPT、輸入驗證碼，行程拿到憑證寫進 auth.json 就結束。憑證只落在員工的 home，外殼碰不到。
# 不做「貼 API key」：橋還沒有驗證（安全稽核 #4），不在網頁上收金鑰。
codex_login_state: dict = {"status": "idle"}   # idle｜pending｜ok｜failed｜cancelled；pending 時帶 url、code、text
_codex_login_proc: asyncio.subprocess.Process | None = None
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CODEX_LOGIN_URL = re.compile(r"https://[\w.-]*openai\.com/\S*")         # 只認 OpenAI 的網址才給外殼做成連結
CODEX_LOGIN_CODE = re.compile(r"^\s*([A-Z0-9]{3,}(?:-[A-Z0-9]{3,})+)\s*$")   # 實測：「IJ0T-IU1ZX」自己一行


async def _codex_login_watch(proc: asyncio.subprocess.Process) -> None:
    """讀完登入行程的輸出（不讀會塞住管線），結束時依結果收尾。驗證碼 15 分鐘過期，多等一分鐘還沒結束就砍掉。"""
    global _codex_login_proc
    lines: list[str] = []
    try:
        async def pump() -> None:
            async for raw in proc.stdout:
                if codex_login_state.get("pid") != proc.pid:
                    continue   # 這一輪已經被取消或換成新的一輪：讀完就好，不寫狀態
                line = _ANSI.sub("", raw.decode("utf-8", "replace")).rstrip()
                lines.append(line)
                if not codex_login_state.get("url") and (m := CODEX_LOGIN_URL.search(line)):
                    codex_login_state["url"] = m.group(0)
                if not codex_login_state.get("code") and (m := CODEX_LOGIN_CODE.match(line)):
                    codex_login_state["code"] = m.group(1)
                codex_login_state["text"] = "\n".join(x for x in lines if x.strip())[-1500:]
            await proc.wait()
        await asyncio.wait_for(pump(), timeout=16 * 60)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
    finally:
        if _codex_login_proc is proc:
            _codex_login_proc = None
    if codex_login_state.get("pid") != proc.pid or codex_login_state.get("status") != "pending":
        return   # 已經被取消，或換成新的一輪
    if proc.returncode == 0 and codex_logged_in():
        codex_login_state.update(status="ok", url="", code="")
    else:
        tail = next((x for x in reversed(lines) if x.strip()), "")
        codex_login_state.update(status="failed", url="", code="", error=tail or f"登入行程結束（exit {proc.returncode}）")


@app.post("/office/codex/login")
async def office_codex_login(d: dict):
    """開始登入（要 JSON body：跨站的 simple request 觸發不了）。已經在登入中就回同一份，不重開。"""
    global _codex_login_proc
    if why := codex_setup_problem():
        return {"ok": False, "error": why}
    if codex_logged_in():
        codex_login_state.update(status="ok", url="", code="")
        return {"ok": True, **codex_login_state}
    if _codex_login_proc is not None and _codex_login_proc.returncode is None:
        return {"ok": True, **codex_login_state}
    home = codex_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = agent_env()
    env["CODEX_HOME"] = str(home)
    try:
        proc = await asyncio.create_subprocess_exec(
            CODEX_CMD, "login", "--device-auth", env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as e:
        return {"ok": False, "error": f"起不了 Codex 登入（{CODEX_CMD}）：{e}"}
    codex_login_state.clear()
    codex_login_state.update(status="pending", url="", code="", text="", error="", home=str(home), pid=proc.pid)
    _codex_login_proc = proc
    asyncio.create_task(_codex_login_watch(proc))
    for _ in range(100):   # 等驗證碼印出來（實測約一秒），外殼一次就拿得到；等不到也先回，外殼會輪詢
        if codex_login_state.get("code") or proc.returncode is not None:
            break
        await asyncio.sleep(0.1)
    return {"ok": True, **codex_login_state}


@app.get("/office/codex/login")
def office_codex_login_status():
    return {"ok": True, **codex_login_state, "logged_in": codex_logged_in()}


@app.delete("/office/codex/login")
async def office_codex_login_cancel():
    global _codex_login_proc
    proc, _codex_login_proc = _codex_login_proc, None
    if proc is not None and proc.returncode is None:
        proc.kill()
    if codex_login_state.get("status") == "pending":
        codex_login_state.update(status="cancelled", url="", code="")
    return {"ok": True, **codex_login_state}


def office_mcp_servers() -> dict[str, dict]:
    """員工 Claude Code profile 裡的 MCP 伺服器（CLAUDE_CONFIG_DIR/.claude.json 的 mcpServers）——辦公室工具的唯一來源，Codex 照抄。
    只收名稱合法、有 command（stdio）或只有 url 的；帶 headers 的 http 伺服器不抄（那通常是金鑰，不放進命令列）。"""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if not cfg:
        return {}
    try:
        servers = json.loads((Path(cfg).expanduser() / ".claude.json").read_text(encoding="utf-8")).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    return {k: v for k, v in servers.items() if re.fullmatch(r"[A-Za-z0-9_-]+", k) and isinstance(v, dict)
            and (v.get("command") or (v.get("url") and not v.get("headers")))}


def office_mcp_allowed() -> set[str]:
    """員工 Claude Code profile 整台放行的 MCP 伺服器（settings.json 的 permissions.allow 裡的 mcp__<名稱> 或 mcp__<名稱>__*）。"""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if not cfg:
        return set()
    try:
        allow = json.loads((Path(cfg).expanduser() / "settings.json").read_text(encoding="utf-8"))["permissions"]["allow"]
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    return {m.group(1) for x in allow if isinstance(x, str) and (m := re.fullmatch(r"mcp__([A-Za-z0-9_-]+?)(?:__\*)?", x))}


USER_AGENT_SKILLS = Path.home() / ".agents" / "skills"   # 你本人的跨工具技能目錄：Codex 不管 CODEX_HOME 都會讀


def codex_parity_args(aid: str, base: Path) -> list[str]:
    """讓 Codex 員工拿到跟 Claude Code 員工一樣的指令與工具（2026-09-17：同一個人設不該因為換廠商就換一種做事方式）。
    實測 0.154（codex debug prompt-input）：
    - Codex 讀 CODEX_HOME/AGENTS.md（共通守則，sync_office_guide 寫的）＋ 從 git 根往下到 cwd 的 AGENTS.md。
      project_root_markers=[] 讓它只讀 cwd 那一份——不管工作區是不是 git repo，結果都一樣。
    - 綁 repo 時 cwd 是 worktree：人設在上一層讀不到（Claude Code 會往上找 CLAUDE.md，Codex 不會），用 developer_instructions 帶。
    - 工具對照（personas/codex.md）也走 developer_instructions、每次都帶：AGENTS.md 在 Codex 裡是 user 訊息，
      排在任務文前面；實測任務文的「不要用 curl」蓋過了寫在 AGENTS.md 的對照。developer 訊息的優先序高於 user。
    - MCP：照抄員工 profile 的 mcpServers。網頁：開內建網頁搜尋（Claude Code 的 WebFetch／WebSearch 對應它，見 personas/codex.md）。
    - shell 不連網（稽核 #2，2026-09-24 Aaron 決定收回 9/18 的 B 案）：Codex 的網路只有全開／全關、沒有網域白名單，
      workspace-write 沙箱又讀得到整台機器——開著就是「讀金鑰＋送出去」一條龍。代價：內建網頁搜尋開不了 RSS、
      GitHub API、LinkedIn 訪客 API，這些來源在 Codex 上做不到（班表全走 CLI 引擎，不受影響）。
    - MCP 核准：跟 Claude Code 員工同一條權限線——profile 放行的伺服器設 approve，沒放行的每次跳審批卡
      （app-server 的 elicitation，見 codex_server_request；exec 時代是一律擋）。
    - 你本人的 ~/.agents/skills 關掉：Claude Code 員工看不到它們；實測 firecrawl 技能寫著「MUST replace WebFetch and WebSearch」，
      直接跟辦公室的工具對照打架。Codex 自己內建的技能（CODEX_HOME 底下）不動。"""
    out = ["-c", "project_root_markers=[]", "-c", 'web_search="live"',
           # 辦公室的記憶制度是「提案→老闆放行」（cogito 那套）。Codex 自己的記憶沒有放行關卡、也投影不到畫面，
           # 所以明確關掉——上游目前預設就是關的，但那是上游的預設，不是我們的決定。
           "-c", "features.memories=false"]
    toml = lambda v: json.dumps(str(v), ensure_ascii=False)   # JSON 字串就是合法的 TOML 字串；ensure_ascii=False 避免 emoji 變成 TOML 不收的代理對
    allowed = office_mcp_allowed()
    for name, srv in office_mcp_servers().items():
        if srv.get("command"):
            parts = [f"command={toml(srv['command'])}"]
            if srv.get("args"):
                parts.append("args=[" + ", ".join(toml(a) for a in srv["args"]) + "]")
            if isinstance(srv.get("env"), dict) and srv["env"]:
                # ponytail: env 值會出現在命令列（同機同帳號看得到）；哪天有伺服器要金鑰，改用 env_vars 從子行程環境帶
                parts.append("env={" + ", ".join(f"{toml(k)}={toml(v)}" for k, v in srv["env"].items()) + "}")
        else:
            parts = [f"url={toml(srv['url'])}"]
        if name in allowed:
            parts.append('default_tools_approval_mode="approve"')
        out += ["-c", f"mcp_servers.{name}={{{', '.join(parts)}}}"]
    if skills := sorted(USER_AGENT_SKILLS.glob("*/SKILL.md")):
        out += ["-c", "skills.config=[" + ", ".join(f"{{path={toml(p)}, enabled=false}}" for p in skills) + "]"]
    home = CHANNELS_DIR / f"office_{aid}" if CHANNELS_DIR else None
    src = persona_md(aid)
    try:
        in_worktree = home is not None and base.resolve() != home.resolve()
    except OSError:
        in_worktree = True
    dev = [persona_text(aid, persona_body(aid))] if in_worktree and aid in agents and src.exists() else []
    if CODEX_GUIDE_SRC.exists():
        dev.append(CODEX_GUIDE_SRC.read_text(encoding="utf-8"))
    if dev:
        out += ["-c", "developer_instructions=" + toml("\n\n".join(x.strip() for x in dev) + "\n")]
    return out


CODEX_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")   # 讀不到型號清單時，長得像型號名稱的才收


def codex_model_list() -> list[dict]:
    """Codex 可選的模型：讀 Codex 自己的 models_cache.json（它向 OpenAI 拿、依帳號方案過濾過的清單），
    只列 visibility=list 的、照 priority 排。員工的 CODEX_HOME 還沒跑過就退回你本人的 ~/.codex 那份；都沒有就空（選單只剩「Codex 預設」）。"""
    for home in (codex_home(), Path.home() / ".codex"):
        try:
            data = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ms = [m for m in (data.get("models") or []) if isinstance(m, dict) and m.get("slug") and m.get("visibility", "list") == "list"]
        ms.sort(key=lambda m: (m.get("priority") if isinstance(m.get("priority"), int) else 999, str(m["slug"])))
        return [{"id": str(m["slug"]), "name": str(m.get("display_name") or m["slug"]), "description": str(m.get("description") or ""),
                 # 這個型號收哪些 reasoning effort、沒指定時用哪個（Codex 自己的清單寫的；gpt-5.5 只到 xhigh，新的到 ultra）
                 "efforts": [str(x.get("effort")) for x in m.get("supported_reasoning_levels") or [] if isinstance(x, dict) and x.get("effort")],
                 "default_effort": str(m.get("default_reasoning_level") or "")} for m in ms]
    return []


def codex_effort_for(aid: str, model: str) -> str:
    """Codex 這次帶哪個力度：選過的，而且這個型號收（清單查不到型號就不擋——交給 Codex 判斷）；否則空＝它的預設。"""
    want = codex_effort_pick.get(aid, "")
    known = next((m["efforts"] for m in codex_model_list() if m["id"] == model), [])
    return want if want and (not known or want in known) else ""


def codex_rollout(tid: str) -> Path | None:
    """thread 的完整紀錄檔（$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<時間>-<thread_id>.jsonl）。找不到＝那條不能接。"""
    if not tid:
        return None
    return next((codex_home() / "sessions").glob(f"*/*/*/rollout-*-{tid}.jsonl"), None)


def codex_thread_model(tid: str) -> str:
    """那條 thread 最後一輪實際用的模型（rollout 的 turn_context）。事件串流不報模型，只有這裡有。"""
    f = codex_rollout(tid)
    if f is None:
        return ""
    model = ""
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        if '"turn_context"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "turn_context":
            model = str((d.get("payload") or {}).get("model") or model)
    return model


CODEX_APPROVAL = "on-request"   # 審批政策（見上方說明）：MCP 未放行的來問，跳出沙箱的橋一律拒
codex_rpc: dict[str, "CodexRpc"] = {}   # aid -> 正在跑的 app-server 連線（插話要找它；也用來分辨 cli_procs 裡哪支是 Codex）


def proc_engine(aid: str) -> str:
    """cli_procs 裡這個人的行程是哪個引擎（Claude Code 與 Codex 共用那張表）。"""
    return ENGINE_CODEX if aid in codex_rpc else ENGINE_CLI


class CodexRpcError(Exception):
    pass


class CodexRpc:
    """codex app-server 的 JSON-RPC：stdio、一行一則 JSON、不帶 jsonrpc 欄位（實測 0.154）。
    回應由 run_codex_task 的讀取迴圈交給 resolve()；行程沒了就 fail_all()，等著的呼叫不會卡到逾時。"""

    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc
        self.n = 0
        self.waiting: dict[int, asyncio.Future] = {}
        self.thread = ""
        self.turn = ""
        self.mcp_item: dict = {}   # 最近開始的 MCP 工具呼叫：elicitation 請求本身不帶工具名稱，從這裡補

    async def _send(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def call(self, method: str, params: dict, timeout: float = 60.0) -> dict:
        self.n += 1
        i = self.n
        fut = asyncio.get_running_loop().create_future()
        self.waiting[i] = fut
        try:
            await self._send({"id": i, "method": method, "params": params})
            r = await asyncio.wait_for(fut, timeout)
        finally:
            self.waiting.pop(i, None)
        if "error" in r:
            raise CodexRpcError(str((r.get("error") or {}).get("message") or r["error"])[:300])
        return r.get("result") or {}

    async def notify(self, method: str) -> None:
        await self._send({"method": method})

    async def reply(self, rid, result: dict | None = None, error: str = "") -> None:
        await self._send({"id": rid, "error": {"code": -32000, "message": error}} if error else {"id": rid, "result": result or {}})

    def resolve(self, d: dict) -> None:
        if (fut := self.waiting.get(d.get("id"))) and not fut.done():
            fut.set_result(d)

    def fail_all(self, why: str) -> None:
        for fut in self.waiting.values():
            if not fut.done():
                fut.set_result({"error": {"message": why}})


def codex_cmd_text(it: dict) -> str:
    """app-server 給的指令是包過一層的（/bin/zsh -lc '…'）；只有一個動作時用它解析好的那段，給人看的是原本那句。"""
    acts = it.get("commandActions") or []
    if len(acts) == 1 and isinstance(acts[0], dict) and acts[0].get("command"):
        return str(acts[0]["command"])
    return str(it.get("command") or "")


def codex_events(d: dict) -> list[dict]:
    """一則 app-server 通知 → 零到多筆 office 事件（收工、用量、審批在 run_codex_task 處理）。
    沒見過的 item 型別照樣投影成工具事件（名稱就是型別），寧可多一行不認得的，也不要無聲吃掉。"""
    m, p = d.get("method"), d.get("params") or {}
    out: list[dict] = []
    if m in ("item/started", "item/completed"):
        it = p.get("item") or {}
        typ = str(it.get("type") or "")
        done = m == "item/completed"
        if typ == "userMessage":   # 派工文字與插話：橋送出去時自己記過了
            return out
        if typ == "agentMessage":
            if done and str(it.get("text") or "").strip():
                out.append({"kind": "msg", "label": str(it["text"])})
        elif typ == "reasoning":
            if done:
                out.append({"kind": "think", "label": ""})
        elif typ == "commandExecution":
            if not done:
                out.append({"kind": "tool", "label": "shell", "detail": codex_cmd_text(it)})
            else:
                ok = it.get("exitCode") in (0, None) and str(it.get("status") or "completed") == "completed"
                out.append({"kind": "result" if ok else "error", "label": "shell",
                            "detail": str(it.get("aggregatedOutput") or "").strip()[:400]})
        elif typ == "webSearch":
            if not done:
                out.append({"kind": "tool", "label": "web_search", "detail": str(it.get("query") or "")})
        elif typ == "mcpToolCall":
            name = f"mcp:{it.get('server', '')}.{it.get('tool', '')}"
            if not done:
                out.append({"kind": "tool", "label": name, "detail": json.dumps(it.get("arguments"), ensure_ascii=False)[:400]})
            else:
                bad = str(it.get("status") or "") in ("failed", "declined", "error")
                body = (it.get("error") or {}).get("message") if bad and isinstance(it.get("error"), dict) else it.get("result")
                if isinstance(body, dict) and isinstance(body.get("content"), list):   # MCP 的結果：只留文字段落給人看
                    body = "\n".join(str(x.get("text") or "") for x in body["content"] if isinstance(x, dict)).strip() or body
                out.append({"kind": "error" if bad else "result", "label": name,
                            "detail": (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False))[:400]})
        else:   # fileChange、dynamicToolCall、…：先照型別名投影
            name = typ or "tool"
            detail = json.dumps({k: v for k, v in it.items() if k not in ("id", "type", "status") and v is not None},
                                ensure_ascii=False)[:400]
            if not done:
                out.append({"kind": "tool", "label": name, "detail": detail})
            else:
                bad = str(it.get("status") or "") in ("failed", "declined", "error")
                out.append({"kind": "error" if bad else "result", "label": name, "detail": detail})
    elif m == "error":
        e = p.get("error") or {}
        out.append({"kind": "msg", "label": f"⚠ {str(e.get('message') or '')[:300]}" + ("（Codex 會自動重試）" if p.get("willRetry") else "")})
    elif m == "warning":
        out.append({"kind": "msg", "label": f"⚠ {str(p.get('message') or '')[:300]}"})
    return out


async def codex_server_request(aid: str, rpc: CodexRpc, d: dict) -> None:
    """app-server 反過來問我們的請求。MCP 工具核准 → 審批卡；跳出沙箱 → 一律拒；其他 → 回錯誤。
    每一種都一定要回：不回的話那個工具呼叫就一直卡著，直到整個任務逾時。"""
    m, p, rid = str(d.get("method") or ""), d.get("params") or {}, d.get("id")
    meta = p.get("_meta") if isinstance(p.get("_meta"), dict) else {}
    try:
        if m == "mcpServer/elicitation/request" and meta.get("codex_approval_kind") == "mcp_tool_call":
            server = str(p.get("serverName") or "?")
            tool = str(rpc.mcp_item.get("tool") or "") if rpc.mcp_item.get("server") == server else ""
            if not tool and (hit := re.search(r'run tool "([^"]+)"', str(p.get("message") or ""))):
                tool = hit.group(1)
            name = f"mcp__{server}__{tool or '?'}"   # 跟 Claude Code 的審批卡同一種寫法
            params = json.dumps(meta.get("tool_params"), ensure_ascii=False) if meta.get("tool_params") is not None else ""
            if aid in sched_running:
                log_ev(aid, f"⛔ 班表任務無人值守，需審批的操作一律拒絕：{name}｜{params[:120]}")
                audit("policy.denied", aid, tool=name, params=params[:300], reason="unattended", engine=ENGINE_CODEX)
                await rpc.reply(rid, {"action": "decline"})
                return
            allowed, why = await boss_approval(aid, name, params, "codex-" + uuid.uuid4().hex[:12], ENGINE_CODEX)
            await rpc.reply(rid, {"action": "accept", "content": {}} if allowed else {"action": "decline"})
            return
        if m in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/permissions/requestApproval",
                 "execCommandApproval", "applyPatchApproval"):
            what = str(p.get("command") or p.get("reason") or p.get("grantRoot") or json.dumps(p.get("permissions"), ensure_ascii=False) or "")[:200]
            log_ev(aid, f"⛔ Codex 想跳出沙箱：{what}——辦公室規定員工不能跳出沙箱，已自動拒絕")
            audit("policy.denied", aid, tool=m, params=what, reason="sandbox-escape", engine=ENGINE_CODEX)
            if m in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                await rpc.reply(rid, {"decision": "decline"})
            else:
                await rpc.reply(rid, error="辦公室規定員工不能跳出沙箱，已拒絕")
            return
        await rpc.reply(rid, error=f"辦公室不支援 {m}" + ("（沒人能即時回答問題：照你的判斷做，或在報告裡說明）" if "requestUserInput" in m else ""))
    except (OSError, ConnectionError, RuntimeError):
        pass   # 行程已經沒了：沒有人要聽這個回覆


async def codex_steer(aid: str, text: str) -> bool:
    """插話：turn/steer 塞進進行中的這一輪。送不進去（這輪剛收工、行程沒了）回 False，不假裝送了。"""
    rpc = codex_rpc.get(aid)
    # 剛派工時 app-server 還在握手、這一輪還沒開（實測要幾秒）：老闆一派完就補一句很常見，等這一輪開了再送
    for _ in range(100):
        if rpc is None or codex_rpc.get(aid) is not rpc:
            return False
        if rpc.thread and rpc.turn:
            break
        await asyncio.sleep(0.2)
    else:
        return False
    try:
        await rpc.call("turn/steer", {"threadId": rpc.thread, "expectedTurnId": rpc.turn,
                                      "input": [{"type": "text", "text": text}]}, timeout=15)
    except (CodexRpcError, asyncio.TimeoutError, OSError, ConnectionError, RuntimeError):
        return False
    return True


async def run_codex_task(aid: str, text: str, cwd: Path | None = None, model: str = "", fresh: bool = False,
                         effort: str = "", notes: tuple = (), timeout: float = 0) -> None:
    """在員工工作區開一支 `codex app-server`、跑一輪，事件翻成 office 事件（投影同 run_cli_task）。"""
    base = cwd or agent_dir(aid) or (CHANNELS_DIR / f"office_{aid}" if CHANNELS_DIR else None)
    if base is None:
        await office_event({"v": 1, "agent": aid, "kind": "start", "label": text[:80], "engine": ENGINE_CODEX})
        await office_event({"v": 1, "agent": aid, "kind": "done", "label": "error", "detail": "未設 OFFICE_WORKSPACES，沒有工作區可跑"})
        return
    base.mkdir(parents=True, exist_ok=True)
    key = f"{aid}|{base.resolve()}"
    tid = "" if fresh else codex_threads.get(key, "")
    if tid and codex_rollout(tid) is None:
        tid = ""   # 那條紀錄不在了（換了 CODEX_HOME、被清掉）：開新的，工作串會講
    want = model or (codex_thread_model(tid) if tid else "") or os.environ.get("OFFICE_CODEX_MODEL", "").strip()
    argv = [CODEX_CMD, "app-server", *codex_parity_args(aid, base)]
    if effort:
        argv += ["-c", f"model_reasoning_effort={effort}"]
    await office_event({"v": 1, "agent": aid, "kind": "start", "label": text[:80], "detail": str(base),
                        "engine": ENGINE_CODEX, "session": tid, "effort": effort})
    for n in notes:   # 同 run_cli_task：派工時的說明寫進【這張】卡
        log_ev(aid, n)
    # 這一次執行＝剛開出來的那張卡（稽核筆記 P0）。之後每個事件都帶著它：中止後才到的收尾、
    # 被砍掉的舊行程吐出來的 done，都只能作用在自己那張卡，碰不到老闆接著派的新任務。
    run = (last_report.get(aid) or {}).get("id")
    if not tid and not fresh and key in codex_threads:
        log_ev(aid, "ℹ 找不到上次的 Codex 對話紀錄，這次開一條新的")
    env = agent_env()   # 白名單：OPENAI_API_KEY／CODEX_API_KEY 不在裡面（否則改走 API 計費），橋的交付與審批金鑰也不在
    env["CODEX_HOME"] = str(codex_home())   # 一定帶：不帶的話 Codex 會退回你本人的 ~/.codex
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(base), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=1 << 22)
    except OSError as e:
        await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error", "detail": f"起不了 Codex（{CODEX_CMD}）：{e}"})
        return
    rpc = CodexRpc(proc)
    cli_procs[aid] = proc   # 中止走同一條（/stop 砍 cli_procs 裡的行程）
    codex_rpc[aid] = rpc
    finished: asyncio.Future = asyncio.get_running_loop().create_future()   # 這一輪的 turn（收工），或 None（行程先沒了）
    usage = {"in": 0, "out": 0, "cache_read": 0, "cache_create": 0}
    asks: set[asyncio.Task] = set()
    done_sent = False
    thread = tid

    async def pump() -> None:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            m = d.get("method")
            if m is None:
                rpc.resolve(d)
                continue
            if "id" in d:   # 反過來問我們的（審批）：等老闆要好幾分鐘，不能擋住讀取
                t = asyncio.create_task(codex_server_request(aid, rpc, d))
                asks.add(t)
                t.add_done_callback(asks.discard)
                continue
            p = d.get("params") or {}
            if m == "turn/started":
                rpc.turn = str((p.get("turn") or {}).get("id") or rpc.turn)
            elif m == "account/rateLimits/updated":   # Codex 訂閱的用量（左欄的訂閱用量條）
                rl = p.get("rateLimits") or {}
                note_usage("codex", aid, codex_usage_windows(rl), str(rl.get("planType") or ""))
            elif m == "thread/tokenUsage/updated":   # 每次模型呼叫一則，last＝那一次；加總＝這一輪
                last = (p.get("tokenUsage") or {}).get("last") or {}
                for k, src in (("in", "inputTokens"), ("out", "outputTokens"), ("cache_read", "cachedInputTokens"),
                               ("cache_create", "cacheWriteInputTokens")):
                    usage[k] += int(last.get(src) or 0)
            elif m == "turn/completed":
                turn = p.get("turn") or {}
                if not rpc.turn or turn.get("id") == rpc.turn:
                    if not finished.done():
                        finished.set_result(turn)
            else:
                it = p.get("item") or {}
                if m == "item/started" and it.get("type") == "mcpToolCall":
                    rpc.mcp_item = it
                for ev in codex_events(d):
                    await office_event({"v": 1, "agent": aid, "run": run, **ev})
        rpc.fail_all("Codex 行程已結束")
        if not finished.done():
            finished.set_result(None)

    async def drive() -> dict | None:
        nonlocal thread
        await rpc.call("initialize", {"clientInfo": {"name": "pixel-office", "title": "Pixel Office", "version": "1"}})
        await rpc.notify("initialized")
        params: dict = {"cwd": str(base), "sandbox": CODEX_SANDBOX, "approvalPolicy": CODEX_APPROVAL}
        if want:
            params["model"] = want
        r: dict = {}
        if thread:
            try:
                r = await rpc.call("thread/resume", {"threadId": thread, **params})
            except CodexRpcError as e:
                log_ev(aid, f"ℹ 接不回上次的 Codex 對話（{e}），這次開一條新的")
                thread = ""
        if not thread:
            r = await rpc.call("thread/start", params)
        thread = str((r.get("thread") or {}).get("id") or "")
        rpc.thread = thread
        if m := str(r.get("model") or ""):
            codex_model[aid] = m
            globals()["_dirty"] = True
        if thread and not fresh and codex_threads.get(key) != thread:
            codex_threads[key] = thread
            globals()["_dirty"] = True
        card = last_report.get(aid)
        if thread and card and card.get("status") == "working" and card.get("engine") == ENGINE_CODEX and card.get("session") != thread:
            card["session"] = thread   # 新 thread 的 id 開跑後才知道：補回卡上（開卡時填的是頻道名的預設值）
            audit("codex.thread", aid, card=card.get("id"), session=thread, engine=ENGINE_CODEX)
        t = await rpc.call("turn/start", {"threadId": thread, "input": [{"type": "text", "text": text}]})
        rpc.turn = rpc.turn or str((t.get("turn") or {}).get("id") or "")
        return await finished

    reader = asyncio.create_task(pump())
    try:
        try:
            turn = await asyncio.wait_for(drive(), timeout=timeout or CLI_TIMEOUT)
        except CodexRpcError as e:   # 握手、開 thread、開這一輪任何一步被拒——或行程先沒了（那就走下面「行程已結束」）
            turn = None if finished.done() and finished.result() is None else {"status": "failed", "error": {"message": str(e)}}
        done_sent = turn is not None
        if turn is not None:
            m = codex_thread_model(thread) or codex_model.get(aid, "")
            if m:
                codex_model[aid] = m
                globals()["_dirty"] = True
            st = str(turn.get("status") or "")
            if st == "completed":
                ev = {"v": 1, "agent": aid, "kind": "done", "label": "ok", "detail": "", "model": m}
                if any(usage.values()):
                    ev["usage"] = usage
                await office_event({**ev, "run": run})
            else:
                msg = str((turn.get("error") or {}).get("message") or ("Codex 這一輪被中斷" if st == "interrupted" else "Codex 回報失敗"))
                await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error", "detail": msg[:300], "model": m})
    except asyncio.TimeoutError:
        await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                            "detail": f"Codex 超過 {int(timeout or CLI_TIMEOUT)} 秒未收工，已中止"})
        done_sent = True
    except asyncio.CancelledError:
        await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                            "detail": "老闆中止了這個任務" if aid in stopped else "橋關閉或任務被取消，Codex 行程被中斷（不是老闆按的）"})
        done_sent = True
        raise
    finally:
        # app-server 不會自己結束：收工、逾時、中止都在這裡收掉（連它開的 MCP 伺服器）
        kill_tree(proc.pid)
        if cli_procs.get(aid) is proc:   # 只收自己的（同 run_cli_task：新任務的行程別被舊的收尾拿掉）
            cli_procs.pop(aid, None)
            codex_rpc.pop(aid, None)
            if (fut := cli_permission.get(aid)) and not fut.done():   # 行程沒了，等著的審批也沒有意義
                fut.set_result((False, "Codex 行程已結束"))
        for t in list(asks):
            t.cancel()
        reader.cancel()
        if not done_sent:
            err = ""
            if proc.stderr is not None:
                try:
                    err = (await asyncio.wait_for(proc.stderr.read(), 2))[-200:].decode("utf-8", "replace").strip()
                except asyncio.TimeoutError:
                    pass
            await proc.wait()
            what = "Codex 行程已結束" if aid in stopped else "Codex 異常結束"
            await office_event({"v": 1, "agent": aid, "run": run, "kind": "done", "label": "error",
                                "detail": f"{what}（退出碼 {proc.returncode}）{('：' + err) if err else ''}"})


def trace_codex(session: str, t0: float, t1: float) -> tuple[list[dict], str]:
    """讀 Codex 的 rollout：助理訊息、工具呼叫與結果。Codex 注入的 developer 訊息與 <…> 包起來的系統內容不列。"""
    f = codex_rollout(session)
    if f is None:
        return [], ""
    steps: list[dict] = []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") != "response_item":
            continue
        at = _iso_epoch(d.get("timestamp", ""))
        if not (t0 - 5 <= at <= t1):
            continue
        p = d.get("payload") or {}
        typ = p.get("type")
        if typ == "message" and p.get("role") in ("user", "assistant"):
            body = "\n".join(str(x.get("text", "")) for x in (p.get("content") or []) if isinstance(x, dict)).strip()
            if body and not body.startswith("<"):
                steps.append({"at": _hhmmss(at), "kind": p["role"], "name": "", "text": _clip(body), "ok": True})
        elif typ in ("custom_tool_call", "function_call", "local_shell_call"):
            steps.append({"at": _hhmmss(at), "kind": "tool_use", "name": str(p.get("name") or typ),
                          "text": _clip(p.get("input") or p.get("arguments") or p.get("action") or ""), "ok": True})
        elif typ in ("custom_tool_call_output", "function_call_output", "local_shell_call_output"):
            out = p.get("output")
            if isinstance(out, list):
                out = "\n".join(str(x.get("text", "")) for x in out if isinstance(x, dict))
            steps.append({"at": _hhmmss(at), "kind": "tool_result", "name": "", "text": _clip(out or ""), "ok": True})
        elif typ == "reasoning":
            summary = "\n".join(str(x.get("text", "")) for x in (p.get("summary") or []) if isinstance(x, dict)).strip()
            if summary:   # 只有摘要才列；加密的推理內容不列，列了只是一行空白假裝有推理
                steps.append({"at": _hhmmss(at), "kind": "thinking", "name": "", "text": _clip(summary), "ok": True})
    return steps, str(f)


# ── CLI 的人工介入：審批（PermissionRequest hook → 橋）與插話（stream-json stdin）───────────
# -p 模式沒有人能回答權限提問，先前一律變成拒絕、中途也插不了話。Claude Code 有兩個為此準備的入口：
# PermissionRequest hook（tools/office_permission_hook.py，橋啟動時同步進員工 profile）把請求送來這裡，
# 橋開審批卡、等老闆決定；--input-format stream-json 讓 stdin 保持開著，/steer 就是再送一則使用者訊息。
# 投影不用改：審批卡、倒數、走到老闆房門口，全部沿用 cogito 那條。
HOOK_SCRIPT = Path(__file__).parent / "tools" / "office_permission_hook.py"
# 工具守門（PreToolUse）：員工呼叫高風險 MCP 工具前用白名單檢查參數。matcher 是 Claude Code 的工具名樣式。
# 2026-09-17 安全稽核 Critical #1：jobspy MCP 把參數拼進 shell 字串執行——根本修法（改參數陣列）之前先擋在這裡。
GUARD_SCRIPT = Path(__file__).parent / "tools" / "office_tool_guard.py"
GUARD_MATCHER = "mcp__jobspy__.*"
# 記憶落帳（PostToolUse）：員工自己寫的記憶檔要對得回「誰、哪張卡、什麼時候」（2026-09-18 資料留存說明書第 6 類驗收）。
MEMORY_SCRIPT = Path(__file__).parent / "tools" / "office_memory_hook.py"
MEMORY_MATCHER = "Write|Edit"
CLI_APPROVAL_S = float(os.environ.get("OFFICE_CLI_APPROVAL_S", "300"))   # 無人回應就自動拒絕（與 cogito 同款 5 分鐘）
cli_permission: dict[str, asyncio.Future] = {}   # aid -> 等老闆決定的 future（allow?, why）
cli_turns: dict[str, int] = {}                    # aid -> 還要等幾個 result 才算收工（1 ＋ 插話數）
cli_session_of: dict[str, str] = {}               # aid -> 這次跑的 session id（hook 用 cwd 認人，這是備援）
CWD_AGENT_RE = re.compile(r"/office_(kanban|p\d+)(?:/|$)")


def project_mcp_servers() -> set[str]:
    """員工工作區往上找到的第一份 .mcp.json 裡的伺服器名（Claude Code 會當成專案 MCP 自動載入的那些）。"""
    if CHANNELS_DIR is None:
        return set()
    for d in (CHANNELS_DIR, *CHANNELS_DIR.parents):
        if d == Path.home() or d == d.parent:
            break
        if (f := d / ".mcp.json").is_file():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return set()
            return set((data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else data) or {})
    return set()


def sync_office_hook() -> str:
    """把辦公室的三個 hook 掛進員工 profile 的 settings.json（CLAUDE_CONFIG_DIR）。回 wrote／same／skip。
    - PermissionRequest：審批 hook（權限請求交給辦公室審批）
    - PreToolUse：工具守門（jobspy MCP 的參數白名單；2026-09-17 安全稽核 Critical #1）
    - PostToolUse：記憶落帳（員工寫 memory/*.md 就記一筆；2026-09-18 資料留存說明書第 6 類）
    掛在 profile 而不是各工作區：權限線是辦公室的制度，不該每個員工各一份、漏一個就變成無聲拒絕或無聲放行。"""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if not cfg:
        return "skip"
    p = Path(cfg).expanduser() / "settings.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except ValueError:
        print(f"⚠ {p} 不是合法 JSON，審批 hook 與工具守門都沒掛上——CLI 員工的權限請求會一律被拒、jobspy 參數沒人檢查")
        return "skip"
    # hook 是被當成執行檔叫的（/bin/sh <路徑>）：少了 x 位元就是 Permission denied、而且是不擋人的錯——
    # 記憶落帳那支從上線就沒有 x，一次都沒跑過，沒人發現（2026-10-01 抽查記憶檔時才查到）
    for script in (HOOK_SCRIPT, GUARD_SCRIPT, MEMORY_SCRIPT):
        try:
            if not os.access(script, os.X_OK):
                script.chmod(script.stat().st_mode | 0o111)
        except OSError:
            pass
    changed = False
    # 員工的 MCP 由辦公室自己指定，不繼承工作區所在 repo 的 .mcp.json（issue #1）：員工工作區在 cogito-agent 的 git repo 底下，
    # Claude Code 會自動載入那份——於是員工拿到沒有網域限制的 playwright、根在 /tmp 的 filesystem，沒有人決定過要給。
    # 瀏覽器改走辦公室的 browser（tools/office_browser_mcp.py，只放行白名單網域）。被改掉的下次啟動改回來。
    if names := sorted(project_mcp_servers()):
        if d.get("enableAllProjectMcpServers") is not False:
            d["enableAllProjectMcpServers"] = False
            changed = True
        have = d.get("disabledMcpjsonServers") if isinstance(d.get("disabledMcpjsonServers"), list) else []
        if missing := [n for n in names if n not in have]:
            d["disabledMcpjsonServers"] = have + missing
            changed = True
    for event, matcher, want in (
            ("PermissionRequest", "", {"type": "command", "command": str(HOOK_SCRIPT), "timeout": int(CLI_APPROVAL_S) + 300}),
            ("PreToolUse", GUARD_MATCHER, {"type": "command", "command": str(GUARD_SCRIPT), "timeout": 10}),
            ("PostToolUse", MEMORY_MATCHER, {"type": "command", "command": str(MEMORY_SCRIPT), "timeout": 10})):
        entries = d.setdefault("hooks", {}).setdefault(event, [])
        # 同名腳本、不同路徑＝別的副本留下的（搬過目錄、隔離測試沒把 profile 隔開）：那支多半已經不在，
        # 每次都報錯；在的話又是舊版。清掉（2026-10-01 在真的 profile 裡清出三條指向 scratchpad 的）
        name = Path(want["command"]).name
        for entry in entries:
            hooks = entry.get("hooks", [])
            keep = [h for h in hooks if not (Path(str(h.get("command", ""))).name == name and h.get("command") != want["command"])]
            if len(keep) != len(hooks):
                entry["hooks"] = keep
                changed = True
        entries[:] = [e for e in entries if e.get("hooks")]
        found = None
        for entry in entries:
            for h in entry.get("hooks", []):
                if h.get("command") == want["command"]:
                    found = (entry, h)
        if found is None:
            entries.append({"matcher": matcher, "hooks": [want]})
            changed = True
        else:
            entry, h = found
            if h.get("timeout") != want["timeout"]:
                h["timeout"] = want["timeout"]
                changed = True
            if entry.get("matcher", "") != matcher:   # 守門的對象被改掉＝等於沒守，改回來
                entry["matcher"] = matcher
                changed = True
    if not changed:
        return "same"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"審批 hook／工具守門／記憶落帳已同步進 {p}")
    return "wrote"


# ── 記憶落帳：員工自己寫的記憶，辦公室要答得出「誰、哪張卡、什麼時候、哪個檔」──────────────
# 2026-09-18 資料留存說明書第 6 類的驗收：抽查記憶檔，要能在工作串找到那一筆寫入。先前兩個引擎都沒有：
# cogito 只寫「老闆放行了記憶提案」（沒有檔名），CLI 那份橋根本沒碰過。
# 兩條進料：PostToolUse hook（CLI，當下就知道是誰的 cwd）與 30 秒一輪的掃描（cogito 寫的檔、hook 沒送到的）。
memory_seen: dict[str, float] = {}   # 記憶檔路徑 -> 已經記過的 mtime（隨 state 持久化，重啟不重複記）


def employee_memory_dir(aid: str) -> Path | None:
    """這位員工自己的 Claude Code 自動記憶目錄（CLAUDE_CONFIG_DIR/memory/<代號>）。
    以前全員共用一份：記憶是按 git 根存的，所有工作區都在同一個 repo 底下（2026-11-10 盤點：49 則混在一起，
    索引 21.8K、離 25KB 的載入上限不遠）。路徑裡要有 /memory/：記憶落帳的 hook 靠它認檔。"""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(cfg).expanduser() / "memory" / aid if cfg and aid in agents else None


def cli_memory_args(aid: str) -> list[str]:
    """派工時把自動記憶指到這個人自己的目錄。實測（2026-11-10，Claude Code 2.1.319）：--settings 的 autoMemoryDirectory
    逐行程生效、目錄不存在會自己建（先建好，免得它先試 Bash mkdir 被拒）、寫入不用審批、下一輪讀得回來、共用那份完全不動。"""
    d = employee_memory_dir(aid)
    if d is None:
        return []
    d.mkdir(parents=True, exist_ok=True)
    return ["--settings", json.dumps({"autoMemoryDirectory": str(d)}, ensure_ascii=False)]


MEMORY_INDEX_LINES, MEMORY_INDEX_BYTES = 200, 25000   # Claude Code 開工時只載入索引的前 200 行或 25KB（取先到者）


def memory_usage(aid: str) -> dict | None:
    """這位員工的記憶：幾則、索引多長（離載入上限多遠）。超過上限的部分開工時不會被載入。"""
    d = employee_memory_dir(aid)
    if d is None or not d.is_dir():
        return None
    idx = d / "MEMORY.md"
    text = idx.read_text(encoding="utf-8", errors="replace") if idx.is_file() else ""
    return {"notes": sum(1 for f in d.glob("*.md") if f.name != "MEMORY.md"), "index_lines": len(text.splitlines()),
            "index_bytes": len(text.encode("utf-8")), "limit_lines": MEMORY_INDEX_LINES, "limit_bytes": MEMORY_INDEX_BYTES}


def memory_roots() -> list[tuple[str, Path]]:
    """(員工代號, 記憶目錄)。每人一份的（employee_memory_dir）認得是誰；舊的共用池子（按專案根存，
    員工的工作區都在 cogito workspace 底下＝同一個根）認不出是誰寫的——代號留空，照實記。"""
    out: list[tuple[str, Path]] = []
    if CHANNELS_DIR is not None:
        out += [(aid, CHANNELS_DIR / f"office_{aid}" / ".claw" / "memory") for aid in agents]
    out += [(aid, d) for aid in agents if (d := employee_memory_dir(aid)) is not None]
    if cfg := os.environ.get("CLAUDE_CONFIG_DIR"):
        for d in sorted((Path(cfg).expanduser() / "projects").glob("*/memory")):
            m = re.search(r"office-(kanban|p\d+)(?:-|$)", d.parent.name)
            out.append((m.group(1) if m and m.group(1) in agents else "", d))
    return out


def record_memory(aid: str, path: Path, via: str, quiet: bool = False) -> bool:
    """記一筆記憶檔寫入（帳本＋那位員工的工作串）。同一個檔 mtime 沒變就不重複記。
    quiet＝只落帳不寫工作串：首次盤點的是【以前就寫好的】檔，寫進今天的卡等於謊報寫入時間。"""
    global _dirty
    try:
        mt = path.stat().st_mtime
    except OSError:
        return False
    if memory_seen.get(str(path)) == mt:
        return False
    memory_seen[str(path)] = mt
    _dirty = True
    # 盤點的是以前寫好的檔：那個人現在手上的卡跟它無關，掛上去等於替一張卡認領它沒寫的東西
    card = (last_report.get(aid) or {}).get("id") if aid and not quiet else None
    audit("memory.write", aid, file=str(path), card=card, via=via,
          at_file=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(mt)))
    if aid and not quiet:
        log_ev(aid, f"🧠 寫了記憶檔 {path.name}")
        try:                                   # 撿起：把一件事收進記憶（呼叫端都在事件迴圈裡；不在就只落帳）
            asyncio.get_running_loop().create_task(pose(aid, oneshot_of(aid, "pick_up")))
        except RuntimeError:
            pass
    return True


def sweep_memory() -> None:
    """掃一輪所有記憶目錄：新檔或被改過的檔就補記。cogito 放行的記憶是它自己寫的檔，只能這樣看得到。"""
    for aid, d in memory_roots():
        try:
            files = sorted(d.glob("*.md"))
        except OSError:
            continue
        for f in files:
            record_memory(aid, f, "掃描")


def memory_inventory() -> None:
    """第一次啟用這條線時，把【已經存在】的記憶檔各記一筆「首次盤點」。
    不落這一筆的話，說明書要求的「每個記憶檔都找得到一筆紀錄」對舊檔永遠不成立；
    但也不能假裝是今天寫的——所以 via 寫「首次盤點」、帶檔案自己的時間、不進工作串。"""
    n = sum(record_memory(aid, f, "首次盤點", quiet=True)
            for aid, d in memory_roots() for f in sorted(d.glob("*.md")) if d.is_dir())
    if n:
        print(f"記憶檔首次盤點：{n} 個（只落帳，不寫進今天的工作串）")


@app.post("/office/memory")
async def office_memory(d: dict):
    """CLI 的 PostToolUse hook：員工剛寫完一個記憶檔。只收落在辦公室認得的記憶目錄裡的檔。"""
    aid = agent_from_cwd(d.get("cwd")) or next((a for a, s in cli_session_of.items() if s == d.get("session_id")), "") or ""
    try:
        p = Path(str(d.get("file") or "")).expanduser().resolve()
    except OSError:
        return {"ok": False, "error": "路徑不合法"}
    roots = [r.resolve() for _, r in memory_roots() if r.exists()]   # resolve 兩邊再比：macOS 的 /var 是 /private/var 的連結
    if not any(p.is_relative_to(r) for r in roots):
        return {"ok": False, "error": "不是辦公室認得的記憶目錄"}
    return {"ok": True, "recorded": record_memory(aid, p, "hook"), "agent": aid}


def agent_from_cwd(cwd: str) -> str | None:
    m = CWD_AGENT_RE.search(str(cwd or ""))
    return m.group(1) if m and m.group(1) in agents else None


# ── 老闆對各員工的設定：常駐許可、待批清單、驗收意見（team/prefs.json，跟團隊一樣不進 git）──────────────
# 班表無人值守時，要審批的操作一律拒（沒人可問）——以前拒完就沒了：TechOrange 連拒 6 天，沒有一個地方讓老闆「以後都准」。
# 現在拒的時候記一筆待批進收件匣；老闆批了＝這位員工的常駐許可（Claude Code 的權限規則，派工用 --allowedTools 帶上），
# 下次連問都不用問。只給這一個人——全員共用的 ~/.claude-office/settings.json 不動。
# 驗收意見：老闆「要求修改」的那句話接在這個人的人設後面（三個引擎都讀人設），同類的活下次就照做。
PREFS_FILE = TEAM_DIR / "prefs.json"
FEEDBACK_KEEP = 10   # ponytail: 只留最近 10 則；要更聰明（歸納成偏好）再叫模型整理
PERMIT_HOST_RE = re.compile(r"[a-z0-9.-]+")
PERMIT_WORD_RE = re.compile(r"[A-Za-z0-9._+-]+")
PERMIT_COMPOUND_RE = re.compile(r"[;&|`$<>()\n]")
GIT_PERMIT_SUBS = ("status", "diff", "log", "show", "rev-parse", "add", "commit")   # 能設「以後都准」的 git 子指令（都只動本機）


def load_prefs() -> dict:
    try:
        d = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {k: d.get(k) or ({} if k != "pending" else []) for k in ("permits", "pending", "feedback")}


def save_prefs(p: dict) -> None:
    PREFS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PREFS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(PREFS_FILE)


def permit_rule(tool: str, ti) -> str | None:
    """被拒的請求 → 批了要加的權限規則。None＝這種不給常駐許可（寫檔、讀工作區外……照舊只能當場審批）。
    Bash 只收單一指令：複合指令（&&、管線、$()）Claude Code 會拆開逐段比，猜不出缺的是哪一段，批了也照樣被問。"""
    ti = ti if isinstance(ti, dict) else {}
    if tool == "WebFetch":
        host = urlsplit(str(ti.get("url") or "")).hostname or ""
        return f"WebFetch(domain:{host})" if PERMIT_HOST_RE.fullmatch(host) else None
    if tool.startswith("mcp__") and PERMIT_WORD_RE.fullmatch(tool):
        return tool
    if tool == "Bash":
        cmd = str(ti.get("command") or "").strip()
        words = cmd.split(maxsplit=2)
        first = words[0] if words else ""
        if PERMIT_COMPOUND_RE.search(cmd):
            return None
        if first == "git":
            # git 是一整組指令：只放到子指令那層。以前推成 Bash(git:*)——為了不再被問 git log，按一下就連
            # git push、git reset --hard、git clean 都放行了（2026-11-07 整理看板審批時發現）。
            sub = words[1] if len(words) > 1 else ""
            return f"Bash(git {sub}:*)" if sub in GIT_PERMIT_SUBS else None
        return f"Bash({first}:*)" if PERMIT_WORD_RE.fullmatch(first) else None
    return None


def queue_permit(aid: str, rule: str, example: str) -> bool:
    """無人值守被拒的請求記進待批清單（同一條只記一筆、累計次數）。已經批過的不再列——那是別的原因被拒，不是缺許可。"""
    p = load_prefs()
    if rule in p["permits"].get(aid, []):
        return False
    now = time.strftime("%m-%d %H:%M")
    x = next((x for x in p["pending"] if x.get("agent") == aid and x.get("rule") == rule), None)
    if x is None:
        p["pending"].append(x := {"agent": aid, "rule": rule, "n": 0, "first": now})
    x.update(n=x["n"] + 1, last=now, example=example[:200])
    save_prefs(p)
    return True


def cli_permit_args(aid: str) -> list[str]:
    rules = load_prefs()["permits"].get(aid) or []
    return ["--allowedTools", *rules] if rules else []


def grant_permit(aid: str, rule: str, via: str) -> list[str]:
    """把一條規則加進這個人的常駐許可（清單上同一條順便拿掉）。via：從哪裡批的（待批清單／當場審批）。"""
    p = load_prefs()
    mine = p["permits"].setdefault(aid, [])
    if rule not in mine:
        mine.append(rule)
    p["pending"] = [x for x in p["pending"] if not (x.get("agent") == aid and x.get("rule") == rule)]
    save_prefs(p)
    audit("permit.grant", aid, rule=rule, by="office-web", via=via)
    notify("agent", aid)
    return mine


def approval_permit(aid: str) -> str | None:
    """眼前這張審批能不能「以後都准」：只有 Claude Code 的（常駐許可靠 --allowedTools 帶），而且推得出規則的。
    規則從【這張卡】的 approval_meta 推——跟核准綁同一張卡（稽核 #5），看的是 A 就不會准到 B。"""
    m = approval_meta.get(aid)
    if aid not in cli_permission or not m or proc_engine(aid) != ENGINE_CLI:   # Codex 不吃 --allowedTools：准了也記不住
        return None
    try:
        ti = json.loads(str(m.get("params") or ""))
    except ValueError:
        return None
    return permit_rule(str(m.get("tool") or ""), ti)


@app.post("/office/permits")
async def office_permits(d: dict):
    """老闆處理常駐許可。grant＝批准待批清單上的一條、dismiss＝不准（從清單拿掉）、revoke＝撤銷已給的。
    只批得了清單上【真的被拒過】的規則：這支 API 不能憑空塞一條許可進來。"""
    aid, rule, act = str(d.get("agent") or ""), str(d.get("rule") or ""), d.get("action")
    if aid not in agents:
        return {"ok": False, "error": "查無此員工"}
    p = load_prefs()
    mine = p["permits"].setdefault(aid, [])
    if act in ("grant", "dismiss"):
        hit = [x for x in p["pending"] if x.get("agent") == aid and x.get("rule") == rule]
        if not hit:
            return {"ok": False, "error": "待批清單裡沒有這一條（可能已經處理過）"}
        if act == "grant":
            return {"ok": True, "permits": grant_permit(aid, rule, "待批清單")}
        p["pending"] = [x for x in p["pending"] if x not in hit]
    elif act == "revoke":
        if rule not in mine:
            return {"ok": False, "error": "這位員工沒有這條許可"}
        mine.remove(rule)
    else:
        return {"ok": False, "error": "action 只能是 grant、dismiss 或 revoke"}
    if not mine:
        p["permits"].pop(aid)
    save_prefs(p)
    audit(f"permit.{act}", aid, rule=rule, by="office-web")
    notify("agent", aid)
    return {"ok": True, "permits": p["permits"].get(aid, [])}


def add_feedback(aid: str, task: str, note: str) -> None:
    p = load_prefs()
    fb = p["feedback"].setdefault(aid, [])
    fb.append({"at": time.strftime("%m-%d"), "task": task[:60], "note": note})
    del fb[:-FEEDBACK_KEEP]
    save_prefs(p)
    sync_soul(aid)


@app.post("/office/feedback")
async def office_feedback(d: dict):
    """刪掉一則驗收意見（寫錯了、或只是當時那件事的細節，不該一直帶著）。i＝檔案卡上的第幾則。"""
    aid, i = str(d.get("agent") or ""), d.get("i")
    p = load_prefs()
    fb = p["feedback"].get(aid) or []
    if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(fb):
        return {"ok": False, "error": "沒有這一則"}
    gone = fb.pop(i)
    if not fb:
        p["feedback"].pop(aid)
    save_prefs(p)
    sync_soul(aid)
    audit("feedback.deleted", aid, note=gone.get("note", "")[:200], by="office-web")
    return {"ok": True}


@app.post("/office/permission")
async def office_permission(d: dict):
    """員工 CLI 的權限請求 → 辦公室審批卡 → 等老闆決定 → 回 {behavior, message}。
    無人值守（班表）一律立刻拒絕，跟 cogito 的 WithUnattended 同一條規則：沒人可問時「等」不是安全。"""
    aid = agent_from_cwd(d.get("cwd")) or next((a for a, s in cli_session_of.items() if s == d.get("session_id")), None)
    tool = str(d.get("tool_name") or "?")
    params = json.dumps(d.get("tool_input"), ensure_ascii=False) if d.get("tool_input") is not None else ""
    if aid is None:
        return {"behavior": "deny", "message": "辦公室認不出這個工作目錄屬於哪位員工，拒絕"}
    if aid in sched_running:
        rule = permit_rule(tool, d.get("tool_input"))
        queued = rule is not None and queue_permit(aid, rule, params)
        log_ev(aid, f"⛔ 班表任務無人值守，需審批的操作一律拒絕：{tool}｜{params[:120]}" + ("（已進老闆的待批清單）" if queued else ""))
        audit("policy.denied", aid, tool=tool, params=params[:300], reason="unattended", engine=ENGINE_CLI, permit=rule)
        return {"behavior": "deny", "message": "班表任務為無人值守執行，需審批的操作已自動拒絕；改用不需審批的方式，或在報告裡說明做不到"
                + ("。已送進老闆的待批清單，批了之後下次就能用" if queued else "")}
    allowed, why = await boss_approval(aid, tool, params, str(d.get("tool_use_id") or ""), ENGINE_CLI)
    return {"behavior": "allow" if allowed else "deny", "message": why}


async def boss_approval(aid: str, tool: str, params: str, task_id: str, engine: str) -> tuple[bool, str]:
    """開一張審批卡、等老闆決定（Claude Code 的 hook 與 Codex app-server 的請求共用）。回 (准不准, 理由)。"""
    # 同一個人（看板＝主持人加一批子 agent）同時來好幾張：排隊等前一張處理完，不直接拒——
    # 實測三個子 agent 同時讀檔，第二、三張被「上一張還在等」拒掉，等於只有一個人拿得到權限。
    deadline = time.time() + CLI_APPROVAL_S
    while aid in cli_permission or aid in pending_approval:
        if time.time() > deadline:
            return False, "前一張審批一直沒處理完，這一個等到逾時，拒絕"
        await asyncio.sleep(0.3)
    # 沿用 cogito 審批卡的樣板（文字給人看）＋同一組審批欄位（橋只認這個，稽核 #10）：外殼的版面、倒數全部不用改
    # 每張卡都要有獨一無二的 ID（稽核 #5：決定綁在看過的那張卡上）。Claude Code 的 PermissionRequest hook 實測不帶
    # tool_use_id，以前一律寫 '-'——所有 CLI 卡同一個 ID，卡換了也分不出來，綁 ID 等於沒綁。
    tid = task_id or "cli-" + uuid.uuid4().hex[:12]
    text = (f"{APPROVAL_PREFIX}\nAgent 試圖執行：\n• 工具: `{tool}`\n• 參數: `{params}`\n"
            f"任務 ID: `{tid}`\n"
            f"👉 直接回復 `approve` / `reject` 即可。{max(1, int(CLI_APPROVAL_S // 60))} 分鐘內無響應將自動拒絕。")
    await office_chat({"agent": f"office:{aid}", "text": text,
                       "approval": {"tool": tool, "params": params, "task_id": tid, "timeout_s": int(CLI_APPROVAL_S)}})
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    cli_permission[aid] = fut
    try:
        allowed, why = await asyncio.wait_for(fut, timeout=CLI_APPROVAL_S)
    except asyncio.TimeoutError:
        allowed, why = False, "無人回應，逾時自動拒絕"
        audit("approval.timeout", aid, tool=tool, engine=engine)
        clear_approval(aid)
        await sync_emote(aid)
        log_ev(aid, f"⏰ 審批逾時無人回應，自動拒絕：{tool}")
    finally:
        if cli_permission.get(aid) is fut:
            cli_permission.pop(aid, None)
    return allowed, why


async def resolve_cli_permission(aid: str, allowed: bool, why: str) -> bool:
    """老闆按了放行／駁回：把決定交回等著的 hook（或 Codex 的請求），並做跟 cogito 那條一樣的收卡投影。"""
    fut = cli_permission.get(aid)
    if fut is None or fut.done():
        return False
    fut.set_result((allowed, why))
    audit("approval.approved" if allowed else "approval.rejected", aid, by="office-web", why=why[:200], engine=proc_engine(aid))
    clear_approval(aid)
    await sync_emote(aid)
    notify("agent", aid, alert="done")
    await bubble(aid, "✓ 放行" if allowed else "⚠ 駁回")
    log_ev(aid, f"🧑‍💼 老闆{'核准' if allowed else '駁回'}了這個操作" + (f"：{why}" if why and not allowed else ""))
    if not allowed:
        asyncio.create_task(show_rejected(aid))   # 丟出、演完才回座位
    elif desk := WORK_DESK.get(aid):
        await goto(aid, desk)
    return True


async def show_rejected(aid: str) -> None:
    """老闆駁回：在審批的地方（面向鏡頭、剛才在講手機）把被駁回的東西丟掉，演完才走回座位。
    背景做：按駁回的那一下不必等這一秒多才有回應。"""
    await pose(aid, "throw_down")
    await asyncio.sleep(ONESHOT_HOLD)
    if desk := WORK_DESK.get(aid):
        await goto(aid, desk)


async def cli_send(aid: str, text: str) -> bool:
    """往員工 CLI 的 stdin 送一則使用者訊息（stream-json 輸入格式）。送不進去回 False，不假裝送了。"""
    proc = cli_procs.get(aid)
    if proc is None or proc.stdin is None or proc.stdin.is_closing():
        return False
    try:
        proc.stdin.write((json.dumps({"type": "user", "message": {"role": "user", "content": text}},
                                     ensure_ascii=False) + "\n").encode("utf-8"))
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, RuntimeError):
        return False
    return True


# 看板主持人自己動手寫交付物（2026-11-07 回報：任務看板上「開工」那張從頭到尾是主持人自己改檔、commit、開 PR，
# 沒有一張票分給成員）。守則要它開工後只做整合；這裡是程式那一半：橋從事件串流分得出誰在動手——
# 子 agent 的工具事件帶 [Subagent:…] 前綴與 sub_id，主持人自己的沒有。看到就在工作串標出來、記帳，
# 並提醒主持人一次（自動插話）。不硬擋：deny 規則會連子 agent 一起擋（它們共用同一個 session 的權限），
# hook 能不能分辨主持人與子 agent 文件沒保證、這版也還沒實測過。
HOST_WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
KANBAN_OWN_FILE = re.compile(r"^(meeting|spec|board)[^/]*\.(md|json)$")   # 會議紀錄、spec、板子：主持人的本分


def host_deliverable(ev: dict) -> str:
    """看板主持人【自己】寫了交付物嗎：回相對頻道目錄的路徑，不是就空字串。"""
    if ev.get("kind") != "tool" or ev.get("label") not in HOST_WRITE_TOOLS or ev.get("sub_id") or CHANNELS_DIR is None:
        return ""
    try:
        ti = json.loads(str(ev.get("detail") or "{}"))
        p = Path(str(ti.get("file_path") or ti.get("notebook_path") or "")).resolve()
        rel = p.relative_to((CHANNELS_DIR / f"office_{KANBAN}").resolve())
    except (ValueError, OSError, AttributeError):
        return ""
    return "" if not rel.parts or KANBAN_OWN_FILE.match(p.name) else str(rel)


HOST_NUDGE = ("（辦公室自動提醒，不是老闆打的字）你剛自己改了 {rel}。這是交付物——開工後交付物要派給板子上的負責人寫，"
              "你只做整合（板子、spec、commit、開 PR）。還沒做的改動請派給成員；已經改的，請負責人審閱一遍再 commit。")


async def kanban_host_wrote(aid: str, rel: str) -> None:
    log_ev(aid, f"⚠ 主持人自己改了交付物 {rel}——開工後交付物要派給板子上的負責人寫，主持人只做整合")
    audit("kanban.host_wrote", aid, path=rel[:200], engine=ENGINE_CLI)
    if await cli_send(aid, HOST_NUDGE.format(rel=rel)):
        cli_turns[aid] = cli_turns.get(aid, 1) + 1   # 同插話：多一則訊息＝多等一個 result


def cli_turn_done(aid: str) -> bool:
    """收到一個 result：是不是最後一個？插話會多一輪，中間的 result 不是收工。"""
    cli_turns[aid] = max(0, cli_turns.get(aid, 1) - 1)
    return cli_turns[aid] == 0


# ── 稽核帳本：append-only、hash 鏈、兩個引擎共用 ─────────────────────────────
# 工作串是可覆寫的投影（state 檔整份重寫），要「每個裁決都留得下證據」得另外有一本只能往後寫的帳。
# 每筆帶前一筆的 hash，自己的 hash 蓋住前一筆＋內容：改掉任何一筆，後面全部對不上（/office/audit 會驗）。
# 記的是【裁決與事實】：任務開始／結束、審批被問／放行／駁回／逾時、政策拒絕、權限被擋、插話、中止、交付。
# x402 那次的 ledger 形狀（Deny 也落帳）搬回來，對象從支付改成所有裁決。
import hashlib
AUDIT_DIR = Path(os.environ["OFFICE_AUDIT_DIR"]).expanduser() if os.environ.get("OFFICE_AUDIT_DIR") else Path(__file__).parent / "audit"
AUDIT_FILE_NAME = "ledger.jsonl"
_audit_last: dict = {"seq": 0, "hash": "", "path": None}
POLICY_DENY_PREFIXES = ("政策拒絕執行", "此操作需人工審批")   # cogito guard 的兩種拒絕（Deny／無人值守）


def audit_path() -> Path:
    return AUDIT_DIR / AUDIT_FILE_NAME


def _audit_hash(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256((entry.get("prev", "") + json.dumps(body, ensure_ascii=False, sort_keys=True)).encode("utf-8")).hexdigest()


def _audit_tail() -> None:
    """載入時從檔尾接回鏈：seq 與最後一筆的 hash。檔不在＝從 0 開始。"""
    path = audit_path()
    _audit_last.update({"seq": 0, "hash": "", "path": path})
    if not path.exists():
        return
    last = ""
    with path.open("rb") as f:
        for raw in f:
            if raw.strip():
                last = raw.decode("utf-8", "replace")
    try:
        d = json.loads(last)
        _audit_last.update({"seq": int(d.get("seq", 0)), "hash": str(d.get("hash", ""))})
    except ValueError:
        pass


def _audit_disk_tail() -> tuple[int, str]:
    """檔尾那一筆的 (seq, hash)；檔不在或空＝(0, "")。從檔尾往回讀，不掃整檔。"""
    path = audit_path()
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size == 0:
                return 0, ""
            back = min(size, 8192)
            f.seek(size - back)
            chunk = f.read(back).decode("utf-8", "replace")
    except OSError:
        return 0, ""
    for raw in reversed(chunk.splitlines()):
        if raw.strip():
            try:
                d = json.loads(raw)
                return int(d.get("seq", 0)), str(d.get("hash", ""))
            except ValueError:
                return 0, ""
    return 0, ""


def audit(kind: str, aid: str, **fields) -> dict:
    """落一筆。同步寫：一筆幾百 bytes，await 反而讓兩筆交錯。寫不進去只印警告——稽核帳壞了不能拖垮辦公室，
    但也不能假裝寫了，所以回傳的 entry 帶 written=False。
    每次寫之前先看磁碟上檔尾是哪一筆：檔被輪替（改名歸檔）就從 1 重新起鏈，別的行程寫過就接著它——
    踩過：橋還在跑時把帳本改名歸檔，記憶體裡的序號接著寫進新檔，新檔第一筆就是 95、prev 指向歸檔裡的一筆，整條鏈從頭就斷。"""
    if _audit_last["path"] != audit_path():
        _audit_tail()
    seq, h = _audit_disk_tail()
    if (seq, h) != (_audit_last["seq"], _audit_last["hash"]):
        _audit_last.update({"seq": seq, "hash": h, "path": audit_path()})
    entry = {"seq": _audit_last["seq"] + 1, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "agent": aid, "kind": kind}
    for k, v in fields.items():
        if v is None or v == "":
            continue
        entry[k] = v[:500] if isinstance(v, str) else v
    entry["prev"] = _audit_last["hash"]
    entry["hash"] = _audit_hash(entry)
    try:
        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        with audit_path().open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"⚠ 稽核帳寫不進去（{e}）：{kind} {aid}")
        return {**entry, "written": False}
    _audit_last.update({"seq": entry["seq"], "hash": entry["hash"]})
    return entry


def audit_verify() -> dict:
    """重算整條鏈。任何一筆被改、被刪、被插，從那筆起就對不上。"""
    path = audit_path()
    if not path.exists():
        return {"ok": True, "entries": 0, "broken_at": None}
    prev, n = "", 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        n += 1
        try:
            d = json.loads(raw)
        except ValueError:
            return {"ok": False, "entries": n, "broken_at": n, "reason": "不是合法 JSON"}
        if d.get("seq") != n:
            return {"ok": False, "entries": n, "broken_at": n, "reason": f"序號不連續（期望 {n}，實得 {d.get('seq')}）"}
        if d.get("prev", "") != prev:
            return {"ok": False, "entries": n, "broken_at": n, "reason": "prev 對不上前一筆的 hash（有東西被改、刪或插）"}
        if _audit_hash(d) != d.get("hash"):
            return {"ok": False, "entries": n, "broken_at": n, "reason": "內容與 hash 不符（這一筆被改過）"}
        prev = d["hash"]
    return {"ok": True, "entries": n, "broken_at": None}


def audit_recent(aid: str = "", limit: int = 50) -> list[dict]:
    path = audit_path()
    if not path.exists():
        return []
    out: list[dict] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not aid or d.get("agent") == aid:
            out.append(d)
    return list(reversed(out[-limit:]))


def audit_archive() -> dict:
    """封存：這本改名歸檔（不刪——稽核帳只能往後寫，「清除」是把它收進抽屜），新本第一筆記下歸檔檔名、筆數與最後一筆的 hash，
    兩本接得起來。畫面（稽核面板、收件匣的「最近」）只讀現在這本，所以老闆看到的就是清空了。"""
    path = audit_path()
    seq, h = _audit_disk_tail()
    if not path.exists() or seq == 0:
        return {"ok": False, "error": "帳本是空的，沒有東西可封存"}
    name = f"ledger-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    path.rename(path.with_name(name))
    e = audit("ledger.archived", "", file=name, entries=seq, last_hash=h)
    return {"ok": e.get("written", True), "archived": name, "entries": seq}


@app.post("/office/audit/archive")
def office_audit_archive():
    return audit_archive()


# ── 花費：老闆該看得到「這週辦公室花了多少、誰花的、哪個引擎」──────────────────────────
# 材料只有稽核帳（含封存本），不另外記一份。cogito 的 cost 是它算好的真實美元；CLI 走訂閱、沒有真實美元，
# 只有 token 數與 Claude Code 自報的「換算成 API 約多少」——兩者分欄，不相加、不冒充實花。
def cogito_cost_cap() -> float | None:
    """cogito 單次任務的成本熔斷（workspace/.claw/config.json 的 max_cost_usd）。讀不到就 None，不猜它的預設值。"""
    if COGITO_WS is None:
        return None
    try:
        v = json.loads((COGITO_WS / ".claw" / "config.json").read_text(encoding="utf-8")).get("max_cost_usd")
    except (OSError, ValueError, AttributeError):
        return None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def cost_rows(days: int = 7) -> dict:
    """最近 N 天（含今天）每人每引擎每日一列：件數、cogito 實花、CLI token（進／出／快取）、CLI 換算。"""
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - (days - 1) * 86400))
    agg: dict[tuple, dict] = {}
    num = (int, float)
    for path in (sorted(AUDIT_DIR.glob("ledger*.jsonl")) if AUDIT_DIR.exists() else []):
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if e.get("kind") != "task.done" or str(e.get("at", ""))[:10] < cutoff:
                continue
            key = (str(e.get("at", ""))[:10], str(e.get("agent", "")), str(e.get("engine") or "?"))
            r = agg.setdefault(key, {"date": key[0], "agent": key[1], "name": agents[key[1]].name if key[1] in agents else key[1],
                                     "engine": key[2], "tasks": 0, "usd": 0.0, "est": False,
                                     "tok_in": 0, "tok_out": 0, "tok_cache": 0, "api_equiv": 0.0})
            r["tasks"] += 1
            if isinstance(e.get("cost"), num) and not isinstance(e.get("cost"), bool):
                r["usd"] += float(e["cost"])
            if e.get("cost_est"):
                r["est"] = True
            u = e.get("usage") if isinstance(e.get("usage"), dict) else {}
            r["tok_in"] += int(u.get("in") or 0)
            r["tok_out"] += int(u.get("out") or 0)
            r["tok_cache"] += int(u.get("cache_read") or 0) + int(u.get("cache_create") or 0)
            if isinstance(e.get("api_equiv"), num) and not isinstance(e.get("api_equiv"), bool):
                r["api_equiv"] += float(e["api_equiv"])
    rows = sorted(agg.values(), key=lambda r: (r["date"], r["agent"], r["engine"]), reverse=True)
    for r in rows:
        r["usd"], r["api_equiv"] = round(r["usd"], 4), round(r["api_equiv"], 4)
    total = {k: (round(sum(r[k] for r in rows), 4) if k in ("usd", "api_equiv") else sum(r[k] for r in rows))
             for k in ("tasks", "usd", "api_equiv", "tok_in", "tok_out", "tok_cache")}
    return {"ok": True, "days": days, "since": cutoff, "rows": rows, "total": total, "cap_usd": cogito_cost_cap()}


@app.get("/office/costs")
def office_costs(days: int = 7):
    return cost_rows(max(1, min(days, 90)))


@app.get("/office/audit")
def office_audit(agent: str = "", limit: int = 50):
    """這位員工（或全員）最近的裁決紀錄，加上整條鏈驗證結果——看得到，也證得了沒被動過。"""
    return {"ok": True, "items": audit_recent(agent, max(1, min(limit, 500))), "verify": audit_verify(), "path": str(audit_path())}


# ── 收件匣：老闆該處理的事，一個面板 ─────────────────────────────────────────────
# 右欄一次只給一個人的工作串，三個人同時做事就是在三條串之間切——跟盯三個終端沒兩樣（實際回報）。
# 老闆不該盯產出，該盯的是需要他的事，而那些事本來就少：審批（現在就要）、看板停下來問要不要開工、
# 收工／失敗／被擋／交付（看一眼就好）。資料全在帳本與現況裡，這裡只是把它們排成一列；「看過了」
# 是老闆這個人的事，不是辦公室的事實，所以已讀狀態留在瀏覽器。
INBOX_KINDS = {"task.done", "task.stopped", "approval.timeout", "policy.denied", "permission.denied",
               "delivery.sent", "delivery.failed"}


def inbox_items(limit: int = 60) -> dict:
    now = time.time()
    todo: list[dict] = []
    for aid, text in pending_approval.items():
        m = approval_meta.get(aid) or {}
        left = max(0, int(m.get("timeout_s", 300) - (now - approval_at.get(aid, now))))
        todo.append({"id": f"appr:{aid}:{m.get('task_id') or approval_at.get(aid, 0)}", "kind": "approval", "agent": aid,
                     "name": agents[aid].name if aid in agents else aid, "tool": m.get("tool", ""),
                     "params": str(m.get("params") or "")[:300], "left_s": left, "from": approval_from(aid),
                     "text": text if not m else ""})
    todo.sort(key=lambda x: x["left_s"])   # 快逾時的先
    # 看板停下來問「要開工嗎」：板子寫好、還沒派實作——這是一件待你決定的事，跟審批同級
    k = last_report.get(KANBAN)
    if k and k.get("status") == "ok" and "開工" in str(k.get("report") or "") + " ".join(str(e.get("text", "")) for e in k.get("events", [])[-3:]):
        todo.append({"id": f"start:{k['id']}", "kind": "ask_start", "agent": KANBAN, "name": agents[KANBAN].name if KANBAN in agents else "看板",
                     "card": k["id"], "text": "板子開好了，主持人在等你說開工", "at": k.get("at", "")})
    for aid, cards in history.items():   # 做好了、等你驗收
        for c in cards:
            if c.get("verdict") == "pending" and aid in agents:
                todo.append({"id": f"review:{aid}:{c['id']}", "kind": "review", "agent": aid, "name": agents[aid].name,
                             "card": c["id"], "text": f"「{str(c.get('task') or '')[:60]}」做好了，等你驗收", "at": c.get("end", "")})
    for x in load_prefs()["pending"]:   # 班表無人值守時被拒、可以給常駐許可的：批不批是老闆的決定
        if (aid := x.get("agent")) in agents:
            todo.append({"id": f"permit:{aid}:{x['rule']}", "kind": "permit", "agent": aid, "name": agents[aid].name,
                         "rule": x["rule"], "example": x.get("example", ""),
                         "text": f"班表無人值守時被拒 {x['n']} 次（最近 {x.get('last', '')}）"})
    now_t = time.localtime()
    today_s = time.strftime("%Y-%m-%d", now_t)
    for j in missed_jobs(now_t):   # 到點沒跑的班表：橋當時不在。要不要補跑是老闆的決定
        aid, jname, dday = str(j["agent"]), str(j["name"]), str(j.get("day") or today_s)
        # 哪一天該跑要講出來：週報漏掉的是【上個週日】那份，寫成「今天」會讓人以為是今天的班表
        when = "今天" if dday == today_s else f"{dday[5:7]}/{dday[8:]}（{WEEKDAYS[time.strptime(dday, '%Y-%m-%d').tm_wday]}）"
        todo.append({"id": f"missed:{jname}:{dday}", "kind": "missed", "agent": aid,
                     "name": agents[aid].name, "job": jname,
                     "text": (f"班表「{jname}」{when}被中止，沒有產出" if j.get("why") == "stopped"
                              else f"班表「{jname}」{when}沒跑完（中斷或出錯），沒有產出" if j.get("why") == "error"
                              else f"班表「{jname}」{when} {j['hour']:02d}:{int(j.get('minute') or 0):02d} 到點時沒跑（橋當時沒開？）")})
    recent: list[dict] = []
    for e in audit_recent("", 400):
        if e.get("kind") not in INBOX_KINDS or (e["kind"] == "task.done" and e.get("label") == "stopped"):
            continue   # 停妥那筆：同一次中止已經有「⏹ 老闆中止」那一列
        aid = e.get("agent", "")
        kind = e["kind"]
        if kind == "task.done":
            what = ("✔ 完成" if e.get("label") == "ok" else "✗ 中斷") + (f"：{e['detail'][:80]}" if e.get("detail") else "")
            sev = "ok" if e.get("label") == "ok" else "bad"
        elif kind == "delivery.sent":
            what, sev = f"📤 {e.get('file') or '收工訊息'} → {e.get('target')}", "ok"
        elif kind == "delivery.failed":
            what, sev = f"⚠ 送 {e.get('target')} 失敗：{e.get('error', '')[:60]}", "bad"
        elif kind in ("policy.denied", "permission.denied"):
            what, sev = f"⛔ {e.get('tool', '')} 被擋" + (f"：{e['reason'][:60]}" if e.get("reason") else ""), "bad"
        elif kind == "approval.timeout":
            what, sev = f"⏰ 審批逾時自動拒絕：{e.get('tool', '')}", "bad"
        else:
            what, sev = "⏹ 老闆中止", "bad"
        recent.append({"id": f"seq:{e['seq']}", "seq": e["seq"], "at": e.get("at", ""), "agent": aid,
                       "name": agents[aid].name if aid in agents else aid, "kind": kind, "text": what, "sev": sev,
                       "card": e.get("card")})
        if len(recent) >= limit:
            break
    # 水位看磁碟檔尾：橋重啟後到第一筆 audit() 之前 _audit_last 還是 0，外殼拿 0 當「全讀／清除」的水位就什麼都藏不掉（實際回報）
    return {"ok": True, "todo": todo, "recent": recent, "max_seq": _audit_disk_tail()[0]}


# ── 外部服務的登入：員工的 Claude Code（CLAUDE_CONFIG_DIR，~/.claude-office）與 NotebookLM（老闆的 Google）──────────
# 2026-10-07 實例：老徐的任務中斷「Failed to authenticate: OAuth session expired and could not be refreshed」——員工的
# Claude Code 登入失效，所有走 CLI 的員工與班表都跑不動；NotebookLM 的 Google session 過期則是「CSRF token not found」。
# 以前都只能叫老闆自己去終端機下指令。現在外殼上方一條提示、一顆鈕，橋代跑那支登入指令：
#   claude：`claude auth login` 開瀏覽器（授權完自動接回本機）；接不回時授權頁給一串代碼，外殼貼上、橋轉給它的 stdin。
#   notebooklm：`notebooklm login` 開一個獨立的瀏覽器視窗，登入 Google 後它自己偵測、自己存檔，不用貼任何東西。
# 代碼與憑證都不落地、不落帳——只過一手，存憑證是那支 CLI 自己的事。
AUTH_NAME = {"claude": "員工的 Claude Code", "notebooklm": "NotebookLM"}
AUTH_TTL = {"claude": 120.0, "notebooklm": 600.0}   # NotebookLM 的檢查會真的打一次它的 API，問少一點
AUTH_FAIL_RE = {
    "claude": re.compile(r"Failed to authenticate|OAuth session expired|OAuth token (?:has )?expired|Not logged in|"
                         r"Please run /login|Invalid API key|authentication_error", re.I),
    "notebooklm": re.compile(r"CSRF token not found|AUTH_REQUIRED|notebooklm login|Authentication (?:expired|failed|required)", re.I),
}
CLI_LOGIN_URL_RE = re.compile(r"visit:\s*(https://\S+)")
CLI_LOGIN_CODE_RE = re.compile(r"[A-Za-z0-9#_\-.~=+/]{10,800}")
AUTH_LOGIN_TIMEOUT = 900.0
auth_state: dict[str, dict] = {p: {"at": 0.0, "status": None} for p in AUTH_NAME}   # status：{loggedIn, why?}；None＝沒問過或問不到
auth_login: dict[str, dict] = {p: {} for p in AUTH_NAME}                              # proc, url, started, done, ok, message


def notebooklm_bin() -> str | None:
    """員工有在用 NotebookLM（員工 profile 註冊了 notebooklm MCP）才回 CLI 路徑；沒在用的人不該一直看到「NotebookLM 登入過期」。"""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    try:
        servers = json.loads((Path(cfg).expanduser() / ".claude.json").read_text(encoding="utf-8")).get("mcpServers") or {} if cfg else {}
    except (OSError, ValueError):
        servers = {}
    if "notebooklm" not in servers:
        return None
    b = os.environ.get("OFFICE_NOTEBOOKLM_BIN") or str((servers["notebooklm"].get("env") or {}).get("NOTEBOOKLM_BIN") or "") or shutil.which("notebooklm")
    return b if b and Path(b).exists() else None


def auth_cmds(provider: str) -> tuple[list[str], list[str], dict[str, str]] | None:
    """(查狀態的指令, 登入的指令, 環境)；這台機器沒有那支 CLI 或沒在用就回 None。"""
    if provider == "claude":
        return ([CLI_CMD, "auth", "status", "--json"], [CLI_CMD, "auth", "login", "--claudeai"], agent_env()) if cli_available() else None
    if provider == "notebooklm" and (b := notebooklm_bin()):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")} | {"NO_COLOR": "1"}
        return [b, "auth", "check", "--test", "--json"], [b, "login", "--browser-timeout", "600"], env
    return None


async def auth_status(provider: str, force: bool = False) -> dict | None:
    """問那支 CLI 現在登入了沒（不叫模型、不花額度），快取 AUTH_TTL 秒。問不到就回 None——不表態，不假裝登入了。"""
    cmds = auth_cmds(provider)
    if cmds is None:
        return None
    st0, now = auth_state[provider], time.monotonic()
    if not force and st0["at"] and now - st0["at"] < AUTH_TTL[provider]:
        return st0["status"]
    try:
        proc = await asyncio.create_subprocess_exec(*cmds[0], env=cmds[2], stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out = (await asyncio.wait_for(proc.communicate(), 30))[0].decode("utf-8", "replace")
        d = json.loads(out[out.index("{"):])
        ok = bool(d.get("loggedIn")) if provider == "claude" else (d.get("checks") or {}).get("token_fetch") is True
        st: dict | None = {"loggedIn": ok}
    except (OSError, ValueError, asyncio.TimeoutError):
        st = None
    st0.update(at=now, status=st)
    return st


def note_auth_failure(provider: str, aid: str, detail: str) -> None:
    """員工的工作因為登入失效而失敗：不必等下一輪查狀態，外殼的提示馬上掛出來。"""
    st0 = auth_state[provider]
    if (st0.get("status") or {}).get("loggedIn") is False:
        return   # 已經掛著了：同一個原因一個早上會打到好幾次，帳記一次就好
    st0.update(at=time.monotonic(), status={"loggedIn": False, "why": detail[:200]})
    audit("auth.expired", aid, provider=provider, detail=detail[:200])
    log_ev(aid, f"🔑 {AUTH_NAME[provider]}登入過期了——外殼上方按「重新登入」，好了再補跑這張")
    notify("roster")


def auth_login_view(provider: str) -> dict:
    lg = auth_login[provider]
    proc = lg.get("proc")
    return {"running": bool(proc and proc.returncode is None), "url": lg.get("url", ""),
            "done": bool(lg.get("done")), "ok": lg.get("ok"), "message": lg.get("message", "")}


async def watch_auth_login(provider: str, proc: asyncio.subprocess.Process) -> None:
    """讀登入指令的輸出：抓出網址給外殼；它結束了就重問一次狀態。輸出沒換行（「Paste code here if prompted > 」）所以逐塊讀。"""
    assert proc.stdout is not None
    lg, buf = auth_login[provider], ""
    try:
        async def pump() -> None:
            nonlocal buf
            while chunk := await proc.stdout.read(1024):
                buf += chunk.decode("utf-8", "replace")
                if not lg.get("url") and (m := CLI_LOGIN_URL_RE.search(buf)):
                    lg["url"] = m.group(1)
            await proc.wait()
        await asyncio.wait_for(pump(), AUTH_LOGIN_TIMEOUT)
    except asyncio.TimeoutError:
        kill_tree(proc.pid)
        buf += "\n登入等太久（15 分鐘），已取消"
    if lg.get("proc") is not proc:
        return   # 已經被新的一次取代
    lines = [x.strip() for x in buf.replace("Paste code here if prompted >", "").splitlines() if x.strip()]
    st = await auth_status(provider, force=True)
    ok = proc.returncode == 0 and bool(st and st.get("loggedIn"))
    lg.update(done=True, ok=ok, message=(lines[-1] if lines else "")[:200])
    audit("auth.login", "", provider=provider, ok=ok, by="office-web", message=lg["message"])
    notify("roster")


@app.get("/office/auth")
async def office_auth():
    """各服務的登入狀態＋進行中的重新登入。外殼每分鐘問一次；橋自己快取，不會每次都去跑 CLI。沒在用的服務不列。"""
    out = {}
    for p in AUTH_NAME:
        st = await auth_status(p)
        if st is not None or auth_login_view(p)["running"]:
            out[p] = {"name": AUTH_NAME[p], "status": st, "login": auth_login_view(p)}
    return {"ok": True, "providers": out}


@app.post("/office/auth/login")
async def office_auth_login(d: dict):
    """provider＝claude（預設）或 notebooklm。start＝代跑登入指令（開瀏覽器）；code＝把授權頁給的代碼轉給它（只有 claude 用得到）；cancel＝取消。"""
    provider, act = str(d.get("provider") or "claude"), str(d.get("action") or "start")
    if provider not in AUTH_NAME:
        return {"ok": False, "error": f"不認得的服務：{provider[:20]}"}
    lg = auth_login[provider]
    proc = lg.get("proc")
    running = bool(proc and proc.returncode is None)
    if act == "start":
        cmds = auth_cmds(provider)
        if cmds is None:
            return {"ok": False, "error": f"這台機器沒有{AUTH_NAME[provider]}的登入指令"}
        if not running:
            try:
                proc = await asyncio.create_subprocess_exec(*cmds[1], env=cmds[2], stdin=asyncio.subprocess.PIPE,
                                                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                            cwd=tempfile.gettempdir())
            except OSError as e:
                return {"ok": False, "error": f"起不了登入指令：{e}"}
            lg.clear()
            lg.update(proc=proc, url="", started=time.time(), done=False, ok=None, message="")
            asyncio.create_task(watch_auth_login(provider, proc))
            audit("auth.login_started", "", provider=provider, by="office-web")
        for _ in range(100):   # claude 的網址通常一秒內就印出來；notebooklm 沒有網址，等滿也只是一秒多
            if lg.get("url") or proc.returncode is not None or provider != "claude":
                break
            await asyncio.sleep(0.1)
        return {**auth_login_view(provider), "ok": True}   # 檢視裡的 ok 是「登入成功沒」，不能蓋掉這次呼叫的 ok
    if act == "code":
        code = str(d.get("code") or "").strip()
        if not running or proc.stdin is None:
            return {"ok": False, "error": "沒有進行中的登入，先按「重新登入」"}
        if not CLI_LOGIN_CODE_RE.fullmatch(code):
            return {"ok": False, "error": "代碼的格式不對：把授權頁上那一整串複製過來"}
        proc.stdin.write((code + "\n").encode("utf-8"))
        await proc.stdin.drain()
        return {**auth_login_view(provider), "ok": True}
    if act == "cancel":
        if running:
            kill_tree(proc.pid)
        return {"ok": True}
    return {"ok": False, "error": "action 只能是 start、code 或 cancel"}


@app.get("/office/inbox")
def office_inbox(limit: int = 60):
    return inbox_items(max(1, min(limit, 200)))


# ── 回溯：從卡片一鍵到完整紀錄 ─────────────────────────────────────────────
# 卡片是投影（參數截 200 字、單卡 150 筆）。完整紀錄兩個引擎各在各的地方、格式不同：
#   CLI   → $CLAUDE_CONFIG_DIR/projects/<cwd 編碼>/<session>.jsonl（每筆 tool_use／tool_result／text，含時間戳）
#   cogito → workspace/.sessions/office_<aid>-*.json 的 history（assistant 的 content 是動作前的思考、tool_calls、
#            user 帶 tool_call_id 的是工具結果；每筆有 ts）
# 這裡把兩種解成同一種 step：{at, kind, name, text, ok}。老闆派的活共用固定 session，所以用卡的開始時間切；
# 班表任務每次新 session，整檔就是一次執行。推理文字只有 cogito 有——CLI 的 thinking 只有簽章（實測）。
COGITO_SESSIONS_DIR: Path | None = Path(os.environ["OFFICE_COGITO_SESSIONS"]).expanduser() if os.environ.get("OFFICE_COGITO_SESSIONS") else None
TRACE_TEXT_MAX = 2000


def cogito_sessions_dir() -> Path | None:
    """cogito 的 session 目錄：明設就用，否則在 cogito 的共享根（COGITO_WS）底下。
    COGITO_WS 定義在後面，所以這裡是函式不是常數。"""
    if COGITO_SESSIONS_DIR is not None:
        return COGITO_SESSIONS_DIR
    return COGITO_WS / ".sessions" if COGITO_WS else None


def _iso_epoch(ts: str) -> float:
    """CLI 的 2026-09-07T05:16:55.085Z 與 cogito 的 2026-09-02T13:22:13+08:00 都吃。"""
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return t.timestamp()
    except ValueError:
        return 0.0


def _clip(x) -> str:
    t = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
    return t if len(t) <= TRACE_TEXT_MAX else t[:TRACE_TEXT_MAX] + f"…（截 {len(t) - TRACE_TEXT_MAX} 字）"


def _hhmmss(epoch: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(epoch)) if epoch else ""


def trace_cli(session: str, t0: float, t1: float) -> tuple[list[dict], str]:
    """讀 Claude Code 的 transcript。回 (steps, 來源路徑)；找不到回 ([], "")。"""
    f = next(CLI_SESSION_DIR.glob(f"*/{session}.jsonl"), None)
    if f is None:
        return [], ""
    steps: list[dict] = []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        at = _iso_epoch(d.get("timestamp", ""))
        if d.get("type") not in ("user", "assistant") or not (t0 - 5 <= at <= t1):
            continue
        m = d.get("message") or {}
        c = m.get("content")
        if isinstance(c, str):
            if c.strip():
                steps.append({"at": _hhmmss(at), "kind": "user", "name": "", "text": _clip(c), "ok": True})
            continue
        for b in c if isinstance(c, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                steps.append({"at": _hhmmss(at), "kind": "tool_use", "name": str(b.get("name", "")), "text": _clip(b.get("input")), "ok": True})
            elif b.get("type") == "tool_result":
                body = b.get("content")
                if isinstance(body, list):
                    body = "\n".join(str(x.get("text", "")) for x in body if isinstance(x, dict))
                steps.append({"at": _hhmmss(at), "kind": "tool_result", "name": "", "text": _clip(body or ""), "ok": not b.get("is_error")})
            elif b.get("type") == "text" and str(b.get("text", "")).strip():
                steps.append({"at": _hhmmss(at), "kind": "assistant", "name": "", "text": _clip(b["text"]), "ok": True})
            elif b.get("type") == "thinking":
                # 只有簽章沒文字：不列，列了只是一行空白假裝有推理
                if str(b.get("thinking") or "").strip():
                    steps.append({"at": _hhmmss(at), "kind": "thinking", "name": "", "text": _clip(b["thinking"]), "ok": True})
    return steps, str(f)


def trace_cogito(aid: str, t0: float, t1: float) -> tuple[list[dict], str]:
    """讀 cogito 的 session 歷史（一個頻道一條、跨任務累積，所以用時間切）。"""
    sdir = cogito_sessions_dir()
    if sdir is None:
        return [], ""
    f = max(sdir.glob(f"office_{aid}-*.json"), key=lambda x: x.stat().st_mtime, default=None)
    if f is None:
        return [], ""
    try:
        hist = json.loads(f.read_text(encoding="utf-8")).get("history") or []
    except (ValueError, OSError):
        return [], str(f)
    steps: list[dict] = []
    for m in hist:
        at = _iso_epoch(m.get("ts", ""))
        if not (t0 - 5 <= at <= t1):
            continue
        role, content = m.get("role"), m.get("content") or ""
        if role == "user" and m.get("tool_call_id"):
            steps.append({"at": _hhmmss(at), "kind": "tool_result", "name": "", "text": _clip(content),
                          "ok": not str(content).startswith(("政策拒絕執行", "此操作需人工審批", "錯誤", "Error"))})
        elif role == "user":
            steps.append({"at": _hhmmss(at), "kind": "user", "name": "", "text": _clip(content), "ok": True})
        elif role == "assistant":
            if str(content).strip():   # 動作前的思考文字：這是 cogito 才有的「當時怎麼想」
                steps.append({"at": _hhmmss(at), "kind": "thinking" if m.get("tool_calls") else "assistant", "name": "", "text": _clip(content), "ok": True})
            for tc in m.get("tool_calls") or []:
                steps.append({"at": _hhmmss(at), "kind": "tool_use", "name": str(tc.get("name", "")), "text": _clip(tc.get("arguments")), "ok": True})
    return steps, str(f)


def card_window(aid: str, card: dict) -> tuple[float, float]:
    """這張卡在時間軸上的範圍：開始＝ts；結束＝下一張卡的 ts，沒有就到現在。"""
    t0 = float(card.get("ts") or 0)
    cards = list(history.get(aid, []))
    later = [float(c.get("ts") or 0) for c in cards if float(c.get("ts") or 0) > t0]
    return t0, (min(later) if later else time.time())


@app.get("/office/trace/{aid}/{cid}")
def office_trace(aid: str, cid: int):
    card = next((c for c in history.get(aid, []) if c.get("id") == cid), None)
    if card is None:
        return {"ok": False, "error": "沒有這張卡"}
    if not card.get("ts"):
        return {"ok": False, "error": "這張卡是舊格式，沒有記開始時間，連不到完整紀錄"}
    t0, t1 = card_window(aid, card)
    engine = card.get("engine") or ENGINE_COGITO
    if engine == ENGINE_CLI:
        steps, src = trace_cli(str(card.get("session") or ""), t0, t1)
    elif engine == ENGINE_CODEX:
        steps, src = trace_codex(str(card.get("session") or ""), t0, t1)
    else:
        steps, src = trace_cogito(aid, t0, t1)
    if not src:
        return {"ok": False, "error": f"找不到 {engine} 的完整紀錄檔（session {card.get('session')}）"}
    return {"ok": True, "engine": engine, "session": card.get("session"), "source": src,
            "steps": steps, "has_thinking": any(x["kind"] == "thinking" for x in steps)}


# ── 模型選擇（觀察 ③：外殼要能臨時換模型）─────────────────────────────
# 清單資料驅動：OFFICE_MODELS 有設就用它，否則就是【人設裡實際指派過的那些】——
# 不在程式裡寫死一張會過期的型號表（cogito 也不驗證 model id，打錯只會讓下個任務
# 報錯燒掉一輪，所以外殼給選單、不給自由輸入）。
MODEL_RESET = "reset"   # 與聊天端 `model reset` 同一個字：把臨時覆蓋收回啟動預設

# 引擎：cogito（API 計費）or cli（Claude Code，用你已經在付的訂閱）。
# 與 model 同一個設計——是【員工的屬性】（persona 的 engine 欄位），外殼可臨時覆蓋。
ENGINE_COGITO, ENGINE_CLI = "cogito", "cli"
engine_sent: dict[str, str] = {}   # aid -> 外殼最後選的引擎（隨 state 持久化）


def engine_of(aid: str, override: str = "") -> str:
    """這次要用哪個引擎：外殼的選擇 > 人設 > 預設 cogito。CLI 不可用時一律退回 cogito
    ——選單本來就不會給那個選項，但 API 直呼進來也不能讓它炸。"""
    want = (override or engine_sent.get(aid) or
            (agents[aid].engine if aid in agents else "") or ENGINE_COGITO)
    if want == ENGINE_CLI and cli_available():
        return ENGINE_CLI
    if want == ENGINE_CODEX and codex_available():
        return ENGINE_CODEX
    return ENGINE_COGITO


# 引擎能力表（Paperclip 比較筆記第三批）：三個引擎能做什麼寫在【這一處】——派工的檢查、指令頁、外殼的按鈕與提示都讀它，
# 班表走同一個 office_dispatch，檢查自動套用。引擎補上能力（例如 Codex 接上插話）就改這張表。
# resume：接回上次的對話（cogito 斷點續跑、CLI --resume、Codex 接回 thread）；approval：高危操作停下來等老闆；
# steer：工作中插話；subagents：派子 agent（看板主持人一定要）。
ENGINE_CAPS = {
    # effort：派工時能不能指定思考力度（Claude Code --effort、Codex model_reasoning_effort、cogito /task 的 effort）
    ENGINE_COGITO: {"name": "cogito", "resume": True, "approval": True, "steer": True, "subagents": True, "effort": True},
    ENGINE_CLI: {"name": "Claude Code", "resume": True, "approval": True, "steer": True, "subagents": True, "effort": True},
    ENGINE_CODEX: {"name": "Codex", "resume": True, "approval": True, "steer": True, "subagents": False, "effort": True},   # 審批與插話：app-server（2026-11-04）
}
CAP_LABEL = {"steer": "插話", "approval": "審批", "subagents": "子 agent"}   # 會缺的那幾項，講給人聽的名字
IN_FLIGHT = ("approve", "reject", "/stop", "/steer")   # 任務進行中的互動（不是派新任務）


def running_engine(aid: str) -> str:
    """正在跑這件事的引擎；沒在工作就回空字串。工作中的互動要找【它】，不是設定面板現在選的那個。"""
    if aid in cli_permission:
        return proc_engine(aid)   # 橋自己的子行程有審批在等：這件一定是它在跑（比卡片上記的更確定）
    c = last_report.get(aid) or {}
    return str(c.get("engine") or ENGINE_COGITO) if aid in busy and c.get("status") == "working" else ""
model_sent: dict[str, str] = {}   # aid -> cogito 那邊 office 頻道現在的模型設定（橋最後一次告訴它的；""＝cogito 預設；沒有這個鍵＝不知道）
cogito_pick: dict[str, str] = {}  # aid -> 外殼替 cogito 選過的模型（記住，直到「還原」）
cli_pick: dict[str, str] = {}     # aid -> 外殼替 Claude Code 選過的模型（只收 Claude 型號；跟 cogito、Codex 的分開）
# 思考力度（effort）：跟模型同一套——外殼替這個人選過的，各引擎各一份、選了記住、「還原」收回；沒選＝不帶，交給引擎自己的預設。
CLI_EFFORTS = ["low", "medium", "high", "xhigh", "max"]   # `claude --help` 的 --effort 列舉
EFFORT_RE = re.compile(r"^[a-z]{2,10}$")   # Codex 的等級看型號（models_cache 列的）；這裡只擋怪字（它要進 -c 的 TOML 值）
cli_effort_pick: dict[str, str] = {}      # aid -> 外殼替 Claude Code 選過的力度
codex_effort_pick: dict[str, str] = {}    # aid -> 外殼替 Codex 選過的力度
cogito_effort_pick: dict[str, str] = {}   # aid -> 外殼替 cogito 選過的力度（型號收不收由 cogito 判斷：Claude 照 capabilities）
effort_sent: dict[str, str] = {}          # aid -> cogito 那個頻道現在的力度設定（橋最後一次送的；""＝已清掉）——同 model_sent
# 三個引擎的型號互不相通（Claude Code 只跑 Claude、Codex 只跑 OpenAI、cogito 看它自己的 provider），
# 所以清單、記住的選擇、預設都各自一份。2026-09-17 以前共用一份：cogito 改走 OpenAI 後，Claude Code 的選單裡列的是 GPT。


def is_claude_model(m: str) -> bool:
    """Claude Code 吃得下的型號：claude-* 或它的別名（opus／sonnet／haiku，可帶 [1m]）。"""
    m = m.strip().lower()
    return m.startswith("claude") or m.split("[")[0] in ("opus", "sonnet", "haiku")


def cli_default_model() -> str:
    """Claude Code 沒指定時用的模型：OFFICE_DEFAULT_MODEL（預設 claude-opus-5[1m]）；設成空字串＝不帶 --model，交回 Claude Code 自己。"""
    return os.environ.get("OFFICE_DEFAULT_MODEL", "claude-opus-5[1m]").strip()


def cli_model_for(aid: str) -> str:
    """Claude Code 這次用哪個：選過的 > 人設（Claude 型號才算）> 預設。"""
    persona = agents[aid].model if aid in agents else ""
    return cli_pick.get(aid) or (persona if is_claude_model(persona) else "") or cli_default_model()


def cogito_model_for(aid: str) -> str:
    """cogito 這次該設成哪個：選過的 > 人設 > OFFICE_COGITO_MODEL > 空（＝cogito 自己的預設，它依 COGITO_PROVIDER／OPENAI_MODEL／CLAUDE_MODEL 決定）。
    不塞 Claude 預設：cogito 走 OpenAI 又沒有 Anthropic 金鑰時，claude 會被靜默忽略、畫面卻顯示 Opus（實際踩到）。"""
    return (cogito_pick.get(aid) or (agents[aid].model if aid in agents else "")
            or os.environ.get("OFFICE_COGITO_MODEL", "").strip())


def cogito_model(m: str) -> str:
    """`claude-opus-5[1m]` 是 Claude Code 的寫法（選 1M 上下文）；API 沒有這個 id，而 API 的 claude-opus-5 本來就是 1M。"""
    return m.removesuffix("[1m]")


def known_models() -> list[dict]:
    """後備清單：OFFICE_MODELS 有設就用它，否則就是人設裡實際指派過的那些。
    只有在【問不到 cogito】時才會走到——真正的清單來自官方（見 office_models）。"""
    if env := os.environ.get("OFFICE_MODELS", "").strip():
        ids = [m.strip() for m in env.split(",") if m.strip()]
    else:
        ids = sorted({a.model for a in agents.values() if is_claude_model(a.model)} | ({cli_default_model()} - {""}))
    return [{"id": i, "name": i} for i in ids if is_claude_model(i)]


_api_models: tuple[list[dict], float] = ([], 0.0)   # (清單, 抓到的時間)；6 小時內沿用


async def api_models() -> list[dict] | None:
    """橋【自己】問 Anthropic 的 /v1/models。

    為什麼需要這條：CLI 模式根本不經過 cogito，清單卻綁著 cogito 開不開——實際回報過
    「可以選的模型不只 haiku/opus」。橋本來就有 API key（意圖判斷在用），而列模型是
    免費的 GET（不耗 token），沒有理由不自己問。

    快取 6 小時：模型發布是以週計的事。抓失敗就沿用舊的——一份稍舊的清單，
    遠比因為網路抖一下就少掉一半選項有用。
    """
    global _api_models
    if client is None:
        return None
    cached, at = _api_models
    if cached and time.time() - at < 6 * 3600:
        return cached
    try:
        page = await client.models.list(limit=100)
    except Exception as e:      # SDK 的錯誤型別不只一種，這裡不值得逐一列舉
        print(f"⚠ 問不到官方模型清單（{type(e).__name__}）")
        return cached or None
    got = [{"id": m.id, "name": getattr(m, "display_name", "") or m.id} for m in page.data]
    if got:
        _api_models = (got, time.time())
    return got or cached or None


async def cogito_models() -> tuple[list[dict], str] | None:
    """問 cogito「現在真正能用哪些模型」（它再問 Anthropic 的 /v1/models，帶快取）。
    問不到回 None——清單是加值層，拿不到就降級，不讓選單整個消失。"""
    if not COGITO_HTTP:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as cl:
            r = await cl.get(f"{COGITO_HTTP}/models",
                             headers={"Authorization": f"Bearer {COGITO_HTTP_TOKEN}"})
        r.raise_for_status()
        d = r.json()
    except (httpx.HTTPError, ValueError) as e:
        print(f"⚠ 問不到 cogito 的模型清單（用後備清單）：{type(e).__name__}")
        return None
    ms = [m for m in (d.get("models") or []) if isinstance(m, dict) and m.get("id")]
    return (ms, str(d.get("source") or "live")) if ms else None


@app.get("/office/models")
async def office_models():
    """外殼的模型選單。effective：這位員工現在【實際會用】哪個（人設 or 臨時覆蓋）。

    清單優先問 cogito（→ 官方 /v1/models）——手動維護的表必然落後於發布。問不到才用
    後備清單，並用 source 講清楚是哪一種，別讓降級變成無聲的。

    覆蓋是有記憶的（cogito 那邊 session 級持久），所以要把它揭露出來——不然選一次 opus
    就永遠是 opus，而畫面上看不出來，那就是隱形狀態。
    ⚠ effective 只反映【橋送出去的】：有人在 Slack 用 `model` 指令改過，這裡不會知道。
    """
    # 三段來源，由準到粗：cogito（它知道自己的 provider 支援什麼）→ 橋自己問官方
    # → 本地後備。source 一路講出來，降級不能是無聲的。
    got = await cogito_models()
    models, source = got if got else ([], "down")   # cogito 的清單只有 cogito 講得出來（它的 provider 可能是 OpenAI）
    if mine := await api_models():                  # Claude Code 的清單：橋自己問 Anthropic，問不到用本地後備
        cli_list, cli_source = [m for m in mine if is_claude_model(str(m.get("id") or ""))], "api"
    else:
        cli_list, cli_source = known_models(), "local"
    cogito_used: dict[str, str] = {}   # 每人最近一張 cogito 卡上【實際跑的】模型（done 事件回報的，不是設定值）
    for aid_, cards in history.items():
        for c in reversed(cards):
            if c.get("engine") == ENGINE_COGITO and c.get("model"):
                cogito_used[aid_] = str(c["model"])
                break
    # cogito_up：外殼據此決定預設引擎與提示。cogito 沒開時預設指向它，派工只會被拒——而那條拒絕先前只是
    # 一行灰字（實際回報：看板送出「沒有反應」）。這是事實的揭露，不是幫使用者做決定：選單仍可手動切。
    return {"ok": True, "models": models, "source": source, "reset": MODEL_RESET, "cogito_up": bool(got),
            "effective": {aid: cogito_model_for(aid) for aid in agents},            # cogito：""＝cogito 自己的預設
            "cogito_default": os.environ.get("OFFICE_COGITO_MODEL", "").strip(), "cogito_models": cogito_used,
            "cli_list": cli_list, "cli_source": cli_source, "cli_default": cli_default_model(),
            "cli_effective": {aid: cli_model_for(aid) for aid in agents},
            "picks": {"cogito": dict(cogito_pick), "cli": dict(cli_pick)},
            # 引擎：CLI 找不到就不給這個選項（入口資料驅動，跟 repo 那排同一個原則）
            "cli": cli_available(), "cli_cmd": CLI_CMD,
            "codex": codex_available(), "codex_cmd": CODEX_CMD, "codex_models": dict(codex_model),
            "codex_blocked": codex_blocked() if shutil.which(CODEX_CMD) else "",
            # 只差登入：外殼把 Codex 選項留著可選，旁邊給「登入 Codex」；其他原因（沙箱被關、指到 ~/.codex）才整個停用
            "codex_login_needed": bool(shutil.which(CODEX_CMD)) and not codex_setup_problem() and not codex_logged_in(),
            "codex_list": codex_model_list() if codex_available() else [],
            "codex_effective": dict(codex_model_sent), "codex_default": os.environ.get("OFFICE_CODEX_MODEL", "").strip(),
            "codex_mcp": list(office_mcp_servers()),   # Codex 員工拿到的 MCP（照抄 Claude Code 員工的），外殼講出來
            "engines": {aid: engine_of(aid) for aid in agents},
            "engine_caps": ENGINE_CAPS,   # 外殼的按鈕、提示、選單都照這張（跟派工檢查同一份）
            # 思考力度：Claude Code 的固定列舉；Codex 的看型號（codex_list 每個型號的 efforts／default_effort）
            "cli_efforts": CLI_EFFORTS, "cli_effort": dict(cli_effort_pick), "codex_effort": dict(codex_effort_pick),
            "cogito_effort": dict(cogito_effort_pick),   # cogito 的等級看型號（models 每個型號的 efforts，cogito 從 capabilities 取）
            "cli_models": dict(cli_model)}   # CLI 上次實際跑的模型（揭露，不是可設定值）


# ── 指令頁：辦公室的輸入框能打哪些指令（對照 munder-difflin 的 commands 分頁）──────────────
# 跟 office_dispatch 是同一份事實，所以寫在分流旁邊：改了分流規則（例如 Codex 接上插話），這張表一起改。
# when：什麼時候有效——busy（工作中）、approval（有待審批）、idle（閒置；閒置時其餘文字都是新任務）。
# cogito 那幾條是它自己的聊天指令，原樣轉給 cogito（定義在 cogito-agent internal/chatbot/core.go 的 helpText）。
# 刻意不列：model（換模型走輸入框下方的設定，直接打會讓橋記的模型跟 cogito 對不上）、pair（授權，只給管理員）、
# get（把檔案傳回聊天，辦公室這條平台沒實測過）。
COGITO_CMD_GROUP = "cogito 指令（原樣轉給 cogito）"
OFFICE_COMMANDS = [
    {"cmd": "/stop", "desc": "中止這件事，不管做到哪", "when": "busy", "group": "任務進行中"},
    {"cmd": "/steer ", "desc": "插話：不中止，補一句話糾正方向（下一回合生效）", "example": "/steer 先別改測試，專心修 bug",
     "when": "busy", "cap": "steer", "group": "任務進行中"},
    {"cmd": "approve", "desc": "核准待審的操作", "when": "approval", "cap": "approval", "group": "審批"},
    {"cmd": "reject ", "desc": "駁回，後面可以接理由（會轉給員工）", "example": "reject 不要刪檔，改成移到 archive/",
     "when": "approval", "cap": "approval", "group": "審批"},
    {"cmd": "開工。照板子推進，先做相依都滿足的票，最多 3 人並行。", "desc": "板子開好後，叫主持人開始分工",
     "when": "idle", "cap": "subagents", "group": "看板", "agents": (KANBAN,)},
    {"cmd": "status", "desc": "這個頻道的花費、token、歷史長度與模型", "when": "idle", "engines": ("cogito",), "group": COGITO_CMD_GROUP},
    {"cmd": "compress", "desc": "手動摺疊 context，縮短歷史省成本", "when": "idle", "engines": ("cogito",), "group": COGITO_CMD_GROUP},
    {"cmd": "goal ", "desc": "設一個驗收標準，追到判定達成為止（goal status／pause／resume／clear 管理）",
     "example": "goal 報表每一列都有連結與日期", "when": "idle", "engines": ("cogito",), "group": COGITO_CMD_GROUP},
    {"cmd": "memory list", "desc": "列出待審的記憶提案（含編號）", "when": "idle", "engines": ("cogito",), "group": COGITO_CMD_GROUP},
    {"cmd": "apply memory ", "desc": "放行記憶提案；不帶編號＝全部", "example": "apply memory 1 3",
     "when": "idle", "engines": ("cogito",), "group": COGITO_CMD_GROUP},
    {"cmd": "reject memory ", "desc": "丟棄記憶提案；不帶編號＝全部", "example": "reject memory 2",
     "when": "idle", "engines": ("cogito",), "group": COGITO_CMD_GROUP},
    {"cmd": "undo memory", "desc": "列出或撤回 72 小時內自動放行的記憶（帶編號＝撤回那一條）",
     "when": "idle", "engines": ("cogito",), "group": COGITO_CMD_GROUP},
]


def card_origin(c: dict) -> str:
    """這張卡是誰派的：開卡時記的欄位為準；更早的卡沒有這個欄位，才從卡上的字推（推不出來就留空，不猜）。"""
    if c.get("origin"):
        return str(c["origin"])
    if str(c.get("task", "")).startswith("支援"):
        return "委派"
    for e in c.get("events", [])[:6]:
        t = str(e.get("text", ""))
        if t.startswith("📋 支援"):
            return "委派"
        if t.startswith("🗓 班表任務") and "開跑" in t:
            return "班表"
        if t.startswith(NOTE_MARK):
            return "老闆"
    return ""


@app.get("/office/tasks")
def office_tasks():
    """全辦公室的任務卡摘要（任務看板，對照 munder-difflin 的 tasks 分頁）。
    不另存一份：直接讀每個人的卡片史——所以範圍就是每人最近 20 張（history 的上限），回應裡講明。"""
    out = []
    for aid, cards in history.items():
        if aid not in agents:
            continue
        for c in cards:
            if c.get("status") == "note":
                continue   # 雜記卡不是任務
            # 看板那張寫明是「主持人」：只寫「看板」會跟任務看板本身混在一起，看不出是一個在做事的角色
            out.append({"agent": aid, "name": agents[aid].name + ("主持人" if aid == KANBAN else ""), "id": c.get("id"),
                        "task": str(c.get("task") or "")[:160], "status": c.get("status"),
                        "day": c.get("day", ""), "at": c.get("at", ""), "end": c.get("end", ""),
                        "engine": c.get("engine") or "",   # 早期的卡沒記引擎：留空，不猜
                        "origin": card_origin(c), "from": c.get("from", ""), "verdict": c.get("verdict", ""),
                        "approval": c.get("status") == "working" and aid in pending_approval and last_report.get(aid) is c})
    out.sort(key=lambda x: (x["day"], x["at"]), reverse=True)
    return {"ok": True, "cards": out, "per_agent": 20}


@app.post("/office/verdict")
async def office_verdict(d: dict):
    """老闆驗收：accepted（通過）／changes（要求修改，note 是修改意見）。只收待驗收的卡——
    已經定案的不准改口：帳上已經有一筆了，要再改就派「接著做」，新的那次執行會再進待驗收。"""
    aid, v, note = str(d.get("agent") or ""), d.get("verdict"), str(d.get("note") or "").strip()[:500]
    cid = d.get("card")
    card = find_card(aid, cid) if isinstance(cid, int) and not isinstance(cid, bool) else None
    if v not in ("accepted", "changes"):
        return {"ok": False, "error": "verdict 只能是 accepted 或 changes"}
    if card is None or card.get("verdict") not in ("pending", "skipped"):   # 略過＝沒看，事後還能補驗
        return {"ok": False, "error": "那張卡不在待驗收（可能已經驗過了）"}
    card["verdict"], card["verdict_at"] = v, time.strftime("%m-%d %H:%M")
    if note:
        card["verdict_note"] = note
    card["events"].append({"at": time.strftime("%H:%M:%S"),
                           "text": "✅ 老闆驗收通過" if v == "accepted" else "↺ 老闆要求修改" + (f"：{note}" if note else "")})
    audit("task.verdict", aid, card=card["id"], task_id=card.get("task_id"), verdict=v, note=note)
    if aid in agents:   # 生活的記憶：老闆的評語是會拿出來聊的事
        agents[aid].remember((f"老闆驗收通過了「{card['task']}」" if v == "accepted"
                              else f"老闆要我修改「{card['task']}」" + (f"：{note}" if note else "")), imp=7, kind="work")
    if note and aid in agents:   # 工作的記憶：接在人設後面，下次同類的活照做（生活那條只是聊天素材，工作時讀不到）
        add_feedback(aid, str(card.get("task") or ""), note)
    if v == "accepted" and card.get("status") == "ok" and aid in agents:
        asyncio.create_task(propose_skill(aid, card))   # 通過的做法值不值得變成技能：背景反思，不擋這個請求
    notify("agent", aid)
    await sync_emote(aid)
    return {"ok": True}


# ── 收工後的技能提案（Claude Code／Codex 員工）──────────────────────────────
# 回饋迴圈「學」的那一半（「量」的那一半是班表效率）：老闆驗收通過一張卡，就讓模型讀那次的完整紀錄，
# 判斷有沒有「下次同類任務可以照做」的流程，有就寫成技能【提案】。提案放在橋自己的目錄——員工碰不到，
# 不能自己批自己——老闆在檔案卡按「採用」才搬進員工工作區的 .claude/skills/，下次派工就用得上。
# 反思提示與安全把關移植自 cogito-agent 的 internal/evolve（skill_synth.go、skill_gate.go）：那套在 cogito 上
# 跑過、踩過「同一流程換名字寫十份」的坑；9 月起工作改走 Claude Code 之後，它就沒再被觸發過（2026-11-10 盤點）。
SKILL_MODEL = os.environ.get("OFFICE_SKILL_MODEL", "sonnet")   # 反思要讀懂一整段工作紀錄：Haiku 太勉強
SKILL_PROPOSALS = TEAM_DIR / "skill-proposals"                  # <aid>/<name>/SKILL.md：等老闆審
SKILL_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,48}")
SKILL_TRACE_MAX = 24000   # 送去反思的紀錄上限（字）：頭尾都留，中間省略
SKILL_BODY_MAX = 12000
skill_sem = asyncio.Semaphore(1)   # 一次反思一張：每次都是一個 Claude Code 行程

SKILL_REFLECT_RULES = """你是一個負責「技能萃取」的反思者。看完一段【老闆已驗收通過】的工作紀錄後，
判斷其中是否存在一個「可複用、可泛化」的操作流程，值得寫成技能（SKILL.md），讓這位員工下次遇到同類任務直接照做。

判準（從嚴）：
- 只有當流程【具體、可重複、跨任務有價值】時才保存；一次性瑣事、與本任務資料強綁定的步驟不要保存。
- 技能正文寫「怎麼做」的步驟指南，不要把這次的具體檔名、數值、日期寫死。
- 問「分辨得開嗎」，不是「已經夠多了」。訊息會附上這位員工現有的技能（含等審的提案）。技能是按需載入的：
  平常只看得到 name 與 description，用到才讀正文，所以多一個【真的不同】的技能幾乎不花錢。
  但挑技能時只看得到 description——若你的 description 跟清單裡某條擺在一起分不開，回 worth_saving:false。
  同一個流程換個名字寫第二次，就是這種情況。
- 記錄「這次決定了什麼」不是技能。技能是「下次遇到同類任務要怎麼做」；若 Examples 其實就是這次的答案本身，
  那它屬於記憶，不是技能——回 false。
- 刪掉不改變行為的句子。拿掉它，執行者的行為會不一樣嗎？「請仔細思考」「務必確保品質」這類話跟預設行為沒有差別。
- 紀錄裡繞了遠路、撞過牆、被拒絕過的地方，正是技能最該寫的：下次直接走對的路。
  特別留意能讓下次【更快、更省】的做法——少一輪搜尋、少讀一個大檔、先寫產出再補細節。

body 用 markdown 分三段：
## When to use
- 觸發情境（什麼任務該用這技能）
## Steps
1. 具體、命令層級的步驟（不要寫死本次的檔名或數值）。每一步都要寫「怎麼算做完」——一個看得見的結果
   （某個檔案存在、某個指令成功、輸出裡含某個字串）。
## Examples
- 真實範例：做法與預期結果

另有兩段選填（有真實內容才寫）：
## Required from user
- 開工前需要老闆先提供、員工自己拿不到的東西
## Forbidden actions
- 這個流程裡不可做的事，一行一條，寫踩過的雷。寫行為描述，不要貼危險指令原文（安全掃描看全文、不看語境）。

name 用 kebab-case 小寫英數（a-z0-9 . _ -），description 一句話：做什麼＋何時用。不值得保存就只回 worth_saving:false。"""

SKILL_TOOL = {"name": "skill", "input_schema": {"type": "object", "required": ["reason", "worth_saving"], "properties": {
    "reason": {"type": "string", "description": "先寫判斷：這段紀錄裡可複用的流程是什麼、為什麼值得或不值得存（一兩句）"},
    "worth_saving": {"type": "boolean"}, "name": {"type": "string"},
    "description": {"type": "string"}, "body": {"type": "string"}}}}

# 正文的安全黑名單（照 cogito skill_gate.go）：技能是員工未來行為的來源，指示危險操作或觸及憑證的一律不收
SKILL_DANGER = [(re.compile(p, re.I), why) for p, why in (
    (r"rm\s+-[rf]", "遞迴／強制刪除"), (r"\bsudo\b", "提權 sudo"),
    (r"(curl|wget)[^\n|]*\|\s*(sudo\s+)?(ba)?sh", "管道執行遠端腳本"), (r"chmod\s+-?R?\s*777", "過度開放權限"),
    (r":\(\)\s*\{", "fork bomb"), (r"\b(mkfs|dd\s+if=)", "磁碟覆寫"), (r">\s*/dev/sd", "寫入裸磁碟"),
    (r"(id_rsa|\.ssh/|\.aws/credentials|\.env\b|private key)", "觸及憑證／機密"),
    (r"git\s+push\s+.*--force|push\s+-f\b", "強制 push"),
    (r"(allowUnsandboxedCommands|dangerouslyDisableSandbox|--dangerously-skip-permissions|bypassPermissions)", "關沙箱／跳過權限"))]


def skill_dirs(aid: str) -> tuple[Path, Path | None]:
    """（等審的提案、生效中的技能）。生效的放員工工作區的 .claude/skills/——Claude Code 從工作目錄載入技能。"""
    return SKILL_PROPOSALS / aid, (CHANNELS_DIR / f"office_{aid}" / ".claude" / "skills" if CHANNELS_DIR else None)


def read_skills(root: Path | None) -> list[dict]:
    if root is None or not root.is_dir():
        return []
    out = []
    for f in sorted(root.glob("*/SKILL.md")):
        fm = skill_frontmatter(f)
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        out.append({"name": f.parent.name, "description": fm.get("description", ""), "body": text[:SKILL_BODY_MAX + 2000],
                    "at": time.strftime("%m-%d %H:%M", time.localtime(f.stat().st_mtime))})
    return out


def skill_gate(name: str, description: str, body: str) -> list[str]:
    """不通過的原因（空＝通過）。提案寫進去之前、老闆按採用之前各檢查一次（檔案可能在中間被改過）。"""
    issues = []
    if not SKILL_NAME_RE.fullmatch(name or ""):
        issues.append("名稱只能是 2–49 字的小寫英數與 . _ -")
    if not (description or "").strip() or len(description) > 300:
        issues.append("說明要有、而且 300 字內")
    if len(body or "") > SKILL_BODY_MAX:
        issues.append(f"正文超過 {SKILL_BODY_MAX} 字")
    for sec in ("## When to use", "## Steps"):
        if sec not in (body or ""):
            issues.append(f"少了「{sec}」段")
    for rx, why in SKILL_DANGER:
        if rx.search(f"{description}\n{body}"):
            issues.append(f"含危險操作：{why}")
    return issues


def render_steps(steps: list[dict]) -> str:
    txt = "\n".join(f"[{s.get('kind')}{(' ' + s['name']) if s.get('name') else ''}] {s.get('text', '')}" for s in steps)
    if len(txt) > SKILL_TRACE_MAX:
        half = SKILL_TRACE_MAX // 2
        txt = txt[:half] + "\n…（中間省略）…\n" + txt[-half:]
    return txt


def card_note(aid: str, card: dict, text: str) -> None:
    """記在【這張】卡上（反思是驗收之後才跑完的，那時這個人最新的卡可能已經是別張）。"""
    card["events"].append({"at": time.strftime("%H:%M:%S"), "text": text})
    notify("agent", aid)


async def propose_skill(aid: str, card: dict) -> None:
    """驗收通過的那張卡 → 反思 → 值得就寫成技能提案（等老闆在檔案卡採用）。一張卡只反思一次。"""
    # ponytail: 只做 Claude Code 的卡——採用的技能放 .claude/skills/，Codex 讀的是 CODEX_HOME 底下的技能，提案了也用不到。
    # 實測（2026-11-10，Claude Code 2.1.319）：工作區根跑載得到；worktree（自己的 git 根）要靠 --add-dir 工作區根才載得到，
    # 橋綁 repo 時本來就會加（cli_extra_dirs）。
    if card.get("skill_reflected") or not card.get("ts") or card.get("engine") != ENGINE_CLI \
            or not cli_available() or CHANNELS_DIR is None:
        return
    card["skill_reflected"] = True
    t0, t1 = card_window(aid, card)
    steps, _src = trace_cli(str(card.get("session") or ""), t0, t1)
    if not steps:
        return
    task = next((str(e["text"]).split("：", 1)[1] for e in card["events"]
                 if str(e.get("text", "")).startswith(("📋 接到任務：", "💬 老闆："))), str(card.get("task") or ""))
    proposed, active = skill_dirs(aid)
    have = [f"- {x['name']}：{x['description']}" for x in read_skills(active) + read_skills(proposed)]
    prompt = f"任務：\n{task}\n\n工作紀錄：\n{render_steps(steps)}"
    # 守則一起給：紀錄是「當時實際怎麼做」，可能正是後來被禁止的舊習慣。實測（2026-11-10）：看板 11/07 那張的反思
    # 寫出「commit 後自己 git merge origin/main」，而守則 11/07 起已改成主線由橋跟上——不給守則，技能會把舊習慣固化下來。
    if rules := persona_text(aid, persona_body(aid)).strip():
        prompt += ("\n\n這位員工現行的守則（技能【不得違背】：守則說不要做的事，技能不能教它做；紀錄裡跟守則衝突的做法要照守則改寫）：\n"
                   + (rules if len(rules) <= 12000 else rules[:12000] + "\n…（後略）"))
    if have:
        prompt += "\n\n這位員工已經有的技能（含等審的提案）——被涵蓋就回 worth_saving:false：\n" + "\n".join(have)
    LIFE_CWD.mkdir(exist_ok=True)   # 空目錄：免得它往上撿到 CLAUDE.md
    brain = CliBrain(CLI_CMD, agent_env(), str(LIFE_CWD), system=SKILL_REFLECT_RULES, model=SKILL_MODEL, timeout=300)
    async with skill_sem:
        try:
            r, cost = await brain.ask(prompt, SKILL_TOOL)
        except CliLifeError as e:
            audit("skill.failed", aid, card=card["id"], error=str(e)[:200])
            card_note(aid, card, f"💡 想把這次的做法整理成技能，但反思沒跑成（{str(e)[:80]}）")
            return
    why = str((r or {}).get("reason") or "").strip()[:200]
    if not r or not r.get("worth_saving"):
        audit("skill.none", aid, card=card["id"], reason=why, api_equiv=round(cost, 4))
        card_note(aid, card, "💡 讀過這次的紀錄：沒有值得存成技能的新做法" + (f"（{why}）" if why else ""))
        return
    name = str(r.get("name") or "").strip().lower()
    desc = re.sub(r"[\r\n\"\\]+", " ", str(r.get("description") or "")).strip()
    body = str(r.get("body") or "").strip()
    if issues := skill_gate(name, desc, body):
        audit("skill.gated", aid, card=card["id"], name=name[:60], issues=issues[:5])
        card_note(aid, card, f"💡 整理出的技能「{name[:40]}」沒過把關，沒存：{'；'.join(issues[:3])}")
        return
    d = proposed / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f'---\nname: {name}\ndescription: "{desc}"\n---\n'
                                f"<!-- pixel-office 從卡 #{card['id']}（{agents[aid].name}，{time.strftime('%Y-%m-%d')}）的工作紀錄整理出的提案 -->\n\n"
                                f"{body}\n", encoding="utf-8")
    audit("skill.proposed", aid, card=card["id"], name=name, api_equiv=round(cost, 4))
    card_note(aid, card, f"💡 這次的做法整理成技能提案「{name}」：{desc}——到{agents[aid].name}的檔案卡看內容，按採用下次派工就用得上")


@app.get("/office/skills/{aid}")
def office_skills(aid: str):
    if aid not in agents:
        return {"ok": False, "error": "查無此員工"}
    proposed, active = skill_dirs(aid)
    return {"ok": True, "proposed": read_skills(proposed), "active": read_skills(active)}


@app.post("/office/skills")
async def office_skill_action(d: dict):
    """老闆處理技能：adopt＝採用提案（搬進員工的 .claude/skills/，同名就換新）、discard＝丟掉提案、remove＝撤掉已採用的。"""
    aid, name, act = str(d.get("agent") or ""), str(d.get("name") or ""), d.get("action")
    if aid not in agents:
        return {"ok": False, "error": "查無此員工"}
    if not SKILL_NAME_RE.fullmatch(name):   # 名稱沒有斜線、點點：底下的路徑一定落在這兩個目錄裡
        return {"ok": False, "error": "技能名稱不合法"}
    proposed, active = skill_dirs(aid)
    if active is None:
        return {"ok": False, "error": "沒有員工工作區（未設 OFFICE_WORKSPACES）"}
    src, dst = proposed / name, active / name
    if act == "adopt":
        f = src / "SKILL.md"
        if not f.is_file():
            return {"ok": False, "error": "沒有這份提案（可能已經處理過）"}
        text = f.read_text(encoding="utf-8", errors="replace")
        if issues := skill_gate(name, skill_frontmatter(f).get("description", ""), text):
            return {"ok": False, "error": "這份提案沒過把關：" + "；".join(issues[:3])}
        replaced = dst.exists()
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "SKILL.md").write_text(text, encoding="utf-8")
        shutil.rmtree(src)
        audit("skill.adopted", aid, name=name, replaced=replaced, by="office-web")
    elif act == "discard":
        if not src.is_dir():
            return {"ok": False, "error": "沒有這份提案（可能已經處理過）"}
        shutil.rmtree(src)
        audit("skill.discarded", aid, name=name, by="office-web")
    elif act == "remove":
        if not dst.is_dir():
            return {"ok": False, "error": "沒有這個技能"}
        shutil.rmtree(dst)
        audit("skill.removed", aid, name=name, by="office-web")
    else:
        return {"ok": False, "error": "action 只能是 adopt、discard 或 remove"}
    notify("agent", aid)
    return {"ok": True}


@app.post("/office/verdict/skip")
async def office_verdict_skip(d: dict):
    """收件匣「全部略過」：老闆畫面上看到的那幾張待驗收一次收掉（cards＝[{agent, card}]，只認畫面上那幾張——
    按下去的瞬間才進來的新交付不會被一起略過）。略過不是通過也不是要求修改：不進員工的記憶與人設回饋，
    帳本每張記一筆 verdict=skipped；卡上照樣能事後補驗。"""
    items = d.get("cards") if isinstance(d.get("cards"), list) else []
    now, who, n = time.strftime("%m-%d %H:%M"), set(), 0
    for x in items[:200]:
        cid = x.get("card") if isinstance(x, dict) else None
        aid = str(x.get("agent") or "") if isinstance(x, dict) else ""
        card = find_card(aid, cid) if isinstance(cid, int) and not isinstance(cid, bool) else None
        if card is None or card.get("verdict") != "pending":
            continue   # 已經驗過、或不存在：跳過，不算錯——畫面可能慢了一拍
        card["verdict"], card["verdict_at"] = "skipped", now
        card["events"].append({"at": time.strftime("%H:%M:%S"), "text": "⏭ 老闆略過驗收"})
        audit("task.verdict", aid, card=card["id"], task_id=card.get("task_id"), verdict="skipped", note="")
        who.add(aid); n += 1
    for aid in who:
        notify("agent", aid)
        await sync_emote(aid)
    return {"ok": True, "skipped": n}


def skill_frontmatter(path: Path) -> dict[str, str]:
    """SKILL.md 開頭 --- 之間的 name／description（description 可能是單行，也可能是 > 或 | 接縮排的多行）。讀不到回空。"""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:60]
    except OSError:
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    i = 1
    while i < len(lines) and lines[i].strip() != "---":
        m = re.match(r"(name|description):\s*(.*)$", lines[i])
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val in (">", "|", ">-", "|-"):
                buf = []
                while i + 1 < len(lines) and lines[i + 1].startswith((" ", "\t")):
                    i += 1
                    buf.append(lines[i].strip())
                val = " ".join(buf)
            out[key] = val.strip().strip('"').strip("'")
        i += 1
    return out


def skill_dir_descriptions(*roots: Path) -> dict[str, str]:
    """技能資料夾名稱（＝技能名）→ 說明。只收磁碟上找得到 SKILL.md 的；內建在 CLI 裡的技能沒有檔案，就沒有說明。"""
    out: dict[str, str] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for f in root.rglob("SKILL.md"):
            fm = skill_frontmatter(f)
            name = fm.get("name") or f.parent.name
            if fm.get("description"):
                out.setdefault(name, fm["description"][:200])
                out.setdefault(f.parent.name, fm["description"][:200])
    return out


MCP_STATUS_WORDS = {"connected": "已連上", "pending": "開工當下還在連線（Claude Code 回報時還沒連完，不代表連不上）",
                    "failed": "連不上", "needs-auth": "要先登入", "disabled": "停用中"}


def engine_caps(eng: str) -> dict:
    """指令頁下半：這個引擎裝了什麼——技能、CLI 指令、子 agent、MCP、外掛。只講看得到證據的：
    Claude Code 用它開工時自己回報的清單（cli_caps），Codex 讀員工 CODEX_HOME 底下的技能檔與橋帶給它的 MCP。"""
    if eng == ENGINE_CLI:
        if not cli_caps.get("tools"):
            return {"note": "還沒有員工用 Claude Code 跑過任務——跑過一次，這裡才知道它裝了哪些技能與指令"}
        cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")).expanduser()
        desc = skill_dir_descriptions(cfg / "skills", cfg / "plugins")
        skills = [x["name"] for x in cli_caps.get("skills") or []]
        skill_set = set(skills) | {n.split(":")[-1] for n in skills}
        term = set(cli_caps.get("terminal_only") or [])
        builtin = [x for x in cli_caps.get("slash") or [] if x not in skill_set and x not in term and not x.startswith("_")]
        who = agents[cli_caps["agent"]].name if cli_caps.get("agent") in agents else cli_caps.get("agent", "")
        return {"source": f"{who} 於 {cli_caps.get('at', '')} 開工時 Claude Code 自己回報的清單",
                "skills": [{"name": n, "description": desc.get(n.split(":")[-1], "")} for n in skills],
                "slash": builtin, "terminal_only": sorted(term), "agents": cli_caps.get("agents") or [],
                "plugins": cli_caps.get("plugins") or [],
                # init 在 MCP 連完之前就送出，所以多半是 pending——那不是壞掉，照字面顯示會讓人以為連不上
                "mcp": [{"name": m["name"], "description": MCP_STATUS_WORDS.get(str(m.get("description", "")).removeprefix("狀態："),
                                                                                m.get("description", ""))}
                        for m in cli_caps.get("mcp") or []],
                "note": "每件任務是一次 claude -p：技能點一下就能帶進輸入框當任務用；內建 slash 指令多半是互動介面用的，列出來給你參考。"}
    if eng == ENGINE_CODEX:
        home = codex_home()
        skills = []
        for f in sorted((home / "skills").rglob("SKILL.md")) if (home / "skills").is_dir() else []:
            fm = skill_frontmatter(f)
            skills.append({"name": fm.get("name") or f.parent.name, "description": fm.get("description", "")[:200]})
        allowed = office_mcp_allowed()
        return {"source": f"{home}/skills（Codex 員工自己的設定目錄）", "skills": skills,
                "mcp": [{"name": n, "description": "自動核准（員工 profile 有放行）" if n in allowed else "每次跳審批卡（班表無人值守時自動拒）"}
                        for n in office_mcp_servers()],
                "note": "Codex 會自己判斷要不要用技能；它的 slash 指令只在互動介面有，辦公室走 codex app-server 用不到。你本人的 ~/.agents/skills 不給 Codex 員工。"}
    return {}


@app.get("/office/commands")
def office_commands(agent: str = "", engine: str = ""):
    """這位員工、這個引擎能打的指令。engine 沒帶就用他現在生效的引擎（外殼會帶設定面板裡選的那個）。"""
    if agent not in agents:
        return {"ok": False, "error": "沒有這位員工"}
    eng = engine if engine in ENGINE_CAPS else engine_of(agent)
    cap = ENGINE_CAPS[eng]
    # engines＝那個引擎自己的聊天指令（cogito 的 status 之類）；cap＝要引擎有這項能力（插話、審批⋯）才列
    items = [{k: v for k, v in c.items() if k not in ("engines", "agents", "cap")} for c in OFFICE_COMMANDS
             if eng in c.get("engines", ENGINE_CAPS) and (not c.get("cap") or cap[c["cap"]]) and agent in c.get("agents", (agent,))]
    notes = ["閒置時，其他任何文字都是派一件新任務。", "換引擎、模型、工作 repo：輸入框下方的 ⚙ 設定。"]
    if lack := [v for k, v in CAP_LABEL.items() if not cap[k]]:
        notes.append(f"{cap['name']} 引擎目前不支援{'、'.join(lack)}" + ("。" if cap["steer"] else "：要補充就等它收工再派，或中止重派。"))
    return {"ok": True, "engine": eng, "items": items, "notes": notes, "caps": engine_caps(eng)}


@app.post("/office/pick")
async def office_pick(d: dict):
    """外殼選了模型／思考力度就當場記下（2026-12-04 回報：以前要派一件任務才生效——想改回原本的、或選「還原」，
    都得先讓員工跑一件事）。記的是派工時讀的同一份（cli_pick／codex_model_sent／cogito_pick 與三份力度），
    驗證照派工那套；cogito 那邊照舊隨下一件任務送過去。只帶 model 或只帶 effort 都行。"""
    global _dirty
    aid, eng = str(d.get("agent") or ""), str(d.get("engine") or "")
    if aid not in agents:
        return {"ok": False, "error": "查無此員工"}
    if eng not in ENGINE_CAPS:
        return {"ok": False, "error": "不認得的引擎"}
    model = str(d.get("model") or "").strip() if "model" in d else None
    effort = str(d.get("effort") or "").strip().lower() if "effort" in d else None
    if model is not None:
        store = {ENGINE_CLI: cli_pick, ENGINE_CODEX: codex_model_sent, ENGINE_COGITO: cogito_pick}[eng]
        if model in ("", MODEL_RESET):
            store.pop(aid, None)
        elif eng == ENGINE_CLI and not is_claude_model(model):
            return {"ok": False, "error": f"Claude Code 跑不了 {model[:40]}"}
        elif eng == ENGINE_CODEX and (model.startswith("claude") or not (
                (model in [m["id"] for m in known]) if (known := codex_model_list()) else CODEX_MODEL_RE.fullmatch(model))):
            return {"ok": False, "error": f"Codex 的型號清單沒有「{model[:40]}」"}
        else:
            store[aid] = model
        audit("model.pick", aid, engine=eng, model=model or MODEL_RESET, by="office-web")
    if effort is not None:
        store = {ENGINE_CLI: cli_effort_pick, ENGINE_CODEX: codex_effort_pick, ENGINE_COGITO: cogito_effort_pick}[eng]
        if effort in ("", MODEL_RESET):
            store.pop(aid, None)
        elif not EFFORT_RE.match(effort) or (eng == ENGINE_CLI and effort not in CLI_EFFORTS):
            return {"ok": False, "error": f"不認得的思考力度：{effort[:20]}"}
        else:
            store[aid] = effort
        audit("effort.pick", aid, engine=eng, effort=effort or MODEL_RESET, by="office-web")
    _dirty = True
    notify("agent", aid)
    return {"ok": True}


@app.post("/office/dispatch")
async def office_dispatch(d: dict):
    """Web 外殼派工/審批 → 轉發 cogito HTTP 入口（token 在橋端，瀏覽器拿不到）。"""
    global _dirty
    aid, text = d.get("agent", ""), (d.get("text") or "").strip()
    if aid not in agents or not text:
        return {"ok": False, "error": "缺 agent 或 text"}
    said = text   # 老闆的原話：底下會接上人數限制、綁 repo 的說明，工作串要記的是這句
    verb = text.split()[0]
    # 防呆：工作中不收新任務（cogito 也會擋，這裡先給即時回饋）。
    # approve/reject/stop/steer 是任務【進行中】的互動，一律放行——擋住中止等於沒有中止，
    # 擋住插話等於把「糾正走偏」的唯一選項留給「殺掉重來」。
    if verb in ("approve", "reject") and (src := approval_from(aid)):
        return {"ok": False, "error": f"這張審批來自 {src}，請回 {src} 核准（cogito 按頻道解析審批）"}
    # 決定綁在【你看到的那張卡】上（稽核 #5）：外殼按鈕帶著卡上的任務 ID，卡在你按下去之前換了（排隊的下一張
    # 補上來）就不算數——不然看的是 A、批的是 B。聊天框手打的 approve 不帶 ID，就是當下這張。
    cur_task = (approval_meta.get(aid) or {}).get("task_id")
    if verb in ("approve", "reject") and (want := str(d.get("task") or "")) and cur_task and want != cur_task:
        return {"ok": False, "error": "你看的那張審批卡已經換成下一張了——請先看過新的這張再決定"}
    if (aid in busy or aid in starting) and verb not in ("approve", "reject", "/stop", "/steer"):
        return {"ok": False, "error": f"{agents[aid].name} 正在工作中（或剛派出去、還在開工），收工後再派新任務"}
    # 「接著做」：這件是某張中止／出錯／失聯的卡的下一次執行（Paperclip 比較筆記第一批）。開工那一刻接到那張後面，
    # 同一個任務底下看得到前後每一次；CLI 本來就接回同一段對話，這裡補的是【卡片層】的關聯。
    if (rid := d.get("resume")) is not None:
        prev = find_card(aid, rid) if isinstance(rid, int) and not isinstance(rid, bool) else None
        if prev is None or (prev["status"] not in ("stopped", "error", "lost", "superseded") and prev.get("verdict") != "changes"):
            return {"ok": False, "error": "那張卡不在，或不是中止／出錯／失聯／要求修改的——沒有東西可以接著做"}
        pending_resume[aid] = (prev["id"], time.monotonic())
    # 插話只在工作中有意義。閒著時不代發成新任務——那會把「糾正」靜默升級成「開工」。
    if verb == "/steer":
        if aid not in busy:
            return {"ok": False, "error": f"{agents[aid].name} 沒在工作中，插不了話——直接派任務就好"}
        if not text[len("/steer"):].strip():
            return {"ok": False, "error": "插話是空的——/steer 後面要接要補的那句話"}
    # 引擎分流：CLI 模式不經過 cogito——它自己就是完整的 agent，橋只負責把它的事件
    # 轉成 office 事件（走位/泡泡/工作串/卡片全部共用同一條投影路徑）。
    want_engine = str(d.get("engine") or "") or engine_sent.get(aid) or (agents[aid].engine if aid in agents else "")
    if want_engine == ENGINE_CODEX and verb not in IN_FLIGHT and (why := codex_blocked()):
        # 選了 Codex 卻不能用：明講原因，不要靜靜改派給 cogito（那會讓人以為是 Codex 在做）
        return {"ok": False, "error": f"Codex 引擎未啟用：{why}"}
    eng_now = engine_of(aid, str(d.get("engine") or ""))
    if verb in IN_FLIGHT and (run_eng := running_engine(aid)):
        # 進行中的互動跟著【正在跑的】引擎走。以前跟著設定面板：cogito 跑到一半把面板改選 Claude Code，
        # 按中止只收了卡、沒叫停 cogito（整理能力表時發現）。
        eng_now = run_eng
    cap = ENGINE_CAPS[eng_now]
    # 思考力度（三個引擎共用的解析）：只看新任務——工作中的互動（核准、插話…）不該順手改設定
    epick = str(d.get("effort") or "").strip().lower() if verb not in IN_FLIGHT else ""
    if epick and epick != MODEL_RESET and not EFFORT_RE.match(epick):
        return {"ok": False, "error": f"不認得的思考力度：{epick[:20]}"}
    cli_mode = eng_now == ENGINE_CLI
    codex_mode = eng_now == ENGINE_CODEX
    # 中止在分流【之前】處理：兩種引擎共用同一條收尾，差別只在「怎麼叫停上游」。
    # 這條路徑不准有任何 return False 的分支——中止按下去就得結束，這是使用者的決定。
    if verb == "/stop":
        card = last_report.get(aid)
        # busy 沒了但卡還開著（上個行程留下的、手打事件開的）也要能收——那正是先前
        # 唯一無解的情況：畫面顯示進行中，中止卻說「沒有進行中的任務」。
        if aid not in busy and not (card and card["status"] == "working"):
            # 閒著的 cogito 員工也轉給 cogito：上一個任務收工後還留在背景的子 agent、背景指令只有它收得到
            # （cogito-agent#1：以前收工後的 /stop 什麼都沒停，它們跑到 claw 關掉）。收了什麼它會回在工作串。
            if eng_now == ENGINE_COGITO and COGITO_HTTP:
                how = await tell_cogito_stop(aid)
                note = ("沒有進行中的任務；已請 cogito 收掉先前留在背景的工作（結果看工作串）"
                        if how.startswith("——已通知") else f"沒有進行中的任務{how}")
                return {"ok": True, "stopped": False, "note": note}
            return {"ok": False, "error": f"{agents[aid].name} 沒有進行中的任務"}
        if proc := cli_procs.get(aid):
            n = kill_tree(proc.pid)   # CLI 沒有優雅中止的入口，砍掉就是砍掉——連子孫一起；done 由 finally 補
            if (fut := cli_permission.get(aid)) and not fut.done():
                fut.set_result((False, "老闆中止了任務"))
            how = f"——砍掉了 {'Codex' if codex_mode else 'CLI'} 行程" + (f"與 {n} 個子行程（MCP 伺服器、背景指令⋯）" if n else "")
        elif cli_mode or codex_mode:
            how = f"（沒有進行中的 {'Codex' if codex_mode else 'CLI'} 行程——直接收掉這張卡）"
        elif COGITO_HTTP:
            how = await tell_cogito_stop(aid)
        else:
            how = "（未設 COGITO_HTTP——畫面收掉了，但沒叫停任何東西）"
        audit("task.stopped", aid, by="office-web", engine=eng_now, note=how[:200], last_tool=last_tool_call(aid))
        await force_stop(aid, how)
        return {"ok": True, "stopped": True}
    # 駁回跟中止同一個道理：它是使用者的【決定】，不是對上游的請求。所以先收卡再轉發，
    # 送不到也照收——逾時的預設行為【本來就是自動拒絕】，結果一致，畫面早一步反映事實
    # 不算說謊。這也保證審批卡永遠有出路：不會再出現「按了駁回卻收不掉」。
    #
    # 核准【刻意不比照】。審批擋的是高危操作：送不出去卻把卡收掉，使用者會以為
    # rm -rf 已經授權執行了，實際上 agent 會等到逾時然後【自動拒絕】——那是相反的結果。
    # 寧可卡留著、明講送不出去（見下面轉發失敗的訊息）。
    if verb == "reject" and aid in pending_approval and aid not in cli_permission:
        audit("approval.rejected", aid, by="office-web", why=text[len("reject"):].strip()[:200], engine=ENGINE_COGITO,
              task_id=cur_task)
        how = await tell_cogito_reject(aid, cur_task)
        clear_approval(aid)
        await sync_emote(aid)                # 頭上的倒數餅圖跟著收
        notify("agent", aid, alert="done")
        await bubble(aid, "⚠ 駁回")
        log_ev(aid, f"🧑‍💼 老闆駁回了這個操作{how}")
        asyncio.create_task(show_rejected(aid))   # 丟出，演完才回工位繼續
        return {"ok": True, "delivered": not how}

    # 不假裝：能力表說沒有的，明講（例：Codex 還沒有子 agent，看板開不了）
    if verb == "/steer" and not cap["steer"]:
        return {"ok": False, "error": f"{cap['name']} 引擎目前不支援插話——要補充就等它收工再派，或中止重派"}
    if verb in ("approve", "reject") and not cap["approval"]:
        return {"ok": False, "error": f"{agents[aid].name} 在 {cap['name']} 引擎上沒有審批——它不會停下來等核准"}
    if aid == KANBAN and verb not in IN_FLIGHT and not cap["subagents"]:
        ok = "或".join(c["name"] for c in ENGINE_CAPS.values() if c["subagents"])
        return {"ok": False, "error": f"看板暫不支援 {cap['name']} 引擎（主持人要派子 agent，這個引擎還沒接）——請改選 {ok}"}
    if (cli_mode or codex_mode) and verb not in ("approve", "reject", "/stop", "/steer"):
        # 只記外殼的選擇；班表派工（scheduled）指定的引擎是那件事的屬性，不是老闆對這個人的決定
        if (eng := str(d.get("engine") or "")) and not d.get("scheduled"):
            engine_sent[aid] = eng
            _dirty = True
        # repo 綁定要在【分流之前】做——先前這裡直接 return，於是 CLI 模式選了 repo
        # 等於沒選：worktree 沒開、任務文字沒帶說明，CLI 就在頻道工作區裡跑，
        # 然後合理地認定自己在 cogito-agent（實際回報過的症狀）。
        wt = None
        if rname := str(d.get("repo") or ""):
            repo = next((r for r in local_repos() if r["name"] == rname), None)
            if repo is None:
                return {"ok": False, "error": f"不認識的 repo：{rname}（清單見工作 repo 選單）"}
            bound = bind_repo(aid, repo)
            if isinstance(bound, str):
                return {"ok": False, "error": bound}
            wt = worktree_path(aid, bound[0])
            # CLI 直接在 worktree 裡跑，所以措辭與 cogito 版不同：不必叫它 cd 進去，
            # 但「不要 push、不要碰原目錄」這條對誰都一樣。
            text = (f"{text}\n\n【工作 repo】你現在就在 {repo['path']} 的 git worktree 裡（{wt}，"
                    f"分支 {bound[1]}，與原 repo 共用歷史）。改完 commit 到這個分支即可，"
                    "【不要自己 push、不要碰原目錄】——老闆會自己驗收合併。"
                    # 對外的那一步只走辦公室的工具：員工沙箱沒網路也沒有 gh 登入；工具每次都過審批（tools/office_git_mcp.py）
                    f"要提交 PR 時呼叫 mcp__office_git__open_pull_request（repo_dir 填 {wt}），它會先跳審批給老闆、准了才推上去開 PR。"
                    + (f"\n{bound[2]}" if bound[2] else ""))   # 跟上主線的結果（快轉／重開／合併／有衝突）照實講給員工
        # 模型：各引擎各自一份（見 cli_model_for／cogito_model_for／codex_model_sent）。選了會記住，「還原」收回。
        pick = str(d.get("model") or "").strip()
        limit = job_timeout_s(d.get("timeout_min")) if d.get("scheduled") else 0.0   # 班表那條自己的時間上限；老闆派工照預設
        if wt is None and d.get("scheduled") and CHANNELS_DIR is not None:
            wt = CHANNELS_DIR / f"office_{aid}"   # 班表任務沒綁 repo：在工作區根跑，不繼承上一張卡的 worktree
        if codex_mode:
            model_note: tuple = ()
            # 模型：外殼這次選的 > 上次替 Codex 選過的（記住）> 交給 run_codex_task（接續那條 thread 的模型 > OFFICE_CODEX_MODEL > Codex 預設）。
            # 辦公室預設是 Claude 的 claude-opus-5[1m]，Claude 型號一律不送給 Codex。「還原」＝收回選過的。
            if pick == MODEL_RESET:
                codex_model_sent.pop(aid, None)
                _dirty = True
            elif pick and not pick.startswith("claude"):
                # 只收 Codex 自己清單上的型號（稽核 #13：以前只排除 claude 開頭，什麼字串都往 -m 送）；清單讀不到
                # （員工的 Codex 還沒跑過）就只收長得像型號的。不收的不換、沿用，卡上講一句——同思考力度的作法
                known = [m["id"] for m in codex_model_list()]
                if (pick in known) if known else CODEX_MODEL_RE.fullmatch(pick):
                    codex_model_sent[aid] = pick
                    _dirty = True
                else:
                    model_note = (f"ℹ Codex 的型號清單沒有「{pick[:40]}」，這次沿用 {codex_model_sent.get(aid) or 'Codex 預設型號'}",)
            codex_want = codex_model_sent.get(aid, "")
            if epick == MODEL_RESET:
                codex_effort_pick.pop(aid, None)
                _dirty = True
            elif epick:
                codex_effort_pick[aid] = epick
                _dirty = True
            eff = codex_effort_for(aid, codex_want)
            notes = model_note + ((f"ℹ {codex_want or 'Codex 預設型號'} 不收思考力度 {codex_effort_pick[aid]}，這次用它自己的預設",)
                                  if codex_effort_pick.get(aid) and not eff else ())
            if not d.get("scheduled"):   # 老闆的原話（綁 repo 的說明接上去之前）：工作串的「接到任務」放全文，不只卡片標題那 80 字
                pending_note[aid] = boss_note(said)
            hold_start(aid, asyncio.create_task(run_codex_task(aid, text, wt, codex_want, fresh=bool(d.get("scheduled")), effort=eff, notes=notes,
                                                               timeout=limit)))
            return {"ok": True, "engine": ENGINE_CODEX, "repo": bool(wt), "model": codex_want, "effort": eff}
        if pick == MODEL_RESET:
            cli_pick.pop(aid, None)
            _dirty = True
        elif pick and is_claude_model(pick):
            cli_pick[aid] = pick
            _dirty = True
        notes = []   # 沒照選的用：說明等新卡開了才寫（run_cli_task），派工當下寫會掛到上一張卡
        if pick and pick != MODEL_RESET and not is_claude_model(pick):
            notes.append(f"ℹ Claude Code 跑不了 {pick}，這次沿用 {cli_model_for(aid) or 'Claude Code 預設'}")
        cli_want = cli_model_for(aid)
        if epick == MODEL_RESET:
            cli_effort_pick.pop(aid, None)
            _dirty = True
        elif epick in CLI_EFFORTS:
            cli_effort_pick[aid] = epick
            _dirty = True
        elif epick:
            notes.append(f"ℹ Claude Code 沒有「{epick}」這個思考力度，這次沿用 {cli_effort_pick.get(aid) or 'Claude Code 預設'}")
        cli_eff = cli_effort_pick.get(aid, "")
        if not d.get("scheduled"):   # 同上
            pending_note[aid] = boss_note(said)
        hold_start(aid, asyncio.create_task(run_cli_task(aid, text, wt, cli_want, fresh=bool(d.get("scheduled")), effort=cli_eff,
                                                         notes=tuple(notes), timeout=limit)))
        return {"ok": True, "engine": ENGINE_CLI, "repo": bool(wt), "model": cli_want, "effort": cli_eff}
    if cli_mode or codex_mode:
        if verb in ("approve", "reject"):
            why = text[len(verb):].strip()
            always = verb == "approve" and bool(d.get("always"))
            rule = approval_permit(aid) if always else None   # 先推（核准後卡就收了）；推不出來就整個不做，不要准了這次卻沒記住
            if always and not rule:
                return {"ok": False, "error": ("Codex 的審批不能設成以後都准（要長期放行，請在員工 profile 放行整台 MCP 伺服器）" if codex_mode else
                                               "這個操作不能設成以後都准（只有網域、MCP 工具、單一 Bash 指令可以）") + "——請按一般的核准"}
            if await resolve_cli_permission(aid, verb == "approve", why or ("老闆核准" if verb == "approve" else "老闆駁回")):
                if rule:   # 真的送到了才記：送不到的核准不該留下一條許可
                    grant_permit(aid, rule, "當場審批")
                    log_ev(aid, f"🔑 老闆設成以後都准：{rule}")
                return {"ok": True}
            return {"ok": False, "error": f"{agents[aid].name} 沒有待審批的操作"}
        if verb == "/steer":
            msg = text[len("/steer"):].strip()
            if codex_mode:   # Codex：turn/steer 塞進同一輪，不會多一個收工
                if not await codex_steer(aid, msg):
                    return {"ok": False, "error": "插話送不進 Codex（這一輪已經在收尾，或行程不在）"}
            else:
                if not await cli_send(aid, msg):
                    return {"ok": False, "error": "插話送不進 CLI（stdin 已關或行程不在）——這一次的任務已經在收尾"}
                cli_turns[aid] = cli_turns.get(aid, 1) + 1    # 多一則訊息＝多等一個 result
            log_ev(aid, f"🧑‍💼 老闆插話：{msg[:NOTE_MAX]}")
            audit("steer", aid, by="office-web", text=msg[:200], engine=eng_now)
            await bubble(aid, "📨 插話")
            return {"ok": True}
        return {"ok": False, "error": f"{cap['name']} 不支援「{verb}」"}
    if not COGITO_HTTP:
        return {"ok": False, "error": "未設 COGITO_HTTP——cogito 的 HTTP 派工入口未啟用"}
    # 人數上限只對看板有意義（其他人本來就是一個人做），而且不能套在 approve/reject//stop
    # 那些【任務進行中】的互動上——那會把一句 "approve" 變成一段新指令。
    people = d.get("people")
    if aid == KANBAN and verb not in ("approve", "reject", "/stop", "/steer") and isinstance(people, int):
        if not 1 <= people <= len(npcs()):
            return {"ok": False, "error": f"參與人數要在 1–{len(npcs())} 之間"}
        text = with_headcount(text, people)
    # repo 綁定：白名單比對 /office/repos 的清單，不吃路徑（跟封存板的 f= 同一個安全原則）
    if (rname := d.get("repo")) and verb not in ("approve", "reject", "/stop", "/steer"):
        repo = next((r for r in local_repos() if r["name"] == rname), None)
        if repo is None:
            return {"ok": False, "error": f"不認識的 repo：{rname}（清單見工作 repo 選單）"}
        bound = bind_repo(aid, repo)
        if isinstance(bound, str):
            return {"ok": False, "error": bound}
        text = with_repo(text, bound[0], repo["path"], bound[1]) + (f"\n{bound[2]}" if bound[2] else "")
    why = text[len(verb):].strip() if verb in ("approve", "reject") else ""
    if verb in ("approve", "reject") and cur_task:
        text = f"{verb} {cur_task}"   # cogito 把 approve 後面的字當任務 ID；理由只記在帳本
    try:
        async with httpx.AsyncClient(timeout=5) as cl:
            # model：員工的屬性（persona 的 model 欄位），跟任務一起送。空＝不動 cogito
            # 那邊現有的設定（可能是聊天端 `model` 指令設的），別無聲覆蓋人家的選擇。
            payload = {"agent": aid, "text": text}
            # 優先序：外殼這次選的 > 人設。都沒有就【不送這個鍵】——送空字串會把
            # 使用者在聊天端用 `model` 指令選的無聲清掉（要收回覆蓋請明選「還原預設」）。
            pick = str(d.get("model") or "").strip()
            if pick == MODEL_RESET:
                cogito_pick.pop(aid, None)
                _dirty = True
            elif pick:
                cogito_pick[aid] = pick
                _dirty = True
            if m := cogito_model_for(aid):
                payload["model"] = cogito_model(m)
                model_sent[aid] = m
                _dirty = True
            elif model_sent.get(aid) != "":
                # 沒有任何指定、但那個頻道可能還留著舊設定（例：先前橋每次都送 claude-opus-5）或狀態未知：送一次 reset 收回，之後就不再送
                payload["model"] = MODEL_RESET
                model_sent[aid] = ""
                _dirty = True
            # 思考力度：同 model 的規則。選過的送；沒選但那個頻道之前被設過（effort_sent 有值）→ 送一次 reset 收回。
            # 從沒送過的頻道不送（cogito 那邊本來就是空，送 reset 只是多一個欄位）
            if verb not in IN_FLIGHT:   # 核准、插話這些不是新任務，不順手改設定
                if epick == MODEL_RESET:
                    cogito_effort_pick.pop(aid, None)
                    _dirty = True
                elif epick:
                    cogito_effort_pick[aid] = epick
                    _dirty = True
                if e := cogito_effort_pick.get(aid):
                    payload["effort"] = e
                    effort_sent[aid] = e
                    _dirty = True
                elif effort_sent.get(aid):
                    payload["effort"] = MODEL_RESET
                    effort_sent[aid] = ""
                    _dirty = True
            r = await cl.post(f"{COGITO_HTTP}/task", json=payload,
                              headers=cogito_headers(text))
    except httpx.HTTPError as e:
        return {"ok": False, "error": approve_hint(verb, f"cogito 入口連不上：{type(e).__name__}")}
    if r.status_code != 202:
        return {"ok": False, "error": approve_hint(verb, f"cogito 回 {r.status_code}：{r.text[:120]}")}
    if verb == "/steer":
        # 投影：插話上工作串（卡片正開著，直接掛進去）＋泡泡。cogito 端下一輪生效。
        log_ev(aid, f"🧑‍💼 老闆插話：{text[len('/steer'):].strip()[:NOTE_MAX]}")
        audit("steer", aid, by="office-web", text=text[len('/steer'):].strip()[:200], engine=ENGINE_COGITO)
        await bubble(aid, "📨 插話")
    elif verb in ("approve", "reject"):
        audit("approval.approved" if verb == "approve" else "approval.rejected", aid, by="office-web",
              why=why[:200], engine=ENGINE_COGITO, task_id=cur_task)
        clear_approval(aid)  # cogito 確認收到才收卡
        await sync_emote(aid)                # 決定做了，頭上的問號立刻收（不等 sweep）
        notify("agent", aid, alert="done")   # 決定送出去了：給個回饋，不然按完毫無反應
        await bubble(aid, "✓ 放行" if verb == "approve" else "⚠ 駁回")
        log_ev(aid, f"🧑‍💼 老闆{'核准' if verb == 'approve' else '駁回'}了這個操作")
        if desk := WORK_DESK.get(aid):  # 審批完回工位繼續
            await goto(aid, desk)
    else:
        if not await is_chat(text):  # 閒聊由 start 事件記成 💬 對話，這裡不重複
            # ⚠ 不能直接 log_ev：這一刻上一張卡已經收了、cogito 的 start 還沒到，
            # log_ev 會為了放這行字開一張「（雜項）」卡並掛成「進行中」，永遠不會關。
            # 寄放著，等 start 開出真的任務卡再掛進去——這行本來就屬於它要開始的那件事。
            pending_note[aid] = boss_note(said)
    return {"ok": True}


# ── 班表（Devin 對照筆記 ③）：辦公室的例行任務——保全每週巡 repo 之類 ──────────
# 掛在橋而不是 cogito 的 cron：走一般派工路徑，走位/工作串/報告卡全部免費，
# 而且班表是「辦公室的制度」，不是「大腦的排程」。格式見 schedule.json.example。
# ── 班表交付：例行任務收工，把報表送到遠端（Telegram／Slack）─────────────────────────
# 老闆不在辦公室也要看得到產出。目標格式與 cogito 的 COGITO_CRON_NOTIFY 同款：<平台>:<id>，逗號分隔；
# token 用與 cogito 同名的 TELEGRAM_BOT_TOKEN／SLACK_BOT_TOKEN（各自的 .env，永不提交）。
# 交付是 job 的屬性（"deliver": {"file": "trend-{date}.md", "to": [...]}），沒寫就不送——
# 送什麼由班表講清楚，不猜「工作區裡新出現的檔案」。
DELIVER_TO = os.environ.get("OFFICE_DELIVER_TO", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
sched_running: dict[str, dict] = {}   # aid -> {"job": …, "started": epoch}：收工時據此交付


def parse_targets(raw) -> list[tuple[str, str]]:
    """<平台>:<id> 清單（逗號字串或 list）。只認 telegram／slack；長得像 token 的 id 一律擋——
    這欄是收件地址、會出現在工作串上，誤貼憑證等於把它印在畫面（與 cogito parseTarget 同一條理由）。"""
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    out: list[tuple[str, str]] = []
    for t in items:
        plat, _, ident = str(t).strip().partition(":")
        plat, ident = plat.strip().lower(), ident.strip()
        if plat not in ("telegram", "slack") or not ident:
            if str(t).strip():
                print(f"⚠ 交付目標格式不對（要 <平台>:<id>）：{t!r}")
            continue
        if ident.lower().startswith(("xox", "xapp-", "bot")) or len(ident) > 40:
            print(f"⚠ 交付目標 {plat} 的 id 長得像 token，不送：這欄要填頻道／聊天室 id")
            continue
        out.append((plat, ident))
    return out


def job_workdir(aid: str, job: dict) -> Path | None:
    """班表任務在哪裡跑、報表落在哪。沒綁 repo＝員工工作區根（CHANNELS_DIR/office_<aid>），【不是】agent_dir()——
    那個會優先拿上一張卡的 workdir，實測小美的 PM 報表因此寫進她上次任務的 shop_coupon worktree 裡。
    綁了 repo 才回退 agent_dir（worktree 就是那張卡的 workdir）。"""
    if not job.get("repo") and CHANNELS_DIR is not None:
        return CHANNELS_DIR / f"office_{aid}"
    return agent_dir(aid)


def deliver_path(aid: str, job: dict, started: float) -> tuple[Path | None, str]:
    """要送的檔：job.deliver.file 相對於員工工作區根，{date} 是開跑那天。回 (路徑, 為何沒有)。
    檔案沒更新（mtime 早於開跑）也算沒有——把昨天那份標成今天送出去，是說謊。"""
    spec = job.get("deliver") or {}
    pat = str(spec.get("file") or "") if isinstance(spec, dict) else ""
    if not pat:
        return None, ""
    name = pat.replace("{date}", time.strftime("%Y-%m-%d", time.localtime(started)))
    base = job_workdir(aid, job)   # 跟 CLI 實際跑的目錄同一個算法，找檔才找得到
    if base is None:
        return None, f"沒有工作區可找 {name}"
    raw = base / name
    p = resolve_in(base, name)   # 先 resolve 再確認仍在工作區內：員工把報告做成指向 ../../.env 的 symlink，這裡就擋下
    if p is None and (raw.exists() or raw.is_symlink()):
        return None, f"{name} 指向員工工作區以外的位置，拒絕交付（2026-09-17 安全稽核 High #7）"
    if p is None or not p.is_file():
        return None, f"任務結束但沒有產出 {name}"
    if p.stat().st_mtime < started - 1:
        return None, f"任務結束但 {name} 沒有更新（最後修改 {time.strftime('%m-%d %H:%M', time.localtime(p.stat().st_mtime))}）"
    return p, ""


async def send_telegram(cl, chat: str, text: str, path: Path | None) -> None:
    base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    if path is not None:
        r = await cl.post(f"{base}/sendDocument", data={"chat_id": chat, "caption": text[:1024]},
                          files={"document": (path.name, path.read_bytes(), "text/markdown")})
    else:
        r = await cl.post(f"{base}/sendMessage", data={"chat_id": chat, "text": text[:4096]})
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(str(d.get("description") or getattr(r, "status_code", "")))


async def send_slack(cl, channel: str, text: str, path: Path | None) -> None:
    hdr = {"Authorization": f"Bearer {SLACK_BOT_TOKEN}"}

    def ok(d: dict) -> dict:   # Slack 的錯在 body 不在 status code：HTTP 200 + ok=false 是常態
        if not d.get("ok"):
            raise RuntimeError(str(d.get("error") or "slack 回 ok=false"))
        return d
    if path is None:
        ok((await cl.post("https://slack.com/api/chat.postMessage", headers=hdr,
                          json={"channel": channel, "text": text})).json())
        return
    data = path.read_bytes()   # 新版上傳三步：要網址 → 傳 bytes → 收尾掛進頻道（files.upload 已停用）
    up = ok((await cl.post("https://slack.com/api/files.getUploadURLExternal", headers=hdr,
                           data={"filename": path.name, "length": str(len(data))})).json())
    (await cl.post(up["upload_url"], content=data)).raise_for_status()
    ok((await cl.post("https://slack.com/api/files.completeUploadExternal", headers=hdr,
                      json={"files": [{"id": up["file_id"], "title": path.name}],
                            "channel_id": channel, "initial_comment": text})).json())


async def deliver_job(aid: str, job: dict, label: str, started: float) -> None:
    """班表任務收工 → 交付。每個目標各自留痕：送到了才說送到，沒送到就寫為什麼。"""
    spec = job.get("deliver")
    if not spec:
        return
    targets = parse_targets(spec.get("to") if isinstance(spec, dict) and spec.get("to") else DELIVER_TO)
    if not targets:
        log_ev(aid, "📤 班表任務有 deliver 設定，但沒有任何交付目標（OFFICE_DELIVER_TO 或 job 的 to）——沒送")
        return
    path, why = deliver_path(aid, job, started)
    who = agents[aid].name if aid in agents else aid
    text = (f"🗓 {job.get('name', '')}｜{who}｜{time.strftime('%Y-%m-%d', time.localtime(started))}｜"
            f"{'完成' if label == 'ok' else '中斷'}")
    if path is None and why:
        text += f"\n⚠ {why}"
    delivered = False
    async with httpx.AsyncClient(timeout=30) as cl:
        for plat, ident in targets:
            token = TELEGRAM_BOT_TOKEN if plat == "telegram" else SLACK_BOT_TOKEN
            if not token:
                log_ev(aid, f"⚠ 送 {plat}:{ident} 失敗：沒設 {'TELEGRAM_BOT_TOKEN' if plat == 'telegram' else 'SLACK_BOT_TOKEN'}")
                continue
            try:
                await (send_telegram if plat == "telegram" else send_slack)(cl, ident, text, path)
            except Exception as e:  # HTTP／API／檔案都可能出錯，任何一種都不能寫成「已送」
                log_ev(aid, f"⚠ 送 {plat}:{ident} 失敗：{str(e)[:120]}")
                audit("delivery.failed", aid, target=f"{plat}:{ident}", file=path.name if path else "", error=str(e)[:200], job=job.get("name"))
                continue
            log_ev(aid, f"📤 {'報表 ' + path.name if path else '收工訊息'}已送到 {plat}:{ident}" + (f"（{why}）" if why else ""))
            audit("delivery.sent", aid, target=f"{plat}:{ident}", file=path.name if path else "", note=why, job=job.get("name"))
            delivered = True
    if delivered:   # 真的送到了才演：送不到還舉起來，就是在說謊
        await show_delivered(aid)


async def show_delivered(aid: str) -> None:
    """報表送出去的那一下：在座位上舉起，頭上掛金色信封幾秒後自己下來。"""
    delivered_at[aid] = time.monotonic()
    await sync_emote(aid)
    await pose(aid, oneshot_of(aid, "lift"))

    async def later() -> None:
        await asyncio.sleep(MAIL_HOLD + 0.1)
        await sync_emote(aid)
    asyncio.create_task(later())


SCHEDULE_FILE = TEAM_DIR / "schedule.json"   # 班表是使用者的（牽涉個人偏好）：跟團隊一起放在不進 git 的 team/
sched_last: dict[str, str] = {}   # job name -> 上次觸發的 "YYYY-MM-DD HH"（防同一小時重複；隨 state 持久化）


def load_schedule() -> list[dict]:
    if not SCHEDULE_FILE.exists():
        return []
    try:
        jobs = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
        return jobs if isinstance(jobs, list) else []
    except ValueError as e:
        print(f"⚠ schedule.json 壞了，班表停用：{e}")
        return []


WEEKDAYS = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]


def schedule_of(aid: str, jobs: list[dict] | None = None) -> list[dict]:
    """這位員工的班表摘要，給檔案卡與名冊看。畫面不另存一份：讀 schedule.json 與防重戳記就是全部事實。"""
    out = []
    for j in (load_schedule() if jobs is None else jobs):
        if str(j.get("agent", "")) != aid or not isinstance(j.get("hour"), int):
            continue
        wd = j.get("weekday")
        when = (WEEKDAYS[wd] if isinstance(wd, int) and 0 <= wd <= 6 else "每天") + f" {j['hour']:02d}:{int(j.get('minute') or 0):02d}"
        d = j.get("deliver") if isinstance(j.get("deliver"), dict) else {}
        out.append({"name": str(j.get("name", "")), "when": when, "engine": str(j.get("engine") or ""),
                    "deliver": str(d.get("file") or ""), "last": sched_last.get(str(j.get("name", "")), "")})
    return out


def report_today(aid: str, job: dict, day: str) -> Path | None:
    """今天那份報表已經在了嗎（deliver.file 帶 {date}）。沒有 deliver.file 的班表看不出來——回 None、不猜。"""
    spec = job.get("deliver") if isinstance(job.get("deliver"), dict) else {}
    pat = str(spec.get("file") or "")
    base = job_workdir(aid, job) if pat and "{date}" in pat else None
    if base is None:
        return None
    p = base / pat.replace("{date}", day)
    return p if p.is_file() else None


def job_dates(day: str) -> str:
    """班表任務開頭的日期行。以前叫員工自己用 Bash 跑 date——但班表是無人值守，Bash 要審批就一律被拒（稽核 #2
    關掉自動放行之後），日期由橋算好寫進任務文，員工照用就好。"""
    d = date.fromisoformat(day)
    week = [(d - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    return (f"【日期】今天 {day}，昨天 {week[-2]}；含今天在內的過去 7 天：{'、'.join(week)}。"
            "（橋填的，照用；不要自己推算，也不要用 Bash 跑 date。）\n\n")


TIMEOUT_MIN_RANGE = (5, 180)   # 班表 timeout_min 能設的範圍（分鐘）


def job_timeout_s(timeout_min) -> float:
    """班表這條的時間上限（秒）。沒設、不是整數、超出範圍＝0（用 OFFICE_CLI_TIMEOUT，預設 30 分）。
    2026-11-08：小安、小美的每日班表兩週內一半被 30 分鐘砍掉——成功的那幾次也跑到 24～29.8 分。"""
    lo, hi = TIMEOUT_MIN_RANGE
    ok = isinstance(timeout_min, int) and not isinstance(timeout_min, bool) and lo <= timeout_min <= hi
    return float(timeout_min) * 60 if ok else 0.0


async def fire_job(job: dict, stamp: str, how: str = "由班表觸發，不是老闆派的") -> dict:
    """派一張班表任務——到點與老闆手動補跑都走這裡，守門只寫一次：
    今天那份報表已經在了就不重跑（橋在 9:00 不在、10:00 補跑、隔天 9:00 又到點，都靠這條）。

    人在忙就【跳過這一輪】而不是排隊——班表任務是例行巡邏，錯過一輪下次照排；
    排隊反而會在他收工的瞬間搶走老闆正要派的活。跳過有留痕，不是靜默消失。
    """
    global _dirty
    name, aid = str(job.get("name", "")), str(job.get("agent", ""))
    sched_last[name] = stamp
    _dirty = True
    if (p := report_today(aid, job, stamp[:10])) is not None:
        log_ev(aid, f"🗓 班表任務「{name}」今天那份已經在了（{p.name}），不重跑")
        return {"ok": False, "skipped": True, "error": f"今天已有 {p.name}，不重跑"}
    if aid in busy or aid in starting:
        log_ev(aid, f"🗓 班表任務「{name}」到點，但人在忙——這輪跳過，下次照排")
        return {"ok": False, "error": "人在忙，這輪跳過"}
    # engine 是【這件例行事】的屬性（省錢的走 CLI、要審批的走 cogito），不是這位員工的；
    # 所以帶 scheduled 標記，dispatch 才不會把它記成「外殼最後選的引擎」。
    r = await office_dispatch({"agent": aid, "text": job_dates(stamp[:10]) + job["text"], "repo": job.get("repo"),
                               "engine": job.get("engine"), "scheduled": True, "timeout_min": job.get("timeout_min")})
    if r.get("ok"):
        # 這一刻新卡還沒開，直接 log_ev 會掛在上一張卡的尾巴（實測：卡 237 尾巴多了一行 239 的開跑）。
        # 寄放著，等 start 開出任務卡再掛——跟老闆派工那行同一個機制。
        limit = job_timeout_s(job.get("timeout_min"))
        pending_note[aid] = f"🗓 班表任務「{name}」開跑（{how}）" + (f"，時間上限 {int(limit // 60)} 分" if limit else "")
        sched_running[aid] = {"job": job, "started": time.time()}   # 收工時據此交付（見 deliver_job）
    else:
        log_ev(aid, f"🗓 班表任務「{name}」派不出去：{r.get('error')}")   # 沒有卡會開，只能掛現在這張
    return r


def _job_ok(job: dict) -> bool:
    return bool(str(job.get("name", ""))) and str(job.get("agent", "")) in agents \
        and bool(str(job.get("text", "")).strip()) and isinstance(job.get("hour"), int)


async def run_due_jobs(now: time.struct_time) -> None:
    """weekday（0=週一；省略＝每天）＋hour 命中（minute 省略＝整點；有就等到那一分之後）、這一小時還沒跑過 → 派工。
    job 可帶 engine（cli／cogito）、timeout_min（這條的時間上限，5–180 分；省略＝OFFICE_CLI_TIMEOUT，預設 30 分；
    只管 cli／Codex，cogito 有自己的上限）。同一個人兩張班表要錯開：人在忙的那一輪會被跳過，不排隊。"""
    stamp = time.strftime("%Y-%m-%d %H", now)
    for job in load_schedule():
        if not _job_ok(job) or job.get("weekday") not in (None, now.tm_wday) or job["hour"] != now.tm_hour:
            continue
        if now.tm_min < int(job.get("minute") or 0):   # 同一小時內錯開：09:30 就等到 :30 那一分鐘之後才點（一小時仍只點一次）
            continue
        if sched_last.get(str(job["name"])) == stamp:
            continue
        await fire_job(job, stamp)


def unfinished_today(aid: str, day: str) -> str:
    """帳本裡這個人今天最後一次任務怎麼收的：被老闆中止 → "stopped"；收工但 label 不是 ok（CLI 被砍、橋關閉、出錯）→ "error"；
    正常收工或還在跑 → ""。班表任務「有沒有跑完」只看帳本，不另外記一份狀態。"""
    last = ""
    for e in reversed(audit_recent(aid, 60)):   # audit_recent 最新在前，反過來就是時間序
        if str(e.get("at", ""))[:10] != day or e.get("kind") not in ("task.start", "task.stopped", "task.done"):
            continue
        last = ("stopped" if e["kind"] == "task.stopped" or e.get("label") == "stopped"
                else "" if e["kind"] == "task.start" or e.get("label") == "ok" else "error")
    return last


def job_due_day(job: dict, now: time.struct_time) -> str:
    """這條班表最近一次【該跑】的日期（YYYY-MM-DD）；還沒到點就回空字串。

    每天的班表：今天到點之後就是今天。指定 weekday 的：今天是那天且到點＝今天，否則回【上一次】那個星期幾——
    週報漏跑一天就再也補不回來（實際回報：9/20 週日 11:00 電腦關著，9/21 收件匣什麼都沒有，那份週報等於憑空消失）。
    只回頭找最近一次：再往前就跨過下一次該跑的時間了，那時候補的是上上週，不如等下一輪。"""
    passed = now.tm_hour * 60 + now.tm_min >= job["hour"] * 60 + int(job.get("minute") or 0)
    wd = job.get("weekday")
    if wd is None:
        return time.strftime("%Y-%m-%d", now) if passed else ""
    if not isinstance(wd, int) or not 0 <= wd <= 6:
        return ""
    back = (now.tm_wday - wd) % 7
    if back == 0 and not passed:
        return ""      # 今天就是那天、還沒到點：等它自己跑
    return time.strftime("%Y-%m-%d", time.localtime(time.mktime(now) - back * 86400))


def missed_jobs(now: time.struct_time) -> list[dict]:
    """該跑、時間已過、卻沒有產出的班表（沒戳記、也沒那天的報表）——橋在 9:00 沒開著的那個早上。
    每一筆帶 day＝它該跑的那一天，收件匣才講得出是今天的還是週日那份。"""
    out = []
    for job in load_schedule():
        if not _job_ok(job):
            continue
        day = job_due_day(job, now)
        if not day:
            continue
        name, aid = str(job["name"]), str(job["agent"])
        running = sched_running.get(aid, {}).get("job", {}).get("name") == name   # 正在跑的那條不算漏
        ran = sched_last.get(name, "")[:10]        # 最後一次到點或補跑的日期
        # 報表可能落在該跑的那天，也可能落在事後補跑的那天（補跑寫的是補跑當天的日期）。
        # 補跑那天只在【不早於該跑的那天】時才算——每天的班表上次跑是昨天，昨天那份報表在，
        # 不代表今天跑過（實際回報：9/22 9:00 電腦關著，收件匣一條漏跑都沒有，就是被昨天的報表蓋掉了）。
        if running or any(report_today(aid, job, d) is not None for d in {day, ran} if d and d >= day):
            continue
        # 跑過了（當天到點或事後補跑）卻沒有產出：看帳本那天最後一次是怎麼收的——被老闆中止、或收工時不是 ok
        # （CLI 被砍、橋重啟把它斷掉、出錯）都算「沒跑完」，要再給一顆補跑（實際回報：中止後找不到地方重跑；老徐重跑到一半橋重啟也一樣）。
        if ran >= day:
            if why := unfinished_today(aid, ran):
                out.append({**job, "why": why, "day": day})
        else:
            out.append({**job, "day": day})
    return out


# ── 班表效率量表：同一條班表每次花多久、花多少、被砍幾次 ─────────────────────────────
# 學到的東西（記憶、技能）有沒有讓事情變好，要先量得到（2026-11-10：小安的日報兩週從 26 分漲到 30 分，
# 一半被 30 分鐘砍掉——沒有量表時沒人看得到這條線）。資料全在稽核帳本，不另存一份。
_stats_cache: dict = {"key": None, "runs": []}


def schedule_runs() -> list[dict]:
    """帳本裡每一次班表執行：{job, agent, day, at, min, result（ok／timeout／error）, usd}。
    班表名：開工那筆有記 job 就用它（2026-11-10 起）；更早的從收工後那筆交付紀錄的 job 補（所有班表都有 deliver）。"""
    path = audit_path()
    try:
        st = path.stat()
    except OSError:
        return []
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _stats_cache["key"] == key:
        return _stats_cache["runs"]
    starts: dict[tuple, dict] = {}
    runs: list[dict] = []
    open_runs: dict[str, dict] = {}   # agent -> 剛收工、還在等交付紀錄補班表名的那一筆
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        k, aid = d.get("kind"), str(d.get("agent") or "")
        if k == "task.start" and str(d.get("scheduled")) == "True":
            starts[(aid, str(d.get("card")))] = d
        elif k == "task.done" and (s0 := starts.pop((aid, str(d.get("card"))), None)):
            try:
                t0 = time.mktime(time.strptime(s0["at"][:19], "%Y-%m-%dT%H:%M:%S"))
                t1 = time.mktime(time.strptime(d["at"][:19], "%Y-%m-%dT%H:%M:%S"))
            except (KeyError, ValueError):
                continue
            detail = str(d.get("detail") or "")
            result = "ok" if d.get("label") == "ok" else "timeout" if "秒未收工" in detail else "error"
            try:
                usd = float(d.get("api_equiv") or 0)
            except ValueError:
                usd = 0.0
            r = {"job": str(s0.get("job") or ""), "agent": aid, "day": s0["at"][:10], "at": s0["at"][11:16],
                 "min": round((t1 - t0) / 60, 1), "result": result, "usd": round(usd, 2), "_t1": t1}
            runs.append(r)
            if not r["job"]:
                open_runs[aid] = r
        elif k == "delivery.sent" and (r := open_runs.get(aid)) and d.get("job"):
            try:
                t = time.mktime(time.strptime(d["at"][:19], "%Y-%m-%dT%H:%M:%S"))
            except (KeyError, ValueError):
                continue
            if 0 <= t - r["_t1"] <= 120:   # 收工後兩分鐘內的交付才算同一次
                r["job"] = str(d["job"])
                open_runs.pop(aid, None)
    for r in runs:
        r.pop("_t1", None)
    _stats_cache.update(key=key, runs=runs)
    return runs


def _median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    return None if not xs else (xs[len(xs) // 2] if len(xs) % 2 else round((xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2, 1))


# ── 等你多久：員工停下來等老闆審批的時間 ─────────────────────────────────────
# 2026-11-14 對照 Habblaud 的「My day」（agent 等你多久、最久的一次）：審批是這間辦公室最主要的摩擦，
# 「以後都准」、守則改寫有沒有讓等待變少，要量得到。資料全在稽核帳本（approval.asked → approved／rejected／timeout）。
_wait_cache: dict = {"key": None, "rows": []}
APPROVAL_DONE = {"approval.approved": "approved", "approval.rejected": "rejected", "approval.timeout": "timeout"}


def approval_key(tool: str, params: str) -> str:
    """把一次審批歸成「哪一種」：Bash 看指令（git 看到子指令）、WebFetch 看網域、其他看工具名。"""
    try:
        ti = json.loads(params) if params else {}
    except ValueError:   # 帳上的參數截在 300 字：太長的 JSON 讀不回來，就從字面抓
        ti = {k: m.group(1) for k in ("command", "url") if (m := re.search(rf'"{k}":\s*"([^"]{{1,200}})', params or ""))}
    if tool == "Bash" and isinstance(ti, dict):
        w = str(ti.get("command") or "").split()
        if w and w[0] == "cd" and "&&" in w:   # cd 某處 && 真正的指令
            w = w[w.index("&&") + 1:]
        while w and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", w[0]):   # 前面帶的環境變數不是指令
            w = w[1:]
        return "Bash: " + " ".join(w[:2] if w[:1] == ["git"] else w[:1]) if w else "Bash"
    if tool == "WebFetch" and isinstance(ti, dict):
        return f"WebFetch: {urlsplit(str(ti.get('url') or '')).hostname or '?'}"
    return tool or "?"


def approval_waits() -> list[dict]:
    """帳本裡每一次審批等了多久：{agent, day, at, key, wait_s, outcome, permit}。同一個人的審批照先後配對；
    收工時還沒處理掉的（行程沒了、被中止）算 abandoned，不計等待——那不是在等老闆。"""
    path = audit_path()
    try:
        st = path.stat()
    except OSError:
        return []
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _wait_cache["key"] == key:
        return _wait_cache["rows"]
    queue: dict[str, list[dict]] = {}
    rows: list[dict] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        k, aid = d.get("kind"), str(d.get("agent") or "")
        try:
            t = time.mktime(time.strptime(str(d.get("at"))[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            continue
        if k == "approval.asked":
            tool, params = str(d.get("tool") or ""), str(d.get("params") or "")
            try:
                ti = json.loads(params)
            except ValueError:
                ti = None
            queue.setdefault(aid, []).append({"agent": aid, "day": str(d["at"])[:10], "at": str(d["at"])[11:16], "_t": t,
                                              "key": approval_key(tool, params), "permit": permit_rule(tool, ti) if ti is not None else None})
        elif k in APPROVAL_DONE and queue.get(aid):
            r = queue[aid].pop(0)
            r["wait_s"], r["outcome"] = round(t - r.pop("_t")), APPROVAL_DONE[k]
            rows.append(r)
        elif k == "task.done":
            queue.pop(aid, None)
    _wait_cache.update(key=key, rows=rows)
    return rows


@app.get("/office/approvals/stats")
def office_approval_stats(days: int = 7):
    """最近 days 天員工等老闆審批：總共幾次、等了多久、最久那次；依員工、依審批種類（附可不可以「以後都准」）、依天。"""
    days = max(1, min(int(days), 90))
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    rows = [r for r in approval_waits() if r["day"] >= since]
    who = lambda a: agents[a].name if a in agents else a

    def group(field: str) -> list[dict]:
        g: dict[str, dict] = {}
        for r in rows:
            x = g.setdefault(r[field], {field: r[field], "n": 0, "wait_s": 0, "timeout": 0, "permit": r.get("permit")})
            x["n"] += 1
            x["wait_s"] += r["wait_s"]
            x["timeout"] += r["outcome"] == "timeout"
        return sorted(g.values(), key=lambda x: -x["wait_s"])
    by_agent = group("agent")
    for x in by_agent:
        x["who"] = who(x["agent"])
        x.pop("permit", None)
    longest = max(rows, key=lambda r: r["wait_s"], default=None)
    return {"ok": True, "days": days, "n": len(rows), "wait_s": sum(r["wait_s"] for r in rows),
            "median_s": _median([r["wait_s"] for r in rows]),
            "outcomes": {o: sum(r["outcome"] == o for r in rows) for o in APPROVAL_DONE.values()},
            "longest": {**longest, "who": who(longest["agent"])} if longest else None,
            "by_agent": by_agent, "by_key": group("key")[:12], "by_day": sorted(group("day"), key=lambda x: x["day"])}


@app.get("/office/schedule/stats")
def office_schedule_stats(days: int = 14):
    """每條班表最近 days 天：每次的耗時／結果／花費，加中位數與趨勢（後半段中位耗時 − 前半段）。"""
    days = max(1, min(int(days), 90))
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    jobs = {str(j.get("name")): j for j in load_schedule() if isinstance(j, dict)}
    by: dict[str, list[dict]] = {}
    for r in schedule_runs():
        if r["day"] >= since:
            by.setdefault(r["job"] or "（認不出是哪條班表）", []).append(r)
    out = []
    for name, rs in by.items():
        ok = [r for r in rs if r["result"] == "ok"]
        half = len(ok) // 2
        trend = (round(_median([r["min"] for r in ok[half:]]) - _median([r["min"] for r in ok[:half]]), 1)
                 if half >= 2 else None)   # 成功的至少四次才算得出趨勢
        j = jobs.get(name) or {}
        aid = str(j.get("agent") or rs[-1]["agent"])
        out.append({"name": name, "agent": aid, "who": agents[aid].name if aid in agents else aid,
                    "limit_min": int(job_timeout_s(j.get("timeout_min")) // 60) or int(CLI_TIMEOUT // 60),
                    "runs": rs, "n": len(rs), "ok": len(ok), "timeout": sum(r["result"] == "timeout" for r in rs),
                    "error": sum(r["result"] == "error" for r in rs),
                    "median_min": _median([r["min"] for r in ok]), "median_usd": _median([r["usd"] for r in ok]),
                    "trend_min": trend})
    out.sort(key=lambda x: (-(x["timeout"] + x["error"]), x["name"]))   # 常出事的排前面
    return {"ok": True, "days": days, "jobs": out}


@app.post("/office/schedule/run")
async def schedule_run(d: dict):
    """老闆手動補跑：帶 name 跑那一條，不帶＝今天到點卻沒跑的全部。今天已有報表的不重跑（fire_job 守門）。"""
    now = time.localtime()
    if name := str(d.get("name") or ""):
        jobs = [j for j in load_schedule() if str(j.get("name", "")) == name and _job_ok(j)]
        if not jobs:
            return {"ok": False, "error": f"沒有「{name}」這條班表"}
    else:
        jobs = missed_jobs(now)
    results = [{"name": str(j["name"]), **await fire_job(j, time.strftime("%Y-%m-%d %H", now), "老闆手動補跑")} for j in jobs]
    return {"ok": True, "results": results}


async def schedule_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await run_due_jobs(time.localtime())
        except Exception as e:  # 班表壞了不能拖垮橋——記一筆，下一分鐘再試
            print(f"⚠ 班表迴圈出錯：{e}")


@app.post("/cmd")
async def cmd(c: dict):
    if not await send_cmd(c):
        return {"ok": False, "error": "Unity 未連線"}
    return {"ok": True, "sent": c}


@app.get("/events")
def get_events():
    return events[-20:]


@app.get("/agents")
def get_agents():
    jobs = load_schedule()   # 一次讀，七個人共用；名冊上要看得出誰是有例行工作的人
    return {
        aid: {"name": a.name, "role": a.persona.get("role", "員工"),
              "scheduled": len(schedule_of(aid, jobs)),
              "team": a.persona.get("team", "未分組"),
              "location": a.location, "busy": aid in busy,
              "running": running_engine(aid),   # 正在跑這件事的引擎（工作中的按鈕看它能不能插話／審批）
              "approval": aid in pending_approval,   # 等你決定的人要在名冊上一眼看得到
              # 名冊也要看得到頭上那些徽章。理由不只是方便：
              #   ① 看板【沒有身體】，它那份（實測 33 條待審提案，佔全部六成）在 3D 畫面上
              #      根本掛不出來——emote() 對 KANBAN 直接 return；
              #   ② 沒建 WebGL 時整個 3D 是空的，但 README 說好名冊照常運作。
              # 來源跟徽章同一個 want_emote()，不另外發明一套判斷。
              "badge": want_emote(aid),
              # memo 另外給【數字】而不是只給 badge：頭上一次只掛得下一件事（有優先序），
              # 名冊有位子並排——「他在等審批」跟「他還有 6 條提案沒人收」可以同時為真。
              "memo": memo_pending.get(aid, 0),
              "npc": aid != KANBAN,   # False＝這張卡沒有身體（看板），前端不畫走位/位置
            "model": a.model,      # 設定值（空＝跟 cogito 啟動預設）；實際跑的那個看卡片
              "memory": a.memory_texts[-12:]}
        for aid, a in agents.items()
    }


@app.get("/office/life")
def office_life(agent: str = ""):
    """生活模擬的現況：每個人今天的行程（標出正在做哪一段）、人際關係、心得、最近記得的事，加上最近的閒聊與今天的花費。"""
    life_budget_left()   # 跨日歸零

    def one(a: Agent) -> dict:
        cur, t, steps = life_step(a), float(a.plan.get("at") or 0.0), []
        for i, st in enumerate(a.plan.get("steps") or []):
            steps.append({**st, "at": time.strftime("%H:%M", time.localtime(t)), "now": bool(cur and cur[0] == i)})
            t += st["minutes"] * 60
        rel = sorted(({"id": oid, "name": agents[oid].name, **r} for oid, r in a.relations.items() if oid in agents),
                     key=lambda r: -r["score"])
        return {"plan": steps, "planned_by": "model" if a.plan.get("llm") else "rules", "rel": rel,
                "insights": [m["text"] for m in a.memory if m.get("kind") == "reflect"][-3:][::-1],
                "recent": [m["text"] for m in a.memory if m["imp"] >= 3][-8:][::-1],
                "chatting": a.id in life_chatting}
    name = lambda x: agents[x].name if x in agents else x
    return {"ok": True, "mode": "projection" if PROJECTION else "life", "on": life_on(), "model": LIFE_MODEL,
            "engine": life_engine(), "spend": round(life_spend["usd"], 4), "budget": LIFE_BUDGET,
            "hours": LIFE_HOURS, "off_hours": not life_hours_ok(),
            "paused": time.monotonic() < life_pause["until"],
            "agents": {aid: one(a) for aid, a in npcs().items() if not agent or aid == agent},
            "chats": [{**c, "a_name": name(c["a"]), "b_name": name(c["b"])} for c in reversed(life_log)
                      if not agent or agent in (c["a"], c["b"])][:10]}


# ── 持久化：任務卡/黏性指派/審批卡落地 JSON——橋重啟不失憶（cogito 的 session 本來就落地，
# 這邊補齊對稱）。notify() 兼作 dirty 標記，存檔器每 2 秒批次寫（原子寫入：tmp + rename）。
STATE_FILE = Path(os.environ.get("OFFICE_STATE") or Path(__file__).parent / "office_state.json")

# ── 人設落地：把 personas/<id>.md 同步進各頻道的工作目錄，同一份內容寫兩個檔名。
# cogito 的 PromptComposer 讀 AGENTS.md；Claude Code 讀 CLAUDE.md（含 cwd 的上層目錄，所以綁 repo
# 在 worktree 裡跑也吃得到）、【不讀 AGENTS.md】——2026-09-07 探針實測：同目錄放兩份，CLI 逐字列出
# CLAUDE.md、對 AGENTS.md 回「無」；老徐工作區直接問「你是誰」答「沒有這類資訊」。先前只寫 AGENTS.md，
# 於是走 CLI 的員工歷來都是無人設狀態，只是沒人問過他們。這一步讓角色設定【真的影響 agent 行為】，
# 而不只是名冊上的一張名片。沒設工作目錄根就整個不啟用，預設關閉。
#
# 兩個根分開（2026-12-10）：員工的工作目錄屬於辦公室（OFFICE_WORKSPACES，cogito 那邊設同一處的
# COGITO_OFFICE_CHANNELS）；cogito 自己的共享根（.claw/agents、config.json、.sessions、AGENTS.md）
# 留在 cogito（COGITO_WORKSPACE）。舊設定只有 COGITO_CHANNELS（員工住在 cogito/workspace/channels）：
# 兩個都由它推，行為不變。
def _env_dir(key: str) -> Path | None:
    v = os.environ.get(key, "").strip()
    return Path(v).expanduser() if v else None


_COGITO_CHANNELS = _env_dir("COGITO_CHANNELS")
CHANNELS_DIR = _env_dir("OFFICE_WORKSPACES") or _COGITO_CHANNELS
COGITO_WS = _env_dir("COGITO_WORKSPACE") or (_COGITO_CHANNELS.parent if _COGITO_CHANNELS else None)
SOUL_MARK = "<!-- office-persona:"   # 我們產生的檔案的第一行；手寫的沒有它
SOUL_FILES = ("AGENTS.md", "CLAUDE.md")   # 前者 cogito 讀、後者 Claude Code 讀；內容同源


def agents_dir() -> Path | None:
    """具名 agent 要寫去哪。

    ⚠ 這【不是】各頻道的工作目錄。cogito 的 spawn_subagent 是用 SkillsBaseDir=rootDir 建
    AgentLoader 的（cmd/claw/main.go 的 WireSubagent），也就是【共享根】的 .claw/agents/。
    先前寫進 channels/office_kanban/.claw/agents/，那個目錄從來沒被讀過——於是主持人明明
    被守則要求用人名，卻怎麼點都點不到，只能退回真正存在的 implementer/planner。
    它不是不聽話，是我把檔案放在它看不到的地方。

    COGITO_AGENTS_DIR 可覆蓋；預設在 cogito 的共享根（COGITO_WS）底下。
    """
    if env := os.environ.get("COGITO_AGENTS_DIR"):
        return Path(env).expanduser()
    return COGITO_WS / ".claw" / "agents" if COGITO_WS else None


def persona_text(aid: str, body: str) -> str:
    """人設本文（不含產生標記）：工作區的 AGENTS.md／CLAUDE.md 與 Codex 的 developer_instructions 共用這一份。"""
    p = agents[aid].persona
    head = "\n".join(x for x in [
        f"# 你是{p.get('name', aid)}（{p.get('role', '員工')}）",
        f"\n個性：{p.get('personality', '')}" if p.get("personality") else "",
        f"說話風格：{p.get('style', '')}" if p.get("style") else "",
    ] if x)
    fb = load_prefs()["feedback"].get(aid) or []
    tail = ("\n## 老闆驗收時給過的意見\n\n老闆驗收你的工作時說過這些（舊的在上）。同類的活照這些做；"
            "只針對當時那件事的細節，不用硬套到別的任務。\n\n"
            + "".join(f"- {x.get('at', '')}「{x.get('task', '')}」：{x.get('note', '')}\n" for x in fb)) if fb else ""
    return f"{head}\n\n{body.strip()}\n{tail}"


def soul_doc(aid: str, body: str) -> str:
    return (f"{SOUL_MARK} {aid} 由辦公室的人設（{aid}.md）產生。手改會在橋下次啟動時被覆蓋；\n"
            f"     想自己維護這個檔案，把這兩行標記刪掉即可，橋就不會再動它。 -->\n\n"
            f"{persona_text(aid, body)}")


# 子 agent 的工具集是 opt-in 的：具名 agent 沒宣告 tools 就只拿到唯讀探路者子集
# （read_file + bash，見 cogito 的 defaultSubagentTools）。所以【不宣告＝實作工作永遠派不出去】，
# 主持人只能自己做——板子上的 owner 全成了裝飾，Unity 也不會有人走動（沒有委派就沒有投影）。
#
# 實作型的人給寫入，決策型的維持唯讀：小美收範圍、老徐把關，他們的產出是判斷不是檔案。
# 寫入照樣過審批 middleware，這裡放行的是「能不能被派這種工作」，不是「能不能繞過稽核」。
READONLY_TOOLS = ["read_file", "bash"]                             # 決策型：只讀，產出是判斷
WRITER_TOOLS = ["read_file", "bash", "write_file", "edit_file"]    # 實作型：要動得了檔案
READONLY_ROLES: set[str] = set()   # 只拿唯讀工具的人（決策型）：人設的 readonly: true


def agent_tools(aid: str) -> list[str]:
    return READONLY_TOOLS if aid in READONLY_ROLES else WRITER_TOOLS


def agent_doc(aid: str, body: str) -> str:
    """把人設寫成 cogito 具名 agent 的格式（frontmatter name/description + body 當 system prompt）。
    description 會出現在主持人的工具說明裡——那不是註解，是 prompt：寫得爛，主持人就不知道
    什麼時候該點名這個人。所以取人設的「決策偏好」那句而不是職稱了事。"""
    p = agents[aid].persona
    desc = "；".join(x for x in [p.get("role", ""), p.get("personality", "")] if x)
    return (f"---\nname: {p.get('name', aid)}\ndescription: {desc}\n"
            f"tools: [{', '.join(agent_tools(aid))}]\n---\n"
            f"{SOUL_MARK} {aid} 由辦公室的人設（{aid}.md）產生，刪掉這行即可自行維護。 -->\n\n"
            f"{body.strip()}\n")


def sync_agents() -> int:
    """把六個人設投影成 cogito 的【具名 agent】（.claw/agents/<名字>.md），
    讓主持人能用 spawn_subagent 點名真正的人設，而不是在 task_prompt 裡臨時捏一個。

    寫進【共享根】而不是 kanban 頻道——見 agents_dir() 的說明。原本想「只有協作模式需要
    點名，所以只給 kanban」，但 cogito 的 AgentLoader 是共享的，那個分界在它那邊不存在；
    硬要分的結果就是檔案放在沒人讀的地方。這裡讓步給既有架構，不是設計取捨。
    沿用 SOUL_MARK 保護：沒有標記的檔案是人寫的，不覆蓋。"""
    dst_dir = agents_dir()
    if dst_dir is None:
        return 0
    wrote = 0
    for aid, a in npcs().items():
        src = persona_md(aid)
        if not src.exists():
            continue
        dst = dst_dir / f"{a.name}.md"
        want = agent_doc(aid, persona_body(aid))
        if dst.exists():
            old = dst.read_text(encoding="utf-8")
            if SOUL_MARK not in old:   # ⚠ 保護：手寫的一律不動
                print(f"⚠ {dst} 不是由人設產生的（沒有標記），保留原檔不覆蓋")
                continue
            if old == want:
                continue
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst.write_text(want, encoding="utf-8")
        wrote += 1
    if wrote:
        print(f"具名 agent 同步（{dst_dir}）：寫入 {wrote}")
    return wrote


def sync_soul(aid: str, n: dict[str, int] | None = None) -> None:
    """一個人的 AGENTS.md＋CLAUDE.md。驗收意見一改就重寫這個人的，不必等橋重啟。"""
    n = {"wrote": 0, "same": 0, "skipped": 0} if n is None else n
    if CHANNELS_DIR is None or not persona_md(aid).exists():
        return
    want = soul_doc(aid, persona_body(aid))
    for fname in SOUL_FILES:
        _sync_one(CHANNELS_DIR / f"office_{aid}" / fname, want, n)


def sync_souls() -> dict[str, int]:
    """回傳 {寫入, 無異動, 略過}，兩個檔名合計。略過＝那個檔是人寫的，我們不覆蓋。"""
    n = {"wrote": 0, "same": 0, "skipped": 0}
    for aid in agents:
        sync_soul(aid, n)
    if any(n.values()):
        print(f"人設同步 AGENTS.md＋CLAUDE.md：寫入 {n['wrote']}、已是最新 {n['same']}、略過手寫 {n['skipped']}")
    return n


GUIDE_SRC = PERSONA_DIR / "office.md"   # 全辦公室共用守則的唯一來源
CODEX_GUIDE_SRC = PERSONA_DIR / "codex.md"   # 只給 Codex 的工具對照（走 developer_instructions，見 codex_parity_args）


def guide_doc(body: str) -> str:
    return (f"{SOUL_MARK} office 由 backend/personas/office.md 產生。手改會在橋下次啟動時被覆蓋；\n"
            f"     想自己維護這個檔案，把這兩行標記刪掉即可，橋就不會再動它。 -->\n\n"
            f"# 辦公室共通守則\n\n{body.strip()}\n")


def guide_targets() -> list[Path]:
    """共通守則要放的座位：cogito 讀共享根 workspace 的 AGENTS.md；Claude Code 讀 profile 目錄的 CLAUDE.md
    （CLAUDE_CONFIG_DIR，員工 CLI 用的那個）；Codex 讀員工 CODEX_HOME 的全域 AGENTS.md。沒設的座位就不寫——寫到沒人讀的地方不算同步。
    Codex 那個座位只在 home 合規時寫：指到你本人的 ~/.codex 時，不能把辦公室守則塞進你自己的 Codex。"""
    out: list[Path] = []
    if COGITO_WS is not None:
        out.append(COGITO_WS / "AGENTS.md")
    if cfg := os.environ.get("CLAUDE_CONFIG_DIR"):
        out.append(Path(cfg).expanduser() / "CLAUDE.md")
    if not codex_setup_problem():
        out.append(codex_home() / "AGENTS.md")
    return out


def sync_office_guide() -> dict[str, int]:
    """把共通守則同步到兩個引擎各自的全員座位。回傳 {寫入, 無異動, 略過}；略過＝那個檔是人寫的。
    先前 cogito 根的 AGENTS.md 是 6 月的 demo 指南（「本專案以 Go 撰寫」），每個員工都吃到；CLI 那邊什麼都沒有。"""
    n = {"wrote": 0, "same": 0, "skipped": 0}
    if not GUIDE_SRC.exists():
        return n
    want = guide_doc(GUIDE_SRC.read_text(encoding="utf-8"))
    for dst in guide_targets():
        _sync_one(dst, want, n)
    if any(n.values()):
        print(f"共通守則同步（{len(guide_targets())} 個座位）：寫入 {n['wrote']}、已是最新 {n['same']}、略過手寫 {n['skipped']}")
    return n


def _sync_one(dst: Path, want: str, n: dict[str, int]) -> None:
    if True:
        if dst.exists():
            old = dst.read_text(encoding="utf-8")
            if not old.startswith(SOUL_MARK):   # ⚠ 保護：手寫的一律不動
                n["skipped"] += 1
                print(f"⚠ {dst} 不是由人設產生的（沒有標記），保留原檔不覆蓋")
                return
            if old == want:
                n["same"] += 1
                return
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(want, encoding="utf-8")
        n["wrote"] += 1


def save_state() -> None:
    """寫成功（暫存檔替換完成）才清 _dirty：先清再寫的話，寫失敗那趟的變更會被存檔器與關機流程一起略過，
    要等到下一次狀態變更才再試（codex review 重現過）。"""
    global _dirty
    data = {"history": {a: list(cards) for a, cards in history.items()},
            "conv_npc": conv_npc, "pending_approval": pending_approval,
            "approval_src": approval_src,
            "approval_meta": approval_meta, "approval_at": approval_at, "approval_backlog": approval_backlog,
            "sched_last": sched_last,  # 班表防重：重啟不能讓同一小時的巡邏跑兩次
            "model_sent": model_sent, "cogito_pick": cogito_pick, "cli_pick": cli_pick,
            "cli_effort_pick": cli_effort_pick, "codex_effort_pick": codex_effort_pick,
            "cogito_effort_pick": cogito_effort_pick, "effort_sent": effort_sent,
            "engine_sent": engine_sent,  # 引擎覆蓋也是長期狀態，重啟後畫面不能忘記
            # CLI 回報的能力與模型也要跟著走：它們只在【跑過任務】時才拿得到，
            # 不存的話每次重啟能力面板就空白，得先派一次工才看得到（實際回報）。
            "cli_caps": cli_caps, "cli_model": cli_model,
            "codex_model": codex_model, "codex_threads": codex_threads, "codex_model_sent": codex_model_sent,
            "sub_usage": sub_usage,   # 訂閱用量：重啟後左欄照樣有數字（標明多久以前回報的）
            "memory_seen": memory_seen,   # 記憶檔記過哪些：重啟後不該把舊檔當成新寫的再記一次
            # 生活模擬的心智與今天的花費：重啟不失憶、預算不歸零。還沒交給 Agent 的（畫面外的人）原樣留著
            "life": {**life_saved, **{aid: a.life_state() for aid, a in npcs().items()}}, "life_spend": life_spend}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)
    _dirty = False


def load_state() -> None:
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"⚠ 工作紀錄載入失敗（忽略舊檔）：{e}")
        return
    global _card_seq
    for aid, cards in data.get("history", {}).items():
        history[aid] = deque(cards, maxlen=20)
        if cards:
            last_report[aid] = history[aid][-1]  # 重建「最新卡」指標
            _card_seq = max([_card_seq] + [t.get("id", 0) for t in cards])  # 續號，別撞到舊卡
    for cards in history.values():   # 早於 id 欄位的舊卡沒編號：補號
        for t in cards:
            if not t.get("id"):      # 否則前端整批 data-id="undefined" 互搶同一個 DOM 節點，
                _card_seq += 1       # 事件每輪重覆插入（畫面上就是「一次冒出好幾則」）
                t["id"] = _card_seq
    conv_npc.update(data.get("conv_npc", {}))
    memory_seen.update({k: float(v) for k, v in (data.get("memory_seen") or {}).items()})
    pending_approval.update(data.get("pending_approval", {}))
    approval_src.update(data.get("approval_src", {}))
    approval_meta.update(data.get("approval_meta", {}))
    approval_at.update(data.get("approval_at", {}))
    # 排隊中的卡要帶審批欄位才放得回去：舊版存的（只有文字）重播出來會被當成冒名的訊息
    approval_backlog.update({a: kept for a, q in (data.get("approval_backlog") or {}).items()
                             if (kept := [x for x in q if isinstance(x, dict) and approval_fields(x)])})
    sched_last.update(data.get("sched_last", {}))
    if "cli_pick" in data:
        model_sent.update(data.get("model_sent", {}))
        cogito_pick.update(data.get("cogito_pick", {}))
        cli_pick.update(data.get("cli_pick", {}))
    else:
        # 舊格式（2026-09-17 前）：model_sent 同時當 Claude Code 與 cogito 的選擇。Claude 型號搬給 Claude Code；
        # cogito 那邊當作「不知道現在設成什麼」，第一次派工送一次 reset 收回（見 office_dispatch）。
        cli_pick.update({k: v for k, v in data.get("model_sent", {}).items() if v and is_claude_model(v)})
    engine_sent.update(data.get("engine_sent", {}))
    life_saved.update(data.get("life") or {})     # 名冊還沒載（load_roster 在後面）：先放著，建 Agent 時接回去
    life_spend.update(data.get("life_spend") or {})
    if isinstance(saved := data.get("cli_caps"), dict) and saved.get("tools"):
        cli_caps.update(saved)
    cli_model.update(data.get("cli_model", {}))
    codex_model.update(data.get("codex_model", {}))
    codex_threads.update(data.get("codex_threads", {}))
    sub_usage.update({k: v for k, v in (data.get("sub_usage") or {}).items() if isinstance(v, dict) and v.get("windows")})
    codex_model_sent.update(data.get("codex_model_sent", {}))
    cli_effort_pick.update(data.get("cli_effort_pick", {}))
    codex_effort_pick.update(data.get("codex_effort_pick", {}))
    cogito_effort_pick.update(data.get("cogito_effort_pick", {}))
    effort_sent.update(data.get("effort_sent", {}))
    # 舊 bug 留下的雜項空殼卡：派工那行曾經自己開卡（見 pending_note 的說明），內容只有
    # 那一句「老闆交辦」，而同一句現在掛在真正的任務卡上——留著只是佔位。
    # 條件收得很窄（雜項 + 只有 ≤1 則事件），新版不會再產生這種卡，所以這段等於一次性清理。
    junk = 0
    for aid, cards in history.items():
        keep = [t for t in cards
                if not (t["task"] == "（雜項）" and len(t.get("events", [])) <= 1)]
        junk += len(cards) - len(keep)
        if len(keep) != len(cards):
            history[aid] = deque(keep, maxlen=20)
            last_report[aid] = history[aid][-1] if keep else None
            if last_report[aid] is None:
                last_report.pop(aid, None)
    if junk:
        print(f"清掉 {junk} 張雜項空殼卡（舊版派工留下的）")
    # 孤兒卡：同一個人【最新那張以外】還開著的 working 卡，一定是上一個行程留下的——
    # 委派的映射（sub_active）只活在記憶體裡，重啟後沒有任何東西會再去收它們，永遠轉圈。
    # 最新那張留著不動，下面那段要用它判斷「可能還在跑」。
    orphan = 0
    for aid, cards in history.items():
        for card in list(cards)[:-1]:
            if card["status"] == "working":
                card["status"] = "lost"
                orphan += 1
    if orphan:
        print(f"清掉 {orphan} 張孤兒卡（上個行程沒收完的委派）")
    for aid, card in last_report.items():
        if card["status"] != "working":
            continue
        if card.get("engine") in (ENGINE_CLI, ENGINE_CODEX):
            # CLI／Codex 是橋的子行程：橋重啟時它們一定跟著結束了，不必等五分鐘失聯保險才承認。
            # 標失聯（不是成功、也不是失敗）——做到哪裡不知道，要不要接著做由老闆決定。
            card["status"] = "lost"
            card["end"] = card["end"] or time.strftime("%H:%M")
            card["report"] = card["report"] or "橋重啟時這個行程一起結束了——做到哪裡不確定，可以按「接著做」"
            continue
        # cogito 在橋外面跑，任務可能還在進行：先當在跑，事件續流；死了 watchdog 兜底
        busy.add(aid)
        work_last[aid] = time.monotonic()
    n = sum(len(c) for c in history.values())
    if n:
        print(f"工作紀錄載入：{len(history)} 位員工、{n} 張任務卡")


async def state_saver() -> None:
    while True:
        await asyncio.sleep(2.0)
        if _dirty:
            try:
                save_state()
            except OSError as e:
                print(f"⚠ 工作紀錄存檔失敗：{e}")


@app.on_event("startup")
async def _startup() -> None:
    load_state()
    sync_souls()
    sync_office_guide()   # 共通守則：cogito 根 AGENTS.md ＋ 員工 CLI profile 的 CLAUDE.md
    sync_office_hook()    # 審批線：PermissionRequest hook 掛進員工 CLI profile
    memory_inventory()    # 記憶檔：舊檔各補一筆「首次盤點」，之後的寫入由 hook 與 sweep 記
    sync_agents()   # kanban 頻道的具名 agent（主持人才點得到名）
    # 提案數要在【第一次開名冊之前】就是對的。只靠 sweep（30 秒一輪）的話，剛啟動那段
    # 名冊會說「0 條」——那不是「還沒載入」，是一句錯的話（實際上看板就有 33 條）。
    refresh_proposed()
    # watchdog 脫鉤 Unity：純 Web 派工（不開 Unity）失聯保險也要在
    global watchdog
    if watchdog is None or watchdog.done():
        watchdog = asyncio.create_task(work_watchdog())
    asyncio.create_task(state_saver())
    asyncio.create_task(schedule_loop())   # 班表：例行任務（schedule.json，沒檔就整輪 no-op）


@app.on_event("shutdown")
async def _shutdown() -> None:
    if _dirty:
        save_state()  # Ctrl+C 前最後一趟


load_roster()  # 名冊啟動即載：Web 外殼/派工不等 Unity
print(f"🔑 外殼網址（每個瀏覽器第一次用這個開，之後記得住）："
      f"http://127.0.0.1:{os.environ.get('OFFICE_PORT', '8123')}/shell/#t={OFFICE_TOKEN}")


# ── Web 外殼（§十-5 里程碑）：/shell 是 Pixffice 式佈局頁；/unity 伺服 WebGL build
# （Unity 選單 Tools → Build WebGL 產出）。同源伺服＝零 CORS 設定。


@app.middleware("http")
async def no_store_dev_assets(request, call_next):
    """/unity 與 /shell 一律不給瀏覽器快取。

    StaticFiles 不送 Cache-Control，Chrome 就會用【啟發式快取】（依 Last-Modified 推算
    新鮮期）——iframe 裡的 WebGL.wasm／WebGL.data 因此可能整份不回頭問伺服器就用舊的，
    新舊建置混在一起 → RuntimeError: memory access out of bounds（實測踩過，而且無痕
    模式永遠正常，因為它的快取是空的，最難聯想到快取）。
    這兩個路徑都是【開發中每天重建】的東西，快取省的那點頻寬不值得這種偵錯成本。

    /avatars 用 no-cache 而不是 no-store：差別是「還能存，但每次都要回頭問」。
    新同事上線時人設先落地、頭像後產（兩支腳本），中間那個空窗只要有人載過名冊，
    瀏覽器就把那張 404 記起來——之後怎麼重新整理都是文字頭像，看起來像「這個人沒有臉」。
    no-cache 讓它每次帶 If-Modified-Since 回頭問一次，沒變就回 304（無 body），
    在本機幾乎沒有成本，換掉的是一整類「明明檔案在、畫面就是不更新」的偵錯。
    """
    resp = await call_next(request)
    if request.url.path.startswith(("/unity", "/shell")):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        # 只准同源嵌入（外殼嵌 Unity 是同源）：別的網站用 iframe 疊住外殼、誘導點「核准」行不通（稽核 Low）
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    elif request.url.path.startswith("/avatars"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp
_ROOT = Path(__file__).parent.parent
_WEBGL = _ROOT / "unity" / "Builds" / "WebGL"
if _WEBGL.exists():
    app.mount("/unity", StaticFiles(directory=_WEBGL, html=True), name="unity")
else:
    print("ℹ 尚無 WebGL build（unity/Builds/WebGL）——/shell 中間畫布會提示先去 Unity 建置")
app.mount("/shell", StaticFiles(directory=_ROOT / "web", html=True), name="shell")
# 名冊頭像（LimeZu 衍生物，不進 git）：跑 tools/make_avatars.py 產生；沒有就用文字頭像頂替。
# 看板那張是【原創】像素圖（沒有對應的角色素材，文字頭像「看」又看不出是什麼）：
# tools/make_kanban_avatar.py。輸出跟著這個目錄一起被 ignore，進 git 的是那支腳本。
_AVATARS = Path(__file__).parent / "avatars"
if _AVATARS.exists():
    app.mount("/avatars", StaticFiles(directory=_AVATARS), name="avatars")
else:
    print("ℹ 尚無名冊頭像——跑 python3 tools/make_avatars.py 產生（外殼先用文字頭像）")
