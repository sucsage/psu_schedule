from __future__ import annotations
from fastapi import FastAPI, UploadFile, File, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import List, Tuple, Dict, Optional
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
import csv, json, re, uuid, os

app = FastAPI(title="Teaching Calendar API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

DATA_DIR = os.environ.get("DATA_DIR", ".")
SCHEDULE_CSV = os.path.join(DATA_DIR, "schedule.csv")
TASKS_JSON = os.path.join(DATA_DIR, "tasks.json")

DAYS_EN = ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"]
DAY_IDX = {d:i for i,d in enumerate(DAYS_EN)}  # Mon=0
WEEKS = 15

TIME_RE = re.compile(
    r"\s*(\d{1,2}):(\d{2})\s*([AP]\.?M\.?)\s*-\s*(\d{1,2}):(\d{2})\s*([AP]\.?M\.?)\s*",
    re.IGNORECASE
)

def ampm_to_24(h:int, m:int, ap:str)->Tuple[int,int]:
    ap = ap.upper().replace(".","")
    if ap == "AM":
        if h == 12: h = 0
    else:
        if h != 12: h += 12
    return h, m

def parse_timerange(s:str)->Tuple[int,int]:
    m = TIME_RE.match(s or "")
    if not m:
        raise HTTPException(400, f"Invalid time range: {s!r}. Example: '9:00 A.M. - 11:50 A.M.'")
    h1,mi1,ap1,h2,mi2,ap2 = m.groups()
    h1, mi1 = int(h1), int(mi1)
    h2, mi2 = int(h2), int(mi2)
    h1, mi1 = ampm_to_24(h1, mi1, ap1)
    h2, mi2 = ampm_to_24(h2, mi2, ap2)
    start = h1*60+mi1
    end   = h2*60+mi2
    if end <= start:
        raise HTTPException(400, f"Invalid time range (end<=start): {s!r}")
    return start, end

def fmt_time_minutes(m:int)->str:
    h, mi = divmod(m, 60)
    suf = "A.M." if h<12 else "P.M."
    h12 = h if 1<=h<=12 else (12 if h%12==0 else h%12)
    return f"{h12}:{mi:02d} {suf}"

# --------- Models ---------
class CourseItem(BaseModel):
    course: str = Field(..., alias="Course")
    section: str = Field("", alias="Section")
    credit: str = Field("", alias="Credit")
    name: str = Field(..., alias="Course Name")
    day: str = Field(..., alias="Day")   # Mon..Fri
    time: str = Field(..., alias="Time") # "9:00 A.M. - 11:50 A.M."
    room: str = Field("", alias="Room")

class SessionOut(BaseModel):
    day: str
    start: str
    end: str
    course: str
    name: str
    room: str

class TaskIn(BaseModel):
    title: str
    due: str  # "YYYY-MM-DD HH:MM" or "YYYY-MM-DDTHH:MM"
    course: Optional[str] = ""
    note: Optional[str] = ""

class TaskOut(BaseModel):
    id: str
    title: str
    due_iso: str
    course: str = ""
    note: str = ""
    done: bool = False

# --------- Storage helpers ---------
def read_schedule() -> List[CourseItem]:
    if not os.path.exists(SCHEDULE_CSV):
        return []
    with open(SCHEDULE_CSV, "r", encoding="utf-8-sig") as f:
        r = csv.DictReader(f)
        need = ["Course","Section","Credit","Course Name","Day","Time","Room"]
        if not r.fieldnames or any(c not in r.fieldnames for c in need):
            raise HTTPException(400, f"schedule.csv missing headers. Need: {need}")
        rows = []
        for row in r:
            if not row.get("Course") or not row.get("Day") or not row.get("Time"):
                continue
            rows.append(CourseItem.model_validate(row))
    # dedupe exact rows
    uniq = []
    seen = set()
    for it in rows:
        key = (it.course, it.section, it.credit, it.name, it.day, it.time, it.room)
        if key in seen: continue
        seen.add(key); uniq.append(it)
    return uniq

def write_schedule_from_upload(raw: str):
    # Just save bytes as-is; validation happens on read
    with open(SCHEDULE_CSV, "w", encoding="utf-8") as f:
        f.write(raw)

def read_tasks() -> List[TaskOut]:
    if not os.path.exists(TASKS_JSON):
        return []
    with open(TASKS_JSON, "r", encoding="utf-8") as f:
        data = json.load(f)
        return [TaskOut(**x) for x in data]

def write_tasks(tasks: List[TaskOut]):
    with open(TASKS_JSON, "w", encoding="utf-8") as f:
        json.dump([t.model_dump() for t in tasks], f, ensure_ascii=False, indent=2)

def now_tz(tz: str) -> datetime:
    return datetime.now(ZoneInfo(tz))

def parse_due_local(due: str, tz: str) -> datetime:
    s = due.strip().replace("T", " ")
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M")
    except Exception:
        raise HTTPException(400, "due must be 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DDTHH:MM'")
    return dt.replace(tzinfo=ZoneInfo(tz))

# --------- Schedule logic (round-robin conflict fix) ---------
class RowInternal:
    def __init__(self, it: CourseItem):
        self.course = it.course
        self.section = it.section
        self.credit = it.credit
        self.name = it.name
        self.day = it.day
        self.room = it.room
        self.start, self.end = parse_timerange(it.time)

def overlap(a: RowInternal, b: RowInternal) -> bool:
    return a.day == b.day and not (a.end <= b.start or b.end <= a.start)

def conflict_groups(rows: List[RowInternal]) -> List[List[RowInternal]]:
    # group by day, then connected components by overlap
    by_day: Dict[str, List[RowInternal]] = {}
    for r in rows: by_day.setdefault(r.day, []).append(r)
    groups: List[List[RowInternal]] = []
    for day, lst in by_day.items():
        lst.sort(key=lambda x: (x.start, x.end, x.course, x.name))
        n = len(lst)
        adj = [set() for _ in range(n)]
        for i in range(n):
            for j in range(i+1, n):
                if overlap(lst[i], lst[j]):
                    adj[i].add(j); adj[j].add(i)
        seen = [False]*n
        for i in range(n):
            if seen[i]: continue
            stack = [i]; comp=[]
            seen[i]=True
            while stack:
                u=stack.pop(); comp.append(u)
                for v in adj[u]:
                    if not seen[v]:
                        seen[v]=True; stack.append(v)
            groups.append([lst[k] for k in comp])
    return groups

def round_robin_group(group: List[RowInternal]) -> Dict[int, RowInternal]:
    g = sorted(group, key=lambda r: (r.start, r.end, r.course, r.name))
    n = len(g)
    return {w: g[(w-1) % n] for w in range(1, WEEKS+1)}

def week_number(start: date, d: date) -> int:
    # week starts Monday of the week containing `start`
    week0_mon = start - timedelta(days=start.weekday())
    if d < start:
        return 0
    delta_days = (d - week0_mon).days
    return delta_days // 7 + 1  # 1..15 (could exceed)

def plan_for_week(rows: List[RowInternal], week_no: int) -> List[RowInternal]:
    chosen: List[RowInternal] = []
    for g in conflict_groups(rows):
        chosen.append(round_robin_group(g)[week_no])
    return sorted(chosen, key=lambda r: (DAY_IDX[r.day], r.start, r.end, r.course))

# --------- Endpoints ---------

@app.get("/health")
def health():
    return {"ok": True}

# ---- Schedule upload & view ----
@app.post("/schedule/upload")
async def upload_schedule(file: UploadFile = File(...)):
    # Expect CSV with required headers
    raw = (await file.read()).decode("utf-8")
    write_schedule_from_upload(raw)
    # validate by reading
    _ = read_schedule()
    return {"message": "uploaded", "rows": len(_)}

@app.get("/schedule", response_model=List[SessionOut])
def list_schedule_sorted():
    items = read_schedule()
    rows = [RowInternal(it) for it in items]
    rows.sort(key=lambda r: (DAY_IDX.get(r.day, 99), r.start, r.end, r.course))
    return [
        SessionOut(
            day=r.day, start=fmt_time_minutes(r.start), end=fmt_time_minutes(r.end),
            course=r.course, name=r.name, room=r.room
        ) for r in rows
    ]

# ---- Quick look: today / tomorrow / specific date ----
@app.get("/schedule/day", response_model=List[SessionOut])
def schedule_day(
    when: str = Query("today", enum=["today","tomorrow","date"]),
    date_str: Optional[str] = None,
    tz: str = "Asia/Bangkok",
    start: Optional[str] = None,  # YYYY-MM-DD to enable round-robin 15w
):
    items = read_schedule()
    if not items:
        return []
    now = now_tz(tz)
    if when == "date":
        if not date_str:
            raise HTTPException(400, "date_str is required when when=date (YYYY-MM-DD)")
        try:
            target = datetime.strptime(date_str, "%Y-%m-%d").date()
        except Exception:
            raise HTTPException(400, "date_str must be YYYY-MM-DD")
    elif when == "tomorrow":
        target = now.date() + timedelta(days=1)
    else:
        target = now.date()

    di = target.weekday()
    if di >= 5:
        return []

    rows = [RowInternal(it) for it in items]

    if start:
        try:
            start_date = datetime.strptime(start, "%Y-%m-%d").date()
        except Exception:
            raise HTTPException(400, "start must be YYYY-MM-DD")
        w = week_number(start_date, target)
        if 1 <= w <= WEEKS:
            planned = [r for r in plan_for_week(rows, w) if DAY_IDX[r.day]==di]
        else:
            planned = []
    else:
        planned = [r for r in rows if DAY_IDX.get(r.day,99)==di]
        planned.sort(key=lambda r: (r.start, r.end, r.course))

    return [
        SessionOut(
            day=r.day, start=fmt_time_minutes(r.start), end=fmt_time_minutes(r.end),
            course=r.course, name=r.name, room=r.room
        ) for r in planned
    ]

# ---- Weekly view (this/next) ----
@app.get("/schedule/week", response_model=List[SessionOut])
def schedule_week(
    when: str = Query("this-week", enum=["this-week","next-week"]),
    tz: str = "Asia/Bangkok",
    start: Optional[str] = None,
):
    items = read_schedule()
    if not items:
        return []
    now = now_tz(tz)
    base = now.date() - timedelta(days=now.date().weekday())
    if when == "next-week":
        base += timedelta(weeks=1)

    rows = [RowInternal(it) for it in items]

    if start:
        try:
            start_date = datetime.strptime(start, "%Y-%m-%d").date()
        except Exception:
            raise HTTPException(400, "start must be YYYY-MM-DD")
        w = week_number(start_date, base)
        if 1 <= w <= WEEKS:
            planned = plan_for_week(rows, w)
        else:
            planned = []
    else:
        planned = []
        for di in range(5):
            planned.extend([r for r in rows if DAY_IDX.get(r.day,99)==di])
        planned.sort(key=lambda r: (DAY_IDX[r.day], r.start, r.end, r.course))

    return [
        SessionOut(
            day=r.day, start=fmt_time_minutes(r.start), end=fmt_time_minutes(r.end),
            course=r.course, name=r.name, room=r.room
        ) for r in planned
    ]

# ---- Tasks CRUD ----
@app.post("/tasks", response_model=TaskOut)
def task_create(task: TaskIn, tz: str = "Asia/Bangkok"):
    tasks = read_tasks()
    due_dt = parse_due_local(task.due, tz)
    t = TaskOut(
        id=str(uuid.uuid4()),
        title=task.title,
        due_iso=due_dt.isoformat(),
        course=task.course or "",
        note=task.note or "",
        done=False,
    )
    tasks.append(t); write_tasks(tasks)
    return t

@app.get("/tasks", response_model=List[TaskOut])
def task_list(
    range: str = Query("today", enum=["today","tomorrow","week","next-week","all"]),
    only_pending: bool = False,
    tz: str = "Asia/Bangkok",
):
    tasks = read_tasks()
    now = now_tz(tz)
    today = now.date()

    def in_range(t: TaskOut) -> bool:
        d = datetime.fromisoformat(t.due_iso).astimezone(ZoneInfo(tz))
        if range == "all": return True
        if range == "today": return d.date()==today
        if range == "tomorrow": return d.date()==today+timedelta(days=1)
        if range == "week":
            start = today - timedelta(days=today.weekday())
            end = start + timedelta(days=7)
            return start <= d.date() < end
        if range == "next-week":
            start = today - timedelta(days=today.weekday()) + timedelta(weeks=1)
            end = start + timedelta(days=7)
            return start <= d.date() < end
        return True

    out = tasks
    if only_pending:
        out = [t for t in out if not t.done]
    out = [t for t in out if in_range(t)]
    # sort by due
    out.sort(key=lambda t: datetime.fromisoformat(t.due_iso))
    return out

@app.patch("/tasks/{task_id}/done", response_model=TaskOut)
def task_done(task_id: str):
    tasks = read_tasks()
    for t in tasks:
        if t.id.startswith(task_id):
            t.done = True
            write_tasks(tasks)
            return t
    raise HTTPException(404, "task not found")

@app.delete("/tasks/{task_id}")
def task_delete(task_id: str):
    tasks = read_tasks()
    for i, t in enumerate(tasks):
        if t.id.startswith(task_id):
            tasks.pop(i)
            write_tasks(tasks)
            return {"deleted": True}
    raise HTTPException(404, "task not found")

# ---- Agenda (sessions + due tasks) ----
class AgendaOut(BaseModel):
    sessions: List[SessionOut]
    tasks: List[TaskOut]

@app.get("/agenda", response_model=AgendaOut)
def agenda(
    when: str = Query("today", enum=["today","tomorrow","this-week","next-week","date"]),
    date_str: Optional[str] = None,
    tz: str = "Asia/Bangkok",
    start: Optional[str] = None,
):
    # sessions
    if when in ("today","tomorrow","date"):
        sessions = schedule_day(when=when, date_str=date_str, tz=tz, start=start)
        # tasks
        if when == "today":
            task_range = "today"
        elif when == "tomorrow":
            task_range = "tomorrow"
        else:
            # date specific
            if not date_str:
                raise HTTPException(400, "date_str required for when=date")
            # emulate exact-date filter via 'all' then filter
            all_tasks = task_list(range="all", only_pending=False, tz=tz)
            target = datetime.strptime(date_str, "%Y-%m-%d").date()
            due_tasks = []
            for t in all_tasks:
                d = datetime.fromisoformat(t.due_iso).astimezone(ZoneInfo(tz)).date()
                if d == target: due_tasks.append(t)
            return AgendaOut(sessions=sessions, tasks=due_tasks)
        due_tasks = task_list(range=task_range, only_pending=False, tz=tz)
        return AgendaOut(sessions=sessions, tasks=due_tasks)

    # weekly
    sessions = schedule_week(when=when, tz=tz, start=start)
    t_range = "week" if when=="this-week" else "next-week"
    due_tasks = task_list(range=t_range, only_pending=False, tz=tz)
    return AgendaOut(sessions=sessions, tasks=due_tasks)
