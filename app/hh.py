"""Отклики hh.ru → сделки в воронке «НАЙМ».

Подключение: /hh/login?key=<HIRE_ADMIN_KEY> → hh.ru спрашивает разрешение → /hh/callback сохраняет токены.
Раз в HH_POLL_MIN минут: активные вакансии работодателя → новые отклики (коллекция response) → для каждого
нового отклика сделка «НОВЫЙ ОТКЛИК», контакт из резюме, личная ссылка на анкету.
HH_SEND=1 — кандидату в чат отклика уходит сообщение со ссылкой и сделка переходит в «АНКЕТА ОТПРАВЛЕНА»;
HH_SEND=0 — сообщение не отправляется, текст и ссылка пишутся примечанием в сделку (для проверки).
"""
import json
import logging
import os
import secrets
import sqlite3
import time

import requests

log = logging.getLogger("hh")
API, OAUTH = "https://api.hh.ru", "https://hh.ru/oauth"
CLIENT_ID = os.getenv("HH_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("HH_CLIENT_SECRET", "")
REDIRECT = os.getenv("HH_REDIRECT", "")   # адрес /hire/hh/callback — совпадает с redirect URI приложения на dev.hh.ru
UA = os.getenv("HH_USER_AGENT", "HireBot/1.0 (change-me@example.com)")   # hh.ru требует контакты в User-Agent — задайте свой e-mail
SEND = os.getenv("HH_SEND", "0") == "1"
POLL_MIN = int(os.getenv("HH_POLL_MIN", "10"))
#: отклики старше этого момента не забираем (unix); по умолчанию — время первого подключения
SINCE = int(os.getenv("HH_SINCE", "0") or 0)

MESSAGE = os.getenv("HH_MESSAGE") or (
    "Здравствуйте, {name}! Спасибо за отклик на вакансию «{vacancy}» в компании «Деметра».\n\n"
    "Первый этап отбора интерактивный, проходит онлайн и занимает около 20 минут. "
    "Пройти можно в любое удобное время по ссылке:\n{link}\n\n"
    "Сразу после этого вы сможете выбрать удобное время собеседования с руководителем.\n\n"
    "С уважением, группа компаний «Деметра»")

SCHEMA = """CREATE TABLE IF NOT EXISTS hh_auth (id INTEGER PRIMARY KEY CHECK (id = 1), access TEXT, refresh TEXT, expires_at INTEGER,
    employer_id TEXT, manager_id TEXT, connected_at INTEGER, state TEXT);
CREATE TABLE IF NOT EXISTS hh_seen (nid TEXT PRIMARY KEY, lead_id INTEGER, at INTEGER, status TEXT);"""


def init(db):
    with db() as c:
        c.executescript(SCHEMA)


def _auth(db):
    with db() as c:
        r = c.execute("SELECT * FROM hh_auth WHERE id=1").fetchone()
    return dict(r) if r else {}


def _save_auth(db, **kw):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO hh_auth (id) VALUES (1)")
        c.execute("UPDATE hh_auth SET " + ", ".join(f"{k}=?" for k in kw) + " WHERE id=1", tuple(kw.values()))


def login_url(db):
    state = secrets.token_urlsafe(16)
    _save_auth(db, state=state)
    return f"{OAUTH}/authorize?response_type=code&client_id={CLIENT_ID}&state={state}&redirect_uri={requests.utils.quote(REDIRECT, safe='')}"


def _token_request(data):
    r = requests.post(f"{API}/token", data={**data, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
                      headers={"User-Agent": UA}, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"hh.ru token: {r.status_code} {r.text[:300]}")
    return r.json()


def callback(db, code, state):
    a = _auth(db)
    if not state or state != a.get("state"):
        raise ValueError("неверный state — откройте ссылку подключения ещё раз")
    t = _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT})
    _save_auth(db, access=t["access_token"], refresh=t["refresh_token"], expires_at=int(time.time()) + int(t.get("expires_in", 0)),
               connected_at=int(time.time()), state=None)
    me = call(db, "GET", "/me")
    emp = (me.get("employer") or {}).get("id")
    _save_auth(db, employer_id=str(emp or ""), manager_id=str((me.get("manager") or {}).get("id") or me.get("id") or ""))
    return {"employer": (me.get("employer") or {}).get("name"), "employer_id": emp, "user": f"{me.get('first_name', '')} {me.get('last_name', '')}".strip()}


def _access(db):
    a = _auth(db)
    if not a.get("access"):
        return None
    if a.get("expires_at") and a["expires_at"] - time.time() < 600:
        t = _token_request({"grant_type": "refresh_token", "refresh_token": a["refresh"]})
        _save_auth(db, access=t["access_token"], refresh=t.get("refresh_token", a["refresh"]),
                   expires_at=int(time.time()) + int(t.get("expires_in", 0)))
        return t["access_token"]
    return a["access"]


def call(db, method, path, **kw):
    tok = _access(db)
    if not tok:
        raise RuntimeError("hh.ru не подключён")
    url = path if path.startswith("http") else API + path
    r = requests.request(method, url, headers={"Authorization": f"Bearer {tok}", "User-Agent": UA, "HH-User-Agent": UA}, timeout=30, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"hh.ru {method} {path}: {r.status_code} {r.text[:300]}")
    return r.json() if r.content else {}


def candidate_from(item):
    """Имя, ссылка на резюме, телефон и почта из отклика (и полного резюме, если оно пришло)."""
    res = item.get("resume") or {}
    name = " ".join(x for x in (res.get("last_name"), res.get("first_name"), res.get("middle_name")) if x) or "Кандидат hh.ru"
    first = res.get("first_name") or name.split()[0]
    phone = email = ""
    for ct in res.get("contact") or []:
        kind = (ct.get("type") or {}).get("id")
        val = ct.get("value")
        if kind == "cell" and isinstance(val, dict):
            phone = val.get("formatted") or ("+" + "".join(str(val.get(k) or "") for k in ("country", "city", "number")))
        elif kind == "email" and val:
            email = val if isinstance(val, str) else val.get("email", "")
    return {"name": name, "first": first, "resume_url": res.get("alternate_url") or "", "phone": phone, "email": email}


def poll(db, create, mark_sent):
    """create(vacancy, name, resume_url, hh_note, phone, email) -> {"lead_id", "link", "token"}; mark_sent(token, lead_id)."""
    a = _auth(db)
    if not a.get("access") or not a.get("employer_id"):
        return 0
    since = SINCE or (a.get("connected_at") or 0)
    vac = call(db, "GET", f"/employers/{a['employer_id']}/vacancies/active", params={"per_page": 50}).get("items", [])
    made = 0
    for v in vac:
        page = 0
        while True:
            d = call(db, "GET", "/negotiations/response", params={"vacancy_id": v["id"], "per_page": 50, "page": page, "order_by": "created_at"})
            for it in d.get("items", []):
                nid = str(it["id"])
                created = it.get("created_at") or ""
                with db() as c:
                    if c.execute("SELECT 1 FROM hh_seen WHERE nid=?", (nid,)).fetchone():
                        continue
                try:
                    ts = int(time.mktime(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S"))) if created else int(time.time())
                except ValueError:
                    ts = int(time.time())
                if ts < since:
                    with db() as c:
                        c.execute("INSERT OR IGNORE INTO hh_seen VALUES (?,?,?,?)", (nid, None, int(time.time()), "старый, пропущен"))
                    continue
                full = it
                try:
                    if (it.get("resume") or {}).get("url"):
                        full = {**it, "resume": {**it["resume"], **call(db, "GET", it["resume"]["url"])}}
                except Exception as e:
                    log.warning("резюме %s не получено: %s", nid, e)
                p = candidate_from(full)
                hh_note = f"Отклик hh.ru: вакансия «{v.get('name')}», {created[:16].replace('T', ' ')}\nРезюме: {p['resume_url'] or '—'}"
                try:
                    r = create(v.get("name") or "Вакансия hh.ru", p["name"], p["resume_url"], hh_note, p["phone"], p["email"])
                except Exception:
                    # сделка не создалась — отклик не помечаем, повторим в следующий опрос; остальные отклики обрабатываем дальше
                    log.exception("hh.ru: сделка по отклику %s не создана", nid)
                    continue
                if r.get("dup"):       # повторный отклик человека, который уже в отборе — ссылку не шлём
                    with db() as c:
                        c.execute("INSERT OR REPLACE INTO hh_seen VALUES (?,?,?,?)", (nid, r["lead_id"], int(time.time()), "повторный отклик"))
                    continue
                text = MESSAGE.format(name=p["first"], vacancy=v.get("name") or "", link=r["link"])
                status = "создана сделка"
                if SEND:
                    try:
                        call(db, "POST", f"/negotiations/{nid}/messages", data={"message": text})
                        mark_sent(r["token"], r["lead_id"], text)
                        status = "сообщение отправлено"
                    except Exception as e:
                        status = f"сообщение не отправлено: {str(e)[:150]}"
                        log.warning("hh.ru: %s", status)
                with db() as c:
                    c.execute("INSERT OR REPLACE INTO hh_seen VALUES (?,?,?,?)", (nid, r["lead_id"], int(time.time()), status))
                made += 1
                if not SEND or status != "сообщение отправлено":
                    r["note"](f"✉ Сообщение кандидату {'НЕ отправлено автоматически (HH_SEND=0)' if not SEND else '— ' + status}. "
                              f"Текст для отправки в чат отклика hh.ru:\n\n{text}")
            if page + 1 >= int(d.get("pages") or 1):
                break
            page += 1
    return made


def loop(db, create, mark_sent):
    while True:
        try:
            n = poll(db, create, mark_sent)
            if n:
                log.info("hh.ru: новых откликов %s", n)
        except Exception:
            log.exception("hh.ru: ошибка опроса")
        time.sleep(POLL_MIN * 60)
