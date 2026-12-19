"""Первичный отбор кандидатов «Деметра»: анкета → ролевой звонок с ИИ-клиентом → балл → выбор слота интервью.

Каждый кандидат = сделка в воронке «НАЙМ» amoCRM. Кандидат проходит отбор по личной ссылке /c/<токен>.
Работает за Caddy по пути /hire (префикс снимается), ссылки относительные.
"""
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

import gcal
import hh
import roleplay
from amo import Amo

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("hire")
HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.getenv("DB_PATH", "/data/hire.db")
PUBLIC = os.getenv("PUBLIC_URL", "http://127.0.0.1:8000/hire").rstrip("/")   # внешний адрес бота — для ссылок кандидатам
AMO_SUBDOMAIN = os.getenv('AMO_SUBDOMAIN', '')
AMO_URL = f"https://{AMO_SUBDOMAIN}.amocrm.ru" if AMO_SUBDOMAIN else ""
ADMIN_KEY = os.getenv("HIRE_ADMIN_KEY", "")
RESPONSIBLE = int(os.getenv("HIRE_RESPONSIBLE", "1"))   # ID ответственного в amoCRM — задайте свой
PASS_SCORE = int(os.getenv("PASS_SCORE", "60"))
MEET_URL = os.getenv("MEET_URL", "")   # постоянная ссылка на встречу (Яндекс Телемост и т.п.)
PIPE = int(os.getenv("HIRE_PIPELINE", "1"))   # id воронки «НАЙМ» в amoCRM — задайте свой
_ST = {"new": 90424713, "sent": 90424717, "form_ok": 90424721, "retry": 90665921, "rp_ok": 90424725,
       "invited": 90424729, "scheduled": 90424889, "lost": 143}   # id этапов воронки из демо-аккаунта — переопределяются через env HIRE_ST_*
ST = {k: int(os.getenv(f"HIRE_ST_{k.upper()}", str(v))) for k, v in _ST.items()}
_F = {"vacancy": 1650427, "resume": 1650429, "score": 1650431, "result": 1650433}   # id кастомных полей сделки из демо-аккаунта — переопределяются через env HIRE_F_*
F = {k: int(os.getenv(f"HIRE_F_{k.upper()}", str(v))) for k, v in _F.items()}
SCHEMA = """CREATE TABLE IF NOT EXISTS candidates (token TEXT PRIMARY KEY, lead_id INTEGER, contact_id INTEGER, vacancy TEXT,
  status TEXT, answers TEXT, chat TEXT, result TEXT, slots TEXT, booked TEXT, created_at INTEGER, updated_at INTEGER)"""
_lock = threading.Lock()
# один человек — несколько откликов (повторный отклик, восстановленная вакансия): связываем сделки по резюме hh или ФИО
PERSON_SCHEMA = "CREATE TABLE IF NOT EXISTS hh_person (lead_id INTEGER, person TEXT, PRIMARY KEY (lead_id, person))"
PROGRESSED = ("roleplay", "done_low", "slots", "booked")      # человек уже заполнил анкету или дошёл дальше


def person_key(resume_url="", name=""):
    m = re.search(r"/resume/([0-9a-f]{20,})", resume_url or "")
    if m:
        return "r:" + m.group(1)
    n = re.sub(r"\s*—.*$", "", name or "").strip().lower().replace("ё", "е")
    return "n:" + re.sub(r"\s+", " ", n) if n and n != "кандидат" else ""


def set_person(lead_id, resume_url="", name=""):
    keys = [k for k in (person_key(resume_url, ""), person_key("", name)) if k]
    if keys:
        with db() as c:
            c.execute(PERSON_SCHEMA)
            c.executemany("INSERT OR IGNORE INTO hh_person VALUES (?,?)", [(lead_id, k) for k in keys])


def progressed_twin(lead_id, resume_url="", name=""):
    """Другая сделка того же человека, где он уже заполнил анкету или прошёл дальше → её lead_id, иначе None."""
    keys = {k for k in (person_key(resume_url, ""), person_key("", name)) if k}
    with db() as c:
        c.execute(PERSON_SCHEMA)
        c.execute(FORM_SCHEMA)
        keys |= {r["person"] for r in c.execute("SELECT person FROM hh_person WHERE lead_id=?", (lead_id,))}
        if not keys:
            return None
        marks = ",".join("?" * len(keys))
        row = c.execute(
            f"SELECT DISTINCT c.lead_id, c.updated_at FROM candidates c JOIN hh_person p ON p.lead_id = c.lead_id LEFT JOIN hh_form f ON f.lead_id = c.lead_id "
            f"WHERE p.person IN ({marks}) AND c.lead_id != ? AND (c.status IN ({','.join('?' * len(PROGRESSED))}) OR f.lead_id IS NOT NULL) "
            f"ORDER BY c.updated_at DESC LIMIT 1", (*keys, lead_id, *PROGRESSED)).fetchone()
    return row["lead_id"] if row else None

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


@app.on_event("startup")
def startup():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    with db() as c:
        c.execute(SCHEMA)
        c.execute(PERSON_SCHEMA)
    hh.init(db)
    if hh.CLIENT_ID and os.getenv("HH_POLL", "1") == "1":
        threading.Thread(target=hh.loop, args=(db, hh_create, hh_mark_sent), daemon=True).start()
    if os.getenv("INVITE_POLL", "1") == "1":
        threading.Thread(target=invites_loop, args=(int(os.getenv("INVITE_POLL_MIN", str(hh.POLL_MIN))),), daemon=True).start()


def amo():
    return Amo(os.environ["AMO_SUBDOMAIN"], os.environ["AMO_TOKEN"], os.environ.get("AMO_DOMAIN", "amocrm.ru"))


def get(token):
    with db() as c:
        r = c.execute("SELECT * FROM candidates WHERE token=?", (token,)).fetchone()
    if not r:
        raise HTTPException(404, "ссылка недействительна")
    d = dict(r)
    for k in ("answers", "chat", "result", "slots", "booked"):
        d[k] = json.loads(d[k]) if d[k] else None
    return d


def save(token, **kw):
    sets = ", ".join(f"{k}=?" for k in kw) + ", updated_at=?"
    vals = [json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else v for v in kw.values()]
    with db() as c:
        c.execute(f"UPDATE candidates SET {sets} WHERE token=?", (*vals, int(time.time()), token))


def lead_patch(lead_id, status=None, fields=None, name=None):
    body = {}
    if status:
        body.update(status_id=status, pipeline_id=PIPE)
    if fields:
        body["custom_fields_values"] = [{"field_id": fid, "values": [{"value": v}]} for fid, v in fields.items()]
    if name:
        body["name"] = name
    if body:
        amo()._req("PATCH", f"/leads/{lead_id}", json=body)


def note(lead_id, text):
    try:
        amo().add_note("leads", lead_id, text)
    except Exception as e:
        log.warning("примечание не записано: %s", e)


def lead_link(lead_id):
    return f"{AMO_URL}/leads/detail/{lead_id}"


# ---------- создание кандидата (вручную для проверки; дальше — из откликов hh.ru) ----------

def create_candidate(vacancy, name="Кандидат", resume_url="", hh_note="", status="sent", phone="", email=""):
    token = secrets.token_urlsafe(18)
    a = amo()
    fields = [{"field_id": F["vacancy"], "values": [{"value": vacancy}]}]
    if resume_url:
        fields.append({"field_id": F["resume"], "values": [{"value": resume_url}]})
    body = {"name": f"{name} — {vacancy}", "pipeline_id": PIPE, "status_id": ST[status],
            "responsible_user_id": RESPONSIBLE, "custom_fields_values": fields}
    cf = [{"field_code": "PHONE", "values": [{"value": phone, "enum_code": "MOB"}]}] if phone else []
    cf += [{"field_code": "EMAIL", "values": [{"value": email, "enum_code": "WORK"}]}] if email else []
    if cf or status == "new":
        contact = {"first_name": name, "responsible_user_id": RESPONSIBLE}
        if cf:      # amoCRM не принимает пустой список полей — у откликов со скрытыми контактами его не передаём
            contact["custom_fields_values"] = cf
        body["_embedded"] = {"contacts": [contact]}
        d = a._req("POST", "/leads/complex", json=[body])
        lid = d[0]["id"]
    else:
        d = a._req("POST", "/leads", json=[body])
        lid = d["_embedded"]["leads"][0]["id"]
    with db() as c:
        c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                  (token, lid, vacancy, "sent", int(time.time()), int(time.time())))
    set_person(lid, resume_url, name)
    link = f"{PUBLIC}/c/{token}"
    head = "Ссылка кандидата на анкету и ролевой звонок" if status == "new" else "Кандидату отправлена ссылка на анкету и ролевой звонок"
    note(lid, f"{head}:\n{link}" + (f"\n{hh_note}" if hh_note else ""))
    return {"token": token, "lead_id": lid, "link": link, "note": lambda text, _l=lid: note(_l, text)}


def hh_create(vacancy, name, resume_url, hh_note, phone, email):
    twin = progressed_twin(0, resume_url, name)
    if twin:                    # повторный отклик человека, который уже проходит или прошёл отбор — новую ссылку не шлём
        note(twin, f"↻ Повторный отклик на hh.ru от этого кандидата. Новая сделка не создана, ссылка повторно не отправлена.\n{hh_note}")
        log.info("hh.ru: повторный отклик, кандидат уже в сделке %s", twin)
        return {"token": None, "lead_id": twin, "link": "", "dup": True, "note": lambda text, _l=twin: note(_l, text)}
    return create_candidate(vacancy[:120], name[:80], resume_url[:300], hh_note, status="new", phone=phone, email=email)


def hh_mark_sent(token, lead_id, text):
    lead_patch(lead_id, status=ST["sent"])
    note(lead_id, "✉ Кандидату отправлено сообщение в чат отклика hh.ru:\n\n" + text)


# ---------- ручное приглашение: руководитель перенёс сделку на «ПРИГЛАШЁН НА ИНТЕРВЬЮ» ----------

INVITE_MESSAGE = os.getenv("INVITE_MESSAGE") or (
    "Здравствуйте{name}! Приглашаем вас на собеседование с руководителем в компании «Деметра».\n\n"
    "Выберите удобное время по ссылке:\n{link}\n\n"
    "С уважением, группа компаний «Деметра»")
PATRONYMIC = ("вич", "вна", "ична", "оглы", "кызы")


def first_name(fio):
    """Имя из ФИО в любом порядке: «Фамилия Имя Отчество» или «Имя Отчество Фамилия»."""
    w = (fio or "").split()
    if len(w) >= 3 and w[1].lower().endswith(PATRONYMIC):
        return w[0]
    if len(w) >= 2:
        return w[1]
    return ""


RETRY_MESSAGE = os.getenv("RETRY_MESSAGE") or (
    "Здравствуйте{name}! Мы открыли вам повторную попытку ролевого звонка в компании «Деметра».\n\n"
    "Пройти его можно в любое удобное время по ссылке:\n{link}\n\n"
    "После разговора вы сразу сможете выбрать время собеседования с руководителем.\n\n"
    "С уважением, группа компаний «Деметра»")


def _hh_send(lid, text):
    """Сообщение кандидату в чат отклика hh.ru. Возвращает строку-итог для примечания в сделку."""
    with db() as cc:
        row = cc.execute("SELECT nid FROM hh_seen WHERE lead_id=?", (lid,)).fetchone()
    if not row:
        return "⚠ Отклика hh.ru у кандидата нет — отправьте ему сообщение вручную"
    if not hh.SEND:
        return "⚠ Сообщение в hh.ru НЕ отправлено автоматически (HH_SEND=0) — отправьте вручную"
    try:
        hh.call(db, "POST", f"/negotiations/{row['nid']}/messages", data={"message": text})
        return "Кандидату отправлено сообщение в чат отклика hh.ru"
    except Exception as e:
        log.warning("сообщение в hh.ru не отправлено: %s", e)
        return f"⚠ Сообщение в hh.ru не отправлено ({str(e)[:120]}) — отправьте кандидату вручную"


def manual_invites():
    """Решения руководителя по кандидатам ниже порога — по этапу сделки в amoCRM:
    «ПРИГЛАШЁН НА ИНТЕРВЬЮ» → открыть выбор времени; «ПОВТОРНАЯ РОЛЕВАЯ ИГРА» → очистить разговор и пройти звонок заново.
    Бот сам на этап «ПОВТОРНАЯ РОЛЕВАЯ ИГРА» никого не ставит — только руководитель вручную.
    Кандидату уходит сообщение в чат отклика hh.ru. Возвращает число обработанных кандидатов."""
    with db() as c:
        low = {r["lead_id"]: r["token"] for r in c.execute("SELECT lead_id, token FROM candidates WHERE status='done_low'")}
    if not low:
        return 0
    a, ids, todo = amo(), list(low), []
    for k in range(0, len(ids), 50):
        for l in a._paginate("/leads", {"filter[id][]": ids[k:k + 50]}, "leads"):
            if l["id"] in low and l.get("pipeline_id") == PIPE and l.get("status_id") in (ST["invited"], ST["retry"]):
                todo.append((l["id"], "invite" if l["status_id"] == ST["invited"] else "retry"))
    done = 0
    for lid, action in todo:
        token = low[lid]
        with _lock:
            c = get(token)
            if c["status"] != "done_low":
                continue
            if action == "invite":
                with db() as cc:
                    taken = taken_slots(cc)
                save(token, status="slots", slots=[s.isoformat() for s in gcal.free_slots(2, taken=taken)])
            else:   # прошлая попытка остаётся в примечаниях сделки; ответы ролевки очищаются, разговор начинается заново
                save(token, status="roleplay", chat=[{"role": "client", "text": roleplay.FIRST_LINE}], result=None)
        name = first_name((c["answers"] or {}).get("fio"))
        link = f"{PUBLIC}/c/{token}"
        score = (c["result"] or {}).get("total")
        if action == "invite":
            text = INVITE_MESSAGE.format(name=f", {name}" if name else "", link=link)
            head = f"🤝 Приглашён на интервью вручную (балл ролевого звонка {score}/100). Кандидату открыт выбор времени."
        else:
            text = RETRY_MESSAGE.format(name=f", {name}" if name else "", link=link)
            head = (f"🔁 Повторная ролевая игра: ответы прошлого звонка очищены (прошлый балл {score}/100, расшифровка — "
                    f"в примечаниях выше). Анкета сохранена.")
        note(lid, f"{head}\n{_hh_send(lid, text)}:\n\n{text}")
        log.info("решение руководителя (%s): сделка %s", action, lid)
        done += 1
    return done


def taken_slots(cc):
    """Занятые интервью из базы: [(начало, календарь)]; у старых записей календаря нет → основной."""
    out = []
    for (raw,) in cc.execute("SELECT booked FROM candidates WHERE booked IS NOT NULL AND booked<>''"):
        try:
            b = json.loads(raw)
            out.append((datetime.fromisoformat(b["start"]), b.get("cal") or gcal.CAL_ID))
        except Exception:
            continue
    return out


def upcoming_counts(cc):
    """Сколько предстоящих интервью у каждого календаря — чтобы делить поровну."""
    now = datetime.now(gcal.TZ)
    out = {}
    for s, cal in taken_slots(cc):
        if s >= now:
            out[cal] = out.get(cal, 0) + 1
    return out


def booked_meet(c):
    return ((c.get("booked") or {}).get("meet")) or MEET_URL


INTERVIEW_MESSAGE = os.getenv("INTERVIEW_MESSAGE") or (
    "Здравствуйте{name}! Приглашаем вас на собеседование с руководителем компании «Деметра» "
    "{when} (по Москве), около 30 минут.\n\n"
    "Ссылка на встречу (Яндекс Телемост):\n{meet}\n\n"
    "Если планы изменятся, пожалуйста, напишите нам здесь.\n\n"
    "С уважением, группа компаний «Деметра»")


def hh_interview(token):
    """Записавшийся кандидат: отклик hh.ru → «Собеседование» + сообщение со временем и ссылкой на встречу.
    Один раз на кандидата (отметка hh_invited в booked). Возвращает текст для примечания в сделку."""
    c = get(token)
    b = c["booked"] or {}
    if b.get("hh_invited"):
        return None
    when = datetime.fromisoformat(b["start"]).strftime("%d.%m.%Y в %H:%M")
    name = first_name((c["answers"] or {}).get("fio"))
    text = INTERVIEW_MESSAGE.format(name=f", {name}" if name else "", when=when, meet=booked_meet(c))
    if b.get("cal") and b.get("cal") != gcal.CAL_ID:      # интервью проводит не руководитель
        text = text.replace("с руководителем компании «Деметра»", "в компании «Деметра»")
    with db() as cc:
        row = cc.execute("SELECT nid FROM hh_seen WHERE lead_id=?", (c["lead_id"],)).fetchone()
    if not row:
        return f"⚠ Отклика hh.ru у кандидата нет — отправьте ему приглашение вручную:\n\n{text}"
    if not hh.SEND:
        return f"✉ Приглашение в hh.ru НЕ отправлено автоматически (HH_SEND=0). Текст:\n\n{text}"
    try:
        hh.call(db, "PUT", f"/negotiations/interview/{row['nid']}", data={"message": text})
    except Exception as e:
        # отклик уже в «Собеседовании» (например, перенос интервью) — hh.ru может не принять тот же статус; шлём сообщением
        log.warning("hh.ru: статус «Собеседование» не выставлен (%s), отправляю сообщением", e)
        try:
            hh.call(db, "POST", f"/negotiations/{row['nid']}/messages", data={"message": text})
        except Exception as e2:
            log.warning("hh.ru: приглашение на собеседование не отправлено: %s", e2)
            return f"⚠ Приглашение в hh.ru не отправлено ({str(e2)[:150]}) — отправьте вручную:\n\n{text}"
        save(token, booked={**b, "hh_invited": int(time.time())})
        return f"✉ Кандидату отправлено приглашение в чат отклика hh.ru (статус не менялся):\n\n{text}"
    save(token, booked={**b, "hh_invited": int(time.time())})
    return f"✉ В hh.ru отклик переведён в «Собеседование», кандидату отправлено приглашение:\n\n{text}"


REJECT_MESSAGE = os.getenv("REJECT_MESSAGE") or (
    "Здравствуйте{name}! Спасибо, что уделили время анкете по вакансии «{vacancy}».\n\n"
    "К сожалению, сейчас мы не готовы продолжить отбор: по ответам анкеты ваш опыт пока не совпадает с нашими требованиями "
    "к этой позиции. Желаем успехов в поиске работы!\n\n"
    "С уважением, группа компаний «Деметра»")
REJECT_AFTER_ROLEPLAY_MESSAGE = os.getenv("REJECT_AFTER_ROLEPLAY_MESSAGE") or (
    "Здравствуйте{name}! Спасибо, что прошли анкету и ролевой звонок по вакансии «{vacancy}».\n\n"
    "К сожалению, сейчас мы не готовы продолжить отбор. Желаем успехов в поиске работы!\n\n"
    "С уважением, группа компаний «Деметра»")
STALE_MESSAGE = os.getenv("STALE_MESSAGE") or (
    "Здравствуйте{name}! Вы откликнулись на вакансию «{vacancy}», но не завершили первичный отбор (анкету и ролевой звонок) "
    "в течение суток, поэтому мы закрываем вашу заявку.\n\n"
    "Желаем успехов в поиске работы!\n\n"
    "С уважением, группа компаний «Деметра»")
STALE_HOURS = int(os.getenv("STALE_HOURS", "24"))           # сколько часов даём на анкету и ролевой звонок
STALE_IDLE_HOURS = int(os.getenv("STALE_IDLE_HOURS", "2"))   # кто был активен последние N часов — не трогаем
REJ_SCHEMA = "CREATE TABLE IF NOT EXISTS hh_rejected (lead_id INTEGER PRIMARY KEY, at INTEGER, kind TEXT)"
REJ_CFG = "CREATE TABLE IF NOT EXISTS hh_rej_cfg (k TEXT PRIMARY KEY, v INTEGER)"
FORM_SCHEMA = "CREATE TABLE IF NOT EXISTS hh_form (lead_id INTEGER PRIMARY KEY, at INTEGER)"


def hh_reject(lid, fio, vacancy, template=None):
    """Отказ кандидату: отклик hh.ru → «Не подходит» с вежливым отказом. Возвращает строку для примечания в сделку."""
    name = first_name(fio)
    text = (template or REJECT_MESSAGE).format(name=f", {name}" if name else "", vacancy=vacancy)
    with db() as cc:
        row = cc.execute("SELECT nid FROM hh_seen WHERE lead_id=?", (lid,)).fetchone()
    if not row:
        return f"⚠ Отклика hh.ru у кандидата нет — отказ не отправлен. Текст:\n\n{text}"
    if not hh.SEND:
        return f"⚠ Отказ в hh.ru НЕ отправлен автоматически (HH_SEND=0). Текст:\n\n{text}"
    try:
        hh.call(db, "PUT", f"/negotiations/discard_by_employer/{row['nid']}", data={"message": text})
        return f"✉ В hh.ru отклик переведён в «Не подходит», кандидату отправлен отказ:\n\n{text}"
    except Exception as e:
        log.warning("hh.ru: отказ не отправлен: %s", e)
        return f"⚠ Отказ в hh.ru не отправлен ({str(e)[:150]}) — отправьте вручную:\n\n{text}"


def _rej_since():
    """Момент первого запуска проверок отказов: ранее закрытые и созданные сделки автоматически не обрабатываем."""
    with db() as c:
        c.execute(REJ_SCHEMA)
        c.execute(REJ_CFG)
        c.execute(FORM_SCHEMA)
        c.execute("INSERT OR IGNORE INTO hh_rej_cfg VALUES ('since', ?)", (int(time.time()),))
        return c.execute("SELECT v FROM hh_rej_cfg WHERE k='since'").fetchone()[0]


def _form_done(lid, at=None):
    """Запомнить, когда кандидат заполнил анкету: от этого момента идут сутки на ролевой звонок."""
    with db() as c:
        c.execute(FORM_SCHEMA)
        c.execute("INSERT OR REPLACE INTO hh_form VALUES (?,?)", (lid, int(at or time.time())))


def _rej_done(lid, kind):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO hh_rejected VALUES (?,?,?)", (lid, int(time.time()), kind))


def manual_rejections():
    """Руководитель закрыл карточку кандидата, завершившего ролевой звонок с баллом ниже порога («Закрыто и не реализовано»)
    → отклик hh.ru в «Не подходит» с отказом. Только закрытия после запуска проверки; один раз на кандидата."""
    since = _rej_since()
    with db() as c:
        low = {r["lead_id"]: r["token"] for r in c.execute(
            "SELECT lead_id, token FROM candidates WHERE status='done_low' AND lead_id NOT IN (SELECT lead_id FROM hh_rejected)")}
    if not low:
        return 0
    a, ids, todo = amo(), list(low), []
    for k in range(0, len(ids), 50):
        for l in a._paginate("/leads", {"filter[id][]": ids[k:k + 50]}, "leads"):
            if l["id"] in low and l.get("pipeline_id") == PIPE and l.get("status_id") == ST["lost"] and (l.get("closed_at") or 0) >= since:
                todo.append(l["id"])
    done = 0
    for lid in todo:
        c = get(low[lid])
        if c["status"] != "done_low":
            continue
        score = (c["result"] or {}).get("total")
        msg = hh_reject(lid, (c["answers"] or {}).get("fio"), c["vacancy"], REJECT_AFTER_ROLEPLAY_MESSAGE)
        note(lid, f"⛔ Закрыто руководителем после ролевого звонка (балл {score}/100).\n{msg}")
        _rej_done(lid, "manual")
        log.info("отказ после ролевки: сделка %s", lid)
        done += 1
    return done


def stale_rejections(since=None, statuses=("sent", "roleplay")):
    """Кандидат не завершил отбор: ссылка отправлена STALE_HOURS (24 ч) назад, а анкеты нет; либо анкета заполнена
    STALE_HOURS назад, а ролевой звонок не закончен. Сделка закрывается, отклик hh.ru → «Не подходит» с отказом.
    Не трогаем: активных последние STALE_IDLE_HOURS часов, сделки, которые руководитель перенёс на другой этап
    (в т.ч. «ПОВТОРНАЯ РОЛЕВАЯ ИГРА»), и созданные до запуска проверки (since можно передать явно для разовой обработки)."""
    since = _rej_since() if since is None else since
    now = int(time.time())
    marks = ",".join("?" * len(statuses))
    with db() as c:
        rows = {r["lead_id"]: dict(r) for r in c.execute(
            f"SELECT c.token, c.lead_id, c.vacancy, c.status, c.answers FROM candidates c LEFT JOIN hh_form f ON f.lead_id = c.lead_id "
            f"WHERE c.status IN ({marks}) AND COALESCE(f.at, c.created_at) <= ? AND c.updated_at <= ? AND c.created_at >= ? "
            f"AND c.lead_id NOT IN (SELECT lead_id FROM hh_rejected)",
            (*statuses, now - STALE_HOURS * 3600, now - STALE_IDLE_HOURS * 3600, since))}
    if not rows:
        return 0
    a, ids, todo = amo(), list(rows), []
    for k in range(0, len(ids), 50):
        for l in a._paginate("/leads", {"filter[id][]": ids[k:k + 50]}, "leads"):
            if l["id"] in rows and l.get("pipeline_id") == PIPE and l.get("status_id") in (ST["new"], ST["sent"], ST["form_ok"]):
                todo.append(l["id"])
    done = 0
    for lid in todo:
        r = rows[lid]
        twin = progressed_twin(lid)
        if twin:                 # тот же человек уже проходит/прошёл отбор по другой сделке — отказ не отправляем
            with _lock:
                save(r["token"], status="rejected")
            lead_patch(lid, status=ST["lost"])
            note(lid, f"↻ Повторный отклик: кандидат проходит отбор по сделке {AMO_URL}/leads/detail/{twin}. "
                      "Эта сделка закрыта без отказа в hh.ru.")
            _rej_done(lid, "dup")
            log.info("повторный отклик: сделка %s закрыта без отказа (кандидат в сделке %s)", lid, twin)
            continue
        with _lock:
            if get(r["token"])["status"] not in ("sent", "roleplay"):
                continue
            save(r["token"], status="rejected")
        lead_patch(lid, status=ST["lost"])
        stage = "не заполнил анкету" if r["status"] == "sent" else "анкету заполнил, ролевой звонок не завершил"
        msg = hh_reject(lid, (json.loads(r["answers"]).get("fio") if r["answers"] else ""), r["vacancy"], STALE_MESSAGE)
        note(lid, f"⏱ Отбор не завершён за {STALE_HOURS} ч ({stage}). Сделка закрыта.\n{msg}")
        _rej_done(lid, "stale")
        log.info("отказ за неактивность (%s): сделка %s", r["status"], lid)
        done += 1
    return done


def invites_loop(minutes):
    while True:
        for job, name in ((manual_invites, "ручные приглашения"), (manual_rejections, "отказы после ролевки"),
                          (lambda: stale_rejections(statuses=("sent",)), "отказы: анкета не заполнена"),
                          (lambda: stale_rejections(since=0, statuses=("roleplay",)), "отказы: ролевка не завершена за сутки")):
            try:
                job()
            except Exception:
                log.exception("%s: ошибка", name)
        time.sleep(minutes * 60)


def _admin(key):
    if not ADMIN_KEY or not secrets.compare_digest(key or "", ADMIN_KEY):
        raise HTTPException(403, "нет доступа")


@app.get("/hh/login")
def hh_login(key: str = ""):
    _admin(key)
    return RedirectResponse(hh.login_url(db))


@app.get("/hh/callback")
def hh_callback(code: str = "", state: str = "", error: str = ""):
    if error or not code:
        return HTMLResponse(f"<h3>hh.ru: доступ не выдан ({error or 'нет кода'})</h3>", status_code=400)
    try:
        r = hh.callback(db, code, state)
    except Exception as e:
        log.exception("hh.ru: подключение не удалось")
        return HTMLResponse(f"<h3>hh.ru: подключение не удалось</h3><p>{str(e)[:300]}</p>", status_code=400)
    return HTMLResponse(f"<h3>hh.ru подключён ✅</h3><p>Работодатель: {r['employer']} · пользователь: {r['user']}</p>"
                        f"<p>Новые отклики будут появляться в воронке «НАЙМ» в течение {hh.POLL_MIN} минут.</p>")


@app.get("/hh/status")
def hh_status(key: str = ""):
    _admin(key)
    a = hh._auth(db)
    with db() as c:
        seen = [dict(r) for r in c.execute("SELECT * FROM hh_seen ORDER BY at DESC LIMIT 20")]
    return {"connected": bool(a.get("access")), "employer_id": a.get("employer_id"), "send": hh.SEND, "last": seen}


@app.post("/admin/candidate")
async def admin_candidate(request: Request):
    if not ADMIN_KEY or not secrets.compare_digest(request.headers.get("x-admin-key", ""), ADMIN_KEY):
        raise HTTPException(403, "нет доступа")
    b = await request.json()
    r = create_candidate(str(b.get("vacancy") or "Менеджер по продажам (B2B, нерудные материалы)")[:120],
                         str(b.get("name") or "Кандидат")[:80], str(b.get("resume_url") or "")[:300])
    r.pop("note", None)
    return r


# ---------- страница кандидата ----------

@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


@app.get("/health")
def health():
    return {"ok": True, "calendar": gcal.connected()}


@app.get("/c/{token}")
def page(token: str):
    get(token)
    return FileResponse(os.path.join(HERE, "static", "candidate.html"), headers={"X-Robots-Tag": "noindex"})


def public_state(c):
    out = {"status": c["status"], "vacancy": c["vacancy"], "chat": c["chat"] or [], "max_turns": roleplay.MAX_TURNS}
    if c["status"] in ("slots", "booked"):
        out["slots"] = c["slots"] or []
        out["booked"] = c["booked"]
        out["calendar"] = gcal.connected()
    if c["status"] == "booked":
        out["meet"] = booked_meet(c)
    return out


@app.get("/api/c/{token}")
def state(token: str):
    return public_state(get(token))


YES_NO = ("да", "нет")
EXP = ("нет", "до 1 года", "1–3 года", "больше 3 лет")


def check_form(b):
    def s(k, n=300):
        return str(b.get(k) or "").strip()[:n]
    a = {"fio": s("fio", 120), "phone": s("phone", 30), "max": s("max", 60), "telegram": s("telegram", 40), "resume": s("resume"),
         "exp": s("exp"), "sold": s("sold", 600), "calls40": s("calls40"), "lpr": s("lpr"), "construction": s("construction"),
         "remote": s("remote"), "salary": s("salary", 60), "contract": s("contract", 60), "start": s("start", 60)}
    if len(a["fio"].split()) < 2:
        raise HTTPException(400, "Укажите ФИО полностью")
    digits = re.sub(r"\D", "", a["phone"])
    if len(digits) < 10:
        raise HTTPException(400, "Проверьте контактный номер телефона")
    if a["telegram"] and not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", a["telegram"]):
        raise HTTPException(400, "Ник в Telegram укажите в формате @мойник (латиница, цифры, _)")
    if a["resume"] and not re.match(r"https?://", a["resume"]):
        raise HTTPException(400, "Ссылка на резюме должна начинаться с http:// или https://")
    for k, opts in (("exp", EXP), ("calls40", YES_NO), ("lpr", YES_NO), ("construction", YES_NO), ("remote", YES_NO)):
        if a[k] not in opts:
            raise HTTPException(400, "Ответьте на все вопросы")
    if not a["sold"] or not a["salary"] or not a["contract"] or not a["start"]:
        raise HTTPException(400, "Ответьте на все вопросы")
    return a


def knockout(a):
    why = []
    if a["exp"] == "нет":
        why.append("нет опыта активных B2B-продаж")
    if a["calls40"] == "нет":
        why.append("не готов к 40+ разговорам с клиентами в день")
    if a["remote"] == "нет":
        why.append("нет условий для удалённой работы (ПК, гарнитура, интернет)")
    return why


def answers_text(a):
    return "\n".join([
        f"ФИО: {a['fio']}", f"Телефон: {a['phone']}", f"MAX: {a['max'] or '—'}", f"Telegram: {a['telegram'] or '—'}",
        f"Резюме: {a['resume'] or '—'}", f"Опыт активных B2B-продаж: {a['exp']}", f"Что продавал и кому: {a['sold']}",
        f"40+ разговоров с клиентами в день: {a['calls40']}", f"Выход на ЛПР через секретаря: {a['lpr']}",
        f"Опыт в стройке / нерудных: {a['construction']}", f"Удалёнка 5/2, свой ПК, гарнитура, интернет: {a['remote']}",
        f"Ожидания по окладу на испытательном: {a['salary']}", f"Оформление: {a['contract']}", f"Когда готов выйти: {a['start']}"])


def salary_flag(s):
    n = [int(x) for x in re.findall(r"\d+", s.replace(" ", ""))]
    v = max(n) if n else 0
    v = v * 1000 if 0 < v < 1000 else v
    return v > 120000


@app.post("/api/c/{token}/form")
async def form(token: str, request: Request):
    c = get(token)
    if c["status"] not in ("sent",):
        raise HTTPException(400, "Анкета уже заполнена")
    a = check_form(await request.json())
    lid = c["lead_id"]
    try:
        phone_cf = [{"field_code": "PHONE", "values": [{"value": a["phone"], "enum_code": "MOB"}]}]
        have = ((amo()._req("GET", f"/leads/{lid}", params={"with": "contacts"}).get("_embedded") or {}).get("contacts") or [])
        if have:   # контакт уже создан из отклика hh.ru — обновляем его, а не плодим дубль
            cont = have[0]["id"]
            amo()._req("PATCH", f"/contacts/{cont}", json={"name": a["fio"], "custom_fields_values": phone_cf})
        else:
            cont = amo()._req("POST", "/contacts", json=[{"name": a["fio"], "responsible_user_id": RESPONSIBLE,
                                                         "custom_fields_values": phone_cf}])["_embedded"]["contacts"][0]["id"]
            amo()._req("POST", f"/leads/{lid}/link", json=[{"to_entity_id": cont, "to_entity_type": "contacts"}])
    except Exception as e:
        log.warning("контакт не создан: %s", e)
        cont = None
    fields = {F["resume"]: a["resume"]} if a["resume"] else {}
    why = knockout(a)
    head = "📝 Анкета кандидата" + (" — ⚠ оклад выше 120 000" if salary_flag(a["salary"]) else "")
    if why:
        lead_patch(lid, status=ST["lost"], fields=fields, name=f"{a['fio']} — {c['vacancy']}")
        note(lid, head + "\n" + answers_text(a) + "\n\n⛔ Не прошёл анкету: " + "; ".join(why))
        save(token, status="rejected", answers=a, contact_id=cont)
        note(lid, hh_reject(lid, a["fio"], c["vacancy"]))
        return {"status": "rejected"}
    lead_patch(lid, status=ST["form_ok"], fields=fields, name=f"{a['fio']} — {c['vacancy']}")
    note(lid, head + "\n" + answers_text(a))
    chat = [{"role": "client", "text": roleplay.FIRST_LINE}]
    save(token, status="roleplay", answers=a, contact_id=cont, chat=chat)
    _form_done(lid)
    return public_state(get(token))


def finish(token, c):
    chat = c["chat"] or []
    try:
        res = roleplay.score(chat)
    except Exception as e:
        log.exception("оценка не получена")
        raise HTTPException(502, "Не удалось оценить разговор, попробуйте нажать «Завершить» ещё раз")
    lid = c["lead_id"]
    names = {"secretary": "Обход секретаря", "contact": "Контакт", "needs": "Выявление потребности", "presentation": "Презентация",
             "objections": "Возражения", "next_step": "Следующий шаг", "tone": "Тон и грамотность"}
    detail = " · ".join(f"{names[k]} {v}/{roleplay.WEIGHTS[k]}" for k, v in res["scores"].items())
    passed = res["total"] >= PASS_SCORE
    # на «РОЛЕВОЙ ЗВОНОК ПРОЙДЕН» попадают все, кто завершил звонок; дальше — только набравшие PASS_SCORE
    lead_patch(lid, status=ST["rp_ok"], fields={F["score"]: res["total"], F["result"]: f"{res['summary']}\n{detail}"})
    note(lid, f"🎧 Ролевой звонок: {res['total']}/100 — {'прошёл' if passed else 'ниже порога ' + str(PASS_SCORE)}\n"
              f"{detail}\n\n{res['summary']}\n\nРасшифровка:\n{roleplay.transcript(chat)}")
    if not passed:
        save(token, status="done_low", result=res)
        return public_state(get(token))
    with db() as cc:
        taken = taken_slots(cc)
    slots = [s.isoformat() for s in gcal.free_slots(2, taken=taken)]
    lead_patch(lid, status=ST["invited"])
    save(token, status="slots", result=res, slots=slots)
    return public_state(get(token))


@app.post("/api/c/{token}/chat")
async def chat(token: str, request: Request):
    with _lock:
        c = get(token)
        if c["status"] != "roleplay":
            raise HTTPException(400, "Разговор уже завершён")
        text = str((await request.json()).get("text") or "").strip()[:800]
        if not text:
            raise HTTPException(400, "Напишите реплику")
        hist = (c["chat"] or []) + [{"role": "candidate", "text": text}]
        turns = sum(1 for h in hist if h["role"] == "candidate")
        try:
            ans, done = roleplay.reply(hist)
        except Exception:
            log.exception("ИИ-клиент не ответил")
            raise HTTPException(502, "Связь прервалась, отправьте реплику ещё раз")
        hist.append({"role": "client", "text": ans})
        save(token, chat=hist)
        if done or turns >= roleplay.MAX_TURNS:
            return finish(token, get(token))
        return public_state(get(token))


@app.post("/api/c/{token}/finish")
def finish_now(token: str):
    with _lock:
        c = get(token)
        if c["status"] != "roleplay":
            raise HTTPException(400, "Разговор уже завершён")
        if sum(1 for h in (c["chat"] or []) if h["role"] == "candidate") < 2:
            raise HTTPException(400, "Сначала проведите разговор")
        return finish(token, c)


@app.post("/api/c/{token}/book")
async def book(token: str, request: Request):
    with _lock:
        c = get(token)
        if c["status"] != "slots":
            raise HTTPException(400, "Время уже выбрано")
        slot = str((await request.json()).get("slot") or "")
        if slot not in (c["slots"] or []):
            raise HTTPException(400, "Выберите один из предложенных вариантов")
        start = datetime.fromisoformat(slot)
        a = c["answers"] or {}
        res = c["result"] or {}
        desc = (f"Интервью с кандидатом: {a.get('fio')}\nВакансия: {c['vacancy']}\nСсылка на встречу: {{meet}}\n"
                f"Сделка в amoCRM: {lead_link(c['lead_id'])}\n"
                f"Телефон: {a.get('phone')} · Telegram: {a.get('telegram') or '—'} · MAX: {a.get('max') or '—'}\n"
                f"Резюме: {a.get('resume') or '—'}\nБалл ролевого звонка: {res.get('total')}/100\n{res.get('summary', '')}")
        try:
            with db() as cc:
                counts = upcoming_counts(cc)
            bk = gcal.book(start, f"Интервью: {a.get('fio')} — {c['vacancy']}", desc, counts=counts)
            link, meet, who = bk["link"], bk["meet"], bk["name"]
        except ValueError:
            with db() as cc:
                taken = taken_slots(cc)
            save(token, slots=[s.isoformat() for s in gcal.free_slots(2, taken=taken + [start])])
            raise HTTPException(409, "Это время только что заняли — выберите из обновлённых вариантов")
        when = start.strftime("%d.%m.%Y %H:%M")
        lead_patch(c["lead_id"], status=ST["scheduled"])
        note(c["lead_id"], f"📅 Интервью назначено на {when} (МСК)" + (f", проводит: {who}" if who else "") + f"\nСсылка на встречу: {meet}"
                           + (f"\nВстреча в календаре: {link}" if link else "\n⚠ Календарь не подключён — внесите встречу вручную"))
        try:
            amo()._req("POST", "/tasks", json=[{"text": f"Интервью с кандидатом {a.get('fio')} в {when}" + (f" (проводит {who})" if who else ""), "complete_till": int(start.timestamp()),
                                                 "entity_id": c["lead_id"], "entity_type": "leads", "responsible_user_id": RESPONSIBLE, "task_type_id": 2}])
        except Exception as e:
            log.warning("задача не создана: %s", e)
        save(token, status="booked", booked={"start": slot, "link": link, "cal": bk["cal"], "meet": meet, "who": who})
        msg = hh_interview(token)
        if msg:
            note(c["lead_id"], msg)
        return public_state(get(token))
