"""Google Календари интервьюеров: свободные слоты для интервью и бронирование встречи.

Доступ — сервисный аккаунт Google (JSON-ключ в GOOGLE_SA_JSON), которому интервьюер открыл свой календарь
с правом «Вносить изменения в мероприятия».
Интервьюеры — INTERVIEWERS="Имя|календарь|14-17|ссылка на встречу;Имя2|…" (с 18.12: Григорий и Анастасия).
Без INTERVIEWERS — один интервьюер из GCAL_ID / INTERVIEW_HOURS / MEET_URL (как было раньше).
Слот свободен, если свободен хотя бы один интервьюер; при бронировании встреча ставится тому, кто свободен,
а если свободны оба — тому, у кого меньше предстоящих интервью (делим поровну).
"""
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Moscow")
SA_FILE = os.getenv("GOOGLE_SA_JSON", "/data/google-sa.json")
DURATION = int(os.getenv("INTERVIEW_MIN", "30"))
BREAK = int(os.getenv("INTERVIEW_BREAK_MIN", "30"))    # минимальный перерыв между интервью и другими встречами
DAYS_AHEAD = int(os.getenv("INTERVIEW_DAYS", "7"))
API = "https://www.googleapis.com/calendar/v3"
DEFAULT_MEET = os.getenv("MEET_URL", "")


def _t(x):
    """«16» или «16:30» → time."""
    h, _, m = x.strip().partition(":")
    return time(int(h), int(m or 0))


def _hours(s):
    """«11-16:30» или «11-16:30/13-14» (через / — перерывы, например обед: интервью туда не ставим).
    Вторая граница — время ОКОНЧАНИЯ последнего интервью (последний старт = конец − длительность)."""
    a, b = s.split("/")[0].split("-")
    return (_t(a), _t(b))


def _breaks(s):
    return [tuple(_t(x) for x in b.split("-")) for b in s.split("/")[1:] if b.strip()]


def interviewers():
    raw = os.getenv("INTERVIEWERS", "").strip()
    out = []
    for part in [p for p in raw.split(";") if p.strip()]:
        name, cal, hours, meet = (part.split("|") + ["", "", "", ""])[:4]
        out.append({"name": name.strip(), "cal": cal.strip(), "hours": _hours(hours.strip() or "14-18"),
                    "breaks": _breaks(hours.strip()), "meet": meet.strip() or DEFAULT_MEET})
    if not out:          # один интервьюер, как раньше (без календаря — слоты по рабочим часам)
        out.append({"name": "", "cal": os.getenv("GCAL_ID", ""), "hours": _hours(os.getenv("INTERVIEW_HOURS", "14-18")), "meet": DEFAULT_MEET})
    return out


CAL_ID = (interviewers() or [{"cal": ""}])[0]["cal"]       # основной календарь (для старых записей без календаря)


def connected():
    return bool(interviewers()[0]["cal"]) and os.path.exists(SA_FILE)


def _token():
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request
    cred = service_account.Credentials.from_service_account_file(SA_FILE, scopes=["https://www.googleapis.com/auth/calendar"])
    cred.refresh(Request())
    return cred.token


def _busy_cal(start, end, cal):
    if not connected() or not cal:
        return []
    r = requests.post(f"{API}/freeBusy", headers={"Authorization": "Bearer " + _token()}, timeout=30,
                      json={"timeMin": start.isoformat(), "timeMax": end.isoformat(), "timeZone": "Europe/Moscow", "items": [{"id": cal}]})
    r.raise_for_status()
    return [(datetime.fromisoformat(b["start"].replace("Z", "+00:00")), datetime.fromisoformat(b["end"].replace("Z", "+00:00")))
            for b in (r.json().get("calendars", {}).get(cal, {}) or {}).get("busy", [])]


def _busy(start, end):
    """Занятость основного календаря."""
    return _busy_cal(start, end, CAL_ID)


def _busy_all(start, end):
    """{календарь: [(начало, конец)]}."""
    return {iv["cal"]: (_busy(start, end) if iv["cal"] == CAL_ID else _busy_cal(start, end, iv["cal"])) for iv in interviewers()}


def _taken_by_cal(taken):
    """taken — datetime (старые записи → основной календарь) или (datetime, календарь)."""
    out = {}
    for t in taken or ():
        if isinstance(t, tuple):
            s, cal = t
        else:
            s, cal = t, CAL_ID
        out.setdefault(cal or CAL_ID, []).append((s, s + timedelta(minutes=DURATION)))
    return out


def _free(iv, t, busy, gap):
    h0, h1 = iv["hours"]
    if t.time() < h0 or t + timedelta(minutes=DURATION) > datetime.combine(t.date(), h1, TZ):
        return False
    e = t + timedelta(minutes=DURATION)
    for b0, b1 in iv.get("breaks") or ():                       # обед и т.п.: интервью не должно пересекаться
        if t < datetime.combine(t.date(), b1, TZ) and e > datetime.combine(t.date(), b0, TZ):
            return False
    return not any(bs < e + gap and be > t - gap for bs, be in busy)


def free_slots(n=2, now=None, taken=()):
    """Ближайшие n свободных слотов в рабочие дни (с завтрашнего дня), по возможности в разные дни.
    Слот свободен, если свободен хоть один интервьюер (с перерывом BREAK до и после его встреч)."""
    ivs = interviewers()
    if not ivs:
        return []
    now = now or datetime.now(TZ)
    first = min(iv["hours"][0] for iv in ivs)
    start = datetime.combine((now + timedelta(days=1)).date(), first, TZ)
    end = start + timedelta(days=DAYS_AHEAD + 3)
    gap = timedelta(minutes=BREAK)
    busy = _busy_all(start - gap, end)
    tk = _taken_by_cal(taken)
    for iv in ivs:
        busy[iv["cal"]] = busy.get(iv["cal"], []) + tk.get(iv["cal"], [])
    slots, days = [], set()
    d = start
    while d < end and len(slots) < n:
        if d.weekday() < 5:
            t = datetime.combine(d.date(), first, TZ)
            last = datetime.combine(d.date(), max(iv["hours"][1] for iv in ivs), TZ) - timedelta(minutes=DURATION)
            while t <= last:
                if any(_free(iv, t, busy[iv["cal"]], gap) for iv in ivs) and d.date() not in days:
                    slots.append(t)
                    days.add(d.date())
                    break
                t += timedelta(minutes=30)
        d += timedelta(days=1)
    return slots


def book(start, title, description, location=None, counts=None):
    """Создать встречу у свободного интервьюера (при равенстве — у кого меньше предстоящих интервью, counts={календарь: n}).
    Возвращает {"link", "cal", "name", "meet"}; без календаря — {"link": None, …первый интервьюер}.
    description/location могут содержать {meet} — подставится ссылка выбранного интервьюера."""
    ivs = interviewers()
    if not connected():
        iv = ivs[0] if ivs else {"cal": "", "name": "", "meet": DEFAULT_MEET}
        return {"link": None, "cal": iv["cal"], "name": iv["name"], "meet": iv["meet"]}
    end = start + timedelta(minutes=DURATION)
    gap = timedelta(minutes=BREAK)
    busy = _busy_all(start - gap, end + gap)
    free = [iv for iv in ivs if _free(iv, start, busy.get(iv["cal"], []), gap)]
    if not free:
        raise ValueError("это время уже занято")
    counts = counts or {}
    iv = min(free, key=lambda x: (counts.get(x["cal"], 0), ivs.index(x)))
    body = {"summary": title, "description": description.replace("{meet}", iv["meet"]),
            "start": {"dateTime": start.isoformat(), "timeZone": "Europe/Moscow"},
            "end": {"dateTime": end.isoformat(), "timeZone": "Europe/Moscow"},
            "reminders": {"useDefault": True},
            "location": (location or iv["meet"]).replace("{meet}", iv["meet"])}
    r = requests.post(f"{API}/calendars/{iv['cal']}/events", headers={"Authorization": "Bearer " + _token()}, timeout=30, json=body)
    r.raise_for_status()
    return {"link": r.json().get("htmlLink"), "cal": iv["cal"], "name": iv["name"], "meet": iv["meet"]}
