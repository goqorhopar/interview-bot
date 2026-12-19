import os
import sys
import tempfile
from datetime import datetime, timedelta
from unittest import mock

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "h.db")
os.environ["GCAL_ID"] = ""
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import gcal  # noqa: E402
import main  # noqa: E402
import roleplay  # noqa: E402

GOOD = {"fio": "Иванов Иван Иванович", "phone": "+7 900 123-45-67", "max": "", "telegram": "@ivan_sales", "resume": "https://hh.ru/resume/1",
        "exp": "1–3 года", "sold": "окна застройщикам", "calls40": "да", "lpr": "да", "construction": "нет", "remote": "да",
        "salary": "90 000", "contract": "Самозанятый", "start": "с понедельника"}


def test_form_validation():
    assert main.check_form(GOOD)["fio"] == "Иванов Иван Иванович"
    for bad in ({"fio": "Иван"}, {"phone": "123"}, {"telegram": "ivan"}, {"telegram": "@iv"}, {"resume": "hh.ru/1"}, {"exp": ""}, {"start": ""}):
        with pytest.raises(HTTPException):
            main.check_form({**GOOD, **bad})


def test_knockout_and_salary():
    assert main.knockout(GOOD) == []
    assert len(main.knockout({**GOOD, "exp": "нет", "remote": "нет"})) == 2
    assert main.salary_flag("150 000")
    assert not main.salary_flag("90 000") and main.salary_flag("130000") and main.salary_flag("130")


def test_free_slots_workdays_different_days():
    now = datetime(2026, 12, 4, 15, 0, tzinfo=gcal.TZ)           # пятница
    s = gcal.free_slots(2, now=now)
    assert [x.weekday() for x in s] == [0, 1] and s[0].hour == 14  # понедельник и вторник, 14:00 (интервью только после 14:00)
    s2 = gcal.free_slots(2, now=now, taken=[s[0]])
    assert s2[0] != s[0] and s2[0].date() == s[0].date()           # занятое время пропущено


def test_slots_keep_break_between_interviews(monkeypatch):
    """Интервью 13:30–14:00 → следующее не раньше 14:30 и не позже 12:30 до него; запись вплотную отклоняется."""
    now = datetime(2026, 12, 7, 20, 0, tzinfo=gcal.TZ)                       # понедельник вечер → слоты со вторника
    day = datetime(2026, 12, 8, tzinfo=gcal.TZ)
    busy = [(day.replace(hour=h, minute=m), day.replace(hour=h, minute=m) + timedelta(minutes=30))
            for h, m in ((11, 0), (12, 0), (13, 30))]
    monkeypatch.setattr(gcal, "_busy", lambda s, e: [b for b in busy if b[0] < e and b[1] > s])
    s = gcal.free_slots(1, now=now)
    assert s[0] == day.replace(hour=14, minute=30)                            # окно слотов с 14:00: 14:00 — вплотную к 13:30–14:00, нужен перерыв
    monkeypatch.setattr(gcal, "connected", lambda: True)
    with pytest.raises(ValueError):
        gcal.book(day.replace(hour=14, minute=0), "t", "d")                   # вплотную к 13:30–14:00
    monkeypatch.setattr(gcal, "_token", lambda: "x")

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"htmlLink": "https://cal/ev"}
    monkeypatch.setattr(gcal.requests, "post", lambda *a, **k: R())
    assert gcal.book(day.replace(hour=14, minute=30), "t", "d")["link"] == "https://cal/ev"


def test_interview_invite_falls_back_to_message(monkeypatch):
    """Отклик уже в «Собеседовании» (перенос): hh.ru отклонил смену статуса → приглашение уходит сообщением."""
    import hh
    hh.init(main.db)
    with main.db() as c:
        c.execute(main.SCHEMA)
        c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, answers, booked, created_at, updated_at) VALUES (?,?,?,?,?,?,0,0)",
                  ("rs", 901, "М", "booked", '{"fio": "Хмара Даниил Андреевич"}', '{"start": "2026-12-09T14:30:00+03:00"}'))
        c.execute("INSERT OR REPLACE INTO hh_seen VALUES ('n901', 901, 0, 'сообщение отправлено')")
    calls = []

    def fake(db, method, path, **kw):
        calls.append((method, path))
        if method == "PUT":
            raise RuntimeError("hh.ru PUT: 403 wrong_state")
        return {}
    monkeypatch.setattr(hh, "SEND", True)
    monkeypatch.setattr(hh, "call", fake)
    msg = main.hh_interview("rs")
    assert calls == [("PUT", "/negotiations/interview/n901"), ("POST", "/negotiations/n901/messages")]
    assert "отправлено приглашение" in msg and "09.12.2026 в 14:30" in msg
    assert main.hh_interview("rs") is None                                        # повторно не шлём


def test_score_clamped():
    raw = '{"scores": {"secretary": 99, "contact": 8, "needs": 15, "presentation": 6, "objections": 12, "next_step": 10, "tone": 9}, "summary": "ok"}'
    with mock.patch("roleplay._chat", return_value="ответ:\n" + raw):
        r = roleplay.score([{"role": "client", "text": "Алло"}, {"role": "candidate", "text": "Здравствуйте"}])
    assert r["scores"]["secretary"] == 15 and r["total"] == 15 + 8 + 15 + 6 + 12 + 10 + 9


def test_reply_end_marker():
    with mock.patch("roleplay._chat", return_value="Договорились, жду расчёт.\n[КОНЕЦ]"):
        text, done = roleplay.reply([{"role": "client", "text": "Алло"}, {"role": "candidate", "text": "..."}])
    assert done and "[КОНЕЦ]" not in text


def test_finish_moves_everyone_to_rp_stage(monkeypatch):
    """Все, кто завершил звонок, — на «РОЛЕВОЙ ЗВОНОК ПРОЙДЕН»; на «ПРИГЛАШЁН» — только набравшие порог."""
    with main.db() as c:
        c.execute(main.SCHEMA)
    for total, want in ((main.PASS_SCORE - 1, [main.ST["rp_ok"]]), (main.PASS_SCORE, [main.ST["rp_ok"], main.ST["invited"]])):
        moves = []
        monkeypatch.setattr(main, "lead_patch", lambda lid, status=None, fields=None, name=None: moves.append(status))
        monkeypatch.setattr(main, "note", lambda *a: None)
        monkeypatch.setattr(main, "save", lambda *a, **k: None)
        monkeypatch.setattr(main, "get", lambda t: {"status": "done", "vacancy": "", "chat": [], "slots": [], "booked": None})
        monkeypatch.setattr(main.gcal, "free_slots", lambda *a, **k: [])
        scores = {k: 0 for k in roleplay.WEIGHTS}
        monkeypatch.setattr(main.roleplay, "score", lambda chat: {"scores": scores, "total": total, "summary": "s"})
        main.finish("tok", {"lead_id": 1, "chat": []})
        assert moves == want, (total, moves)


def test_first_name_any_order():
    assert main.first_name("Кочкин Антон Михайлович") == "Антон"
    assert main.first_name("Денис Юрьевич Дорошенко") == "Денис"
    assert main.first_name("Паршина Юлия Николаевна") == "Юлия"
    assert main.first_name("Иванов Иван") == "Иван"
    assert main.first_name("") == ""


def test_manual_invite_from_crm_stage(monkeypatch):
    """Сделку ниже порога вручную перенесли на «ПРИГЛАШЁН» → выбор времени и сообщение в hh.ru, один раз."""
    import hh
    hh.init(main.db)
    with main.db() as c:
        c.execute(main.SCHEMA)
        c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, answers, result, created_at, updated_at) VALUES (?,?,?,?,?,?,0,0)",
                  ("inv", 501, "Менеджер", "done_low", '{"fio": "Кочкин Антон Михайлович"}', '{"total": 40}'))
        c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, created_at, updated_at) VALUES ('stay', 502, 'М', 'done_low', 0, 0)")
        c.execute("INSERT OR REPLACE INTO hh_seen VALUES ('n501', 501, 0, 'сообщение отправлено')")

    class FakeAmo:
        def _paginate(self, path, params, key):
            return [{"id": 501, "pipeline_id": main.PIPE, "status_id": main.ST["invited"]},
                    {"id": 502, "pipeline_id": main.PIPE, "status_id": main.ST["rp_ok"]}]
    sent, notes = [], []
    monkeypatch.setattr(main, "amo", lambda: FakeAmo())
    monkeypatch.setattr(main, "note", lambda lid, text: notes.append((lid, text)))
    monkeypatch.setattr(main.gcal, "free_slots", lambda *a, **k: [datetime(2026, 12, 8, 11, 0, tzinfo=gcal.TZ)])
    monkeypatch.setattr(hh, "SEND", True)
    monkeypatch.setattr(hh, "call", lambda db, m, path, **kw: sent.append((m, path, kw["data"]["message"])) or {})

    assert main.manual_invites() == 1
    c = main.get("inv")
    assert c["status"] == "slots" and c["slots"] == ["2026-12-08T11:00:00+03:00"]
    assert main.get("stay")["status"] == "done_low"                     # не перенесли — не трогаем
    assert len(sent) == 1 and sent[0][1] == "/negotiations/n501/messages"
    assert "Здравствуйте, Антон!" in sent[0][2] and "/c/inv" in sent[0][2]
    assert notes[0][0] == 501 and "вручную" in notes[0][1] and "40/100" in notes[0][1]
    assert main.manual_invites() == 0 and len(sent) == 1                # второй раз не пишем


def test_book_sends_meet_link_and_hh_interview(monkeypatch):
    """Запись на время: ссылка на встречу в календаре (место и описание), отклик hh.ru → «Собеседование» с ссылкой, один раз."""
    import asyncio
    import hh
    hh.init(main.db)
    with main.db() as c:
        c.execute(main.SCHEMA)
        c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, answers, result, slots, created_at, updated_at) VALUES (?,?,?,?,?,?,?,0,0)",
                  ("bk", 601, "Менеджер", "slots", '{"fio": "Фомина Лариса Александровна"}', '{"total": 70}', '["2026-12-08T11:00:00+03:00"]'))
        c.execute("INSERT OR REPLACE INTO hh_seen VALUES ('n601', 601, 0, 'сообщение отправлено')")
    cal, sent, notes = [], [], []

    class FakeAmo:
        def _req(self, *a, **k):
            return {}
    monkeypatch.setattr(main, "amo", lambda: FakeAmo())
    monkeypatch.setattr(main, "lead_patch", lambda *a, **k: None)
    monkeypatch.setattr(main, "note", lambda lid, text: notes.append(text))
    monkeypatch.setattr(main.gcal, "book", lambda start, title, desc, location=None, counts=None: cal.append((desc.replace("{meet}", main.MEET_URL), main.MEET_URL)) or {"link": "https://cal/ev", "cal": "", "name": "", "meet": main.MEET_URL})
    monkeypatch.setattr(hh, "SEND", True)
    monkeypatch.setattr(hh, "call", lambda db, m, path, **kw: sent.append((m, path, kw["data"]["message"])) or {})

    class Req:
        async def json(self):
            return {"slot": "2026-12-08T11:00:00+03:00"}
    out = asyncio.run(main.book("bk", Req()))
    assert out["status"] == "booked" and out["meet"] == main.MEET_URL
    assert cal[0][1] == main.MEET_URL and main.MEET_URL in cal[0][0]
    assert sent == [("PUT", "/negotiations/interview/n601", sent[0][2])]
    assert "Лариса" in sent[0][2] and "08.12.2026 в 11:00" in sent[0][2] and main.MEET_URL in sent[0][2]
    assert any("«Собеседование»" in n for n in notes) and any(main.MEET_URL in n for n in notes)
    assert main.hh_interview("bk") is None and len(sent) == 1             # повторно не отправляем


def test_retry_roleplay_from_crm_stage(monkeypatch):
    """Сделку ниже порога перенесли на «ПОВТОРНАЯ РОЛЕВАЯ ИГРА» → разговор заново, анкета сохраняется, сообщение в hh.ru один раз.
    На «АНКЕТА ПРОЙДЕНА» повтор не запускается."""
    import hh
    hh.init(main.db)
    with main.db() as c:
        c.execute(main.SCHEMA)
        c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, answers, chat, result, created_at, updated_at) VALUES (?,?,?,?,?,?,?,0,0)",
                  ("rt", 701, "Менеджер", "done_low", '{"fio": "Паршина Юлия Николаевна", "phone": "+79000000000"}',
                   '[{"role": "client", "text": "Алло"}, {"role": "candidate", "text": "Здравствуйте"}]', '{"total": 22}'))
        c.execute("INSERT OR REPLACE INTO hh_seen VALUES ('n701', 701, 0, 'сообщение отправлено')")
        c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, created_at, updated_at) VALUES ('fo', 702, 'М', 'done_low', 0, 0)")

    class FakeAmo:
        def _paginate(self, path, params, key):
            return [{"id": 701, "pipeline_id": main.PIPE, "status_id": main.ST["retry"]},
                    {"id": 702, "pipeline_id": main.PIPE, "status_id": main.ST["form_ok"]}]
    sent, notes = [], []
    monkeypatch.setattr(main, "amo", lambda: FakeAmo())
    monkeypatch.setattr(main, "note", lambda lid, text: notes.append((lid, text)))
    monkeypatch.setattr(hh, "SEND", True)
    monkeypatch.setattr(hh, "call", lambda db, m, path, **kw: sent.append((m, path, kw["data"]["message"])) or {})

    assert main.manual_invites() == 1
    c = main.get("rt")
    assert c["status"] == "roleplay" and c["result"] is None
    assert c["chat"] == [{"role": "client", "text": roleplay.FIRST_LINE}]          # разговор с начала
    assert c["answers"]["fio"] == "Паршина Юлия Николаевна"                         # анкета не сбрасывается
    assert sent == [("POST", "/negotiations/n701/messages", sent[0][2])]
    assert "Юлия" in sent[0][2] and "повторную попытку" in sent[0][2] and "/c/rt" in sent[0][2]
    assert "22/100" in notes[0][1] and "очищены" in notes[0][1]
    assert main.get("fo")["status"] == "done_low"                                    # «АНКЕТА ПРОЙДЕНА» — не трогаем
    assert main.manual_invites() == 0 and len(sent) == 1                             # повторно не пишем


def test_hidden_contacts_and_poll_keeps_going(monkeypatch):
    """Отклик без телефона и почты: контакт без пустого списка полей; сбой одного отклика не останавливает опрос."""
    bodies = []

    class FakeAmo:
        def _req(self, method, path, **kw):
            bodies.append((method, path, kw.get("json")))
            return [{"id": 900}] if path == "/leads/complex" else {}
    monkeypatch.setattr(main, "amo", lambda: FakeAmo())
    monkeypatch.setattr(main, "note", lambda *a: None)
    with main.db() as c:
        c.execute(main.SCHEMA)
    r = main.hh_create("Менеджер", "Кандидат hh.ru", "", "note", "", "")
    contact = bodies[0][2][0]["_embedded"]["contacts"][0]
    assert r["lead_id"] == 900 and "custom_fields_values" not in contact

    import hh
    hh.init(main.db)
    hh._save_auth(main.db, access="t", refresh="r", expires_at=9999999999, employer_id="1", connected_at=0)
    items = [{"id": "bad", "created_at": "2099-01-01T10:00:00+0300", "resume": {"first_name": "Плохой"}},
             {"id": "good", "created_at": "2099-01-01T10:01:00+0300", "resume": {"first_name": "Хороший"}}]

    def fake_call(db, method, path, **kw):
        if path.endswith("/vacancies/active"):
            return {"items": [{"id": "10", "name": "Менеджер"}]}
        if path == "/negotiations/response":
            return {"items": items, "pages": 1}
        return {}
    monkeypatch.setattr(hh, "call", fake_call)
    monkeypatch.setattr(hh, "SEND", False)
    made = []

    def create(vac, name, url, note, phone, email):
        if name == "Плохой":
            raise RuntimeError("amoCRM 400")
        made.append(name)
        return {"lead_id": 5, "token": "tok", "link": "https://x/c/tok", "note": lambda t: None}
    assert hh.poll(main.db, create, lambda *a: None) == 1 and made == ["Хороший"]
    with main.db() as c:
        assert c.execute("SELECT 1 FROM hh_seen WHERE nid='bad'").fetchone() is None      # повторим в следующий раз


def test_form_knockout_sends_hh_rejection(monkeypatch):
    """Отсеян анкетой: сделка закрыта, отклик hh.ru → «Не подходит» с вежливым отказом; прошедших анкету не трогаем."""
    import asyncio
    import hh
    hh.init(main.db)
    with main.db() as c:
        c.execute(main.SCHEMA)
        for tok, lid in (("ko", 801), ("ok", 802)):
            c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, created_at, updated_at) VALUES (?,?,?,?,0,0)",
                      (tok, lid, "Менеджер по продажам", "sent"))
            c.execute("INSERT OR REPLACE INTO hh_seen VALUES (?,?,0,'сообщение отправлено')", (f"n{lid}", lid))

    class FakeAmo:
        def _req(self, method, path, **kw):
            return {"_embedded": {"contacts": [{"id": 1}]}} if method == "GET" else {}
    sent, notes, moves = [], [], []
    monkeypatch.setattr(main, "amo", lambda: FakeAmo())
    monkeypatch.setattr(main, "note", lambda lid, text: notes.append(text))
    monkeypatch.setattr(main, "lead_patch", lambda lid, status=None, **k: moves.append((lid, status)))
    monkeypatch.setattr(hh, "SEND", True)
    monkeypatch.setattr(hh, "call", lambda db, m, path, **kw: sent.append((m, path, kw["data"]["message"])) or {})

    class Req:
        def __init__(self, b):
            self.b = b

        async def json(self):
            return self.b
    out = asyncio.run(main.form("ko", Req({**GOOD, "fio": "Дорошенко Денис Юрьевич", "calls40": "нет"})))
    assert out == {"status": "rejected"} and (801, main.ST["lost"]) in moves
    assert sent == [("PUT", "/negotiations/discard_by_employer/n801", sent[0][2])]
    assert "Денис" in sent[0][2] and "Менеджер по продажам" in sent[0][2]
    assert any("«Не подходит»" in n for n in notes)
    asyncio.run(main.form("ok", Req(GOOD)))
    assert len(sent) == 1                                                            # прошёл анкету — отказ не шлём


def _rej_setup(monkeypatch, rows, leads):
    """Общая подготовка для тестов отказов: кандидаты (token, lead, status, age_h, idle_h), сделки amoCRM, перехват hh.ru."""
    import hh
    hh.init(main.db)
    now = int(__import__("time").time())
    with main.db() as c:
        c.execute(main.SCHEMA)
        c.execute(main.REJ_SCHEMA)
        c.execute(main.FORM_SCHEMA)
        c.execute("DELETE FROM candidates")
        c.execute("DELETE FROM hh_rejected")
        c.execute("DELETE FROM hh_form")
        for tok, lid, st, age, idle in rows:
            c.execute("INSERT INTO candidates (token, lead_id, vacancy, status, answers, result, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                      (tok, lid, "Менеджер", st, '{"fio": "Иванов Пётр Сергеевич"}', '{"total": 40}', now - age * 3600, now - idle * 3600))
            c.execute("INSERT OR REPLACE INTO hh_seen VALUES (?,?,0,'сообщение отправлено')", (f"n{lid}", lid))

    class FakeAmo:
        def _paginate(self, path, params, key):
            ids = params["filter[id][]"]
            return [l for l in leads if l["id"] in ids]
    sent, notes, patches = [], [], []
    monkeypatch.setattr(main, "amo", lambda: FakeAmo())
    monkeypatch.setattr(main, "note", lambda lid, text: notes.append((lid, text)))
    monkeypatch.setattr(main, "lead_patch", lambda lid, status=None, **k: patches.append((lid, status)))
    monkeypatch.setattr(main, "_rej_since", lambda: now - 1000 * 3600)
    monkeypatch.setattr(hh, "SEND", True)
    monkeypatch.setattr(hh, "call", lambda db, m, path, **kw: sent.append((m, path, kw["data"]["message"])) or {})
    return sent, notes, patches, now


def test_manual_rejection_after_roleplay(monkeypatch):
    """Руководитель закрыл карточку после ролевки (балл ниже порога) → отказ в hh.ru один раз; другие закрытия не трогаем."""
    P = main.PIPE
    leads = [{"id": 1001, "pipeline_id": P, "status_id": main.ST["lost"], "closed_at": 2 ** 31},       # закрыта руководителем
             {"id": 1002, "pipeline_id": P, "status_id": main.ST["rp_ok"], "closed_at": None},          # ещё на этапе
             {"id": 1003, "pipeline_id": P, "status_id": main.ST["lost"], "closed_at": 1}]              # закрыта давно, до запуска
    sent, notes, _, now = _rej_setup(monkeypatch, [("a", 1001, "done_low", 30, 30), ("b", 1002, "done_low", 30, 30), ("c", 1003, "done_low", 30, 30)], leads)
    assert main.manual_rejections() == 1
    assert [s[1] for s in sent] == ["/negotiations/discard_by_employer/n1001"]
    assert "Иван" not in sent[0][2] and "Пётр" in sent[0][2] and "ролевой звонок" in sent[0][2]
    assert notes[0][0] == 1001 and "40/100" in notes[0][1]
    assert main.manual_rejections() == 0 and len(sent) == 1                                               # повторно не шлём


def test_stale_rejection_after_24h(monkeypatch):
    """Не завершил отбор за 24 ч → сделка закрыта и отказ; свежих, активных, перенесённых руководителем и повтор — не трогаем."""
    P = main.PIPE
    leads = [{"id": 2001, "pipeline_id": P, "status_id": main.ST["sent"]},      # ссылка отправлена, анкеты нет, 25 ч
             {"id": 2002, "pipeline_id": P, "status_id": main.ST["form_ok"]},   # анкета есть, ролевка не закончена, 26 ч
             {"id": 2003, "pipeline_id": P, "status_id": main.ST["sent"]},      # 5 ч — рано
             {"id": 2004, "pipeline_id": P, "status_id": main.ST["form_ok"]},   # 30 ч, но писал 20 минут назад
             {"id": 2005, "pipeline_id": P, "status_id": main.ST["retry"]},     # руководитель дал повторную попытку
             {"id": 2006, "pipeline_id": P, "status_id": main.ST["invited"]}]   # руководитель пригласил вручную
    rows = [("t1", 2001, "sent", 25, 25), ("t2", 2002, "roleplay", 26, 6), ("t3", 2003, "sent", 5, 5), ("t4", 2004, "roleplay", 30, 0.3),
            ("t5", 2005, "roleplay", 80, 0.5 + 3), ("t6", 2006, "sent", 40, 40)]
    sent, notes, patches, now = _rej_setup(monkeypatch, rows, leads)
    main._form_done(2002, now - 25 * 3600)                                 # анкета заполнена 25 ч назад → отказ
    main._form_done(2004, now - 26 * 3600)
    assert main.stale_rejections() == 2
    assert {int(s[1].rsplit("/n", 1)[1]) for s in sent} == {2001, 2002}
    assert {p[0] for p in patches} == {2001, 2002} and all(p[1] == main.ST["lost"] for p in patches)
    assert main.get("t1")["status"] == "rejected" and main.get("t2")["status"] == "rejected"
    for tok in ("t3", "t4", "t5", "t6"):                                   # рано / активен / повтор / приглашён — без изменений
        assert main.get(tok)["status"] in ("sent", "roleplay")
    assert "не заполнил анкету" in notes[0][1] and "в течение суток" in sent[0][2]
    assert main.stale_rejections() == 0 and len(sent) == 2                 # повторно не шлём


def test_stale_counts_from_form_time(monkeypatch):
    """Ссылка 40 ч назад, анкета заполнена 10 ч назад, ролевка не закончена → ещё рано; после 24 ч с анкеты — отказ."""
    P = main.PIPE
    sent, notes, patches, now = _rej_setup(monkeypatch, [("f1", 3001, "roleplay", 40, 9)],
                                           [{"id": 3001, "pipeline_id": P, "status_id": main.ST["form_ok"]}])
    main._form_done(3001, now - 10 * 3600)
    assert main.stale_rejections() == 0 and not sent
    main._form_done(3001, now - 24 * 3600 - 60)
    assert main.stale_rejections() == 1 and "/n3001" in sent[0][1]


def test_hh_candidate_from_response_and_poll(monkeypatch):
    import hh
    item = {"id": "777", "created_at": "2099-01-01T10:00:00+0300",
            "resume": {"first_name": "Иван", "last_name": "Петров", "middle_name": "Сергеевич", "alternate_url": "https://hh.ru/resume/abc",
                       "contact": [{"type": {"id": "cell"}, "value": {"formatted": "+7 (900) 111-22-33"}},
                                   {"type": {"id": "email"}, "value": "ivan@example.com"}]}}
    p = hh.candidate_from(item)
    assert p == {"name": "Петров Иван Сергеевич", "first": "Иван", "resume_url": "https://hh.ru/resume/abc",
                 "phone": "+7 (900) 111-22-33", "email": "ivan@example.com"}
    hh.init(main.db)
    hh._save_auth(main.db, access="t", refresh="r", expires_at=9999999999, employer_id="1", connected_at=0)
    calls = []
    def fake_call(db, method, path, **kw):
        calls.append((method, path))
        if path.endswith("/vacancies/active"):
            return {"items": [{"id": "10", "name": "Менеджер по продажам"}]}
        if path == "/negotiations/response":
            return {"items": [item], "pages": 1}
        return {}
    monkeypatch.setattr(hh, "call", fake_call)
    monkeypatch.setattr(hh, "SEND", False)
    made, notes = [], []
    def create(vac, name, url, note, phone, email):
        made.append((vac, name, phone))
        return {"lead_id": 5, "token": "tok", "link": "https://x/c/tok", "note": notes.append}
    assert hh.poll(main.db, create, lambda *a: None) == 1
    assert made == [("Менеджер по продажам", "Петров Иван Сергеевич", "+7 (900) 111-22-33")]
    assert "https://x/c/tok" in notes[0] and "Иван" in notes[0]
    assert not any(m == "POST" for m, _ in calls)          # HH_SEND=0 — сообщение не отправляется
    assert hh.poll(main.db, create, lambda *a: None) == 0  # повторно тот же отклик не берём


def test_repeat_applicant_not_rejected(monkeypatch):
    """Тот же человек откликнулся повторно и прошёл отбор по другой сделке → старую сделку закрываем без отказа в hh.ru,
    а на новый отклик ссылку не шлём."""
    P = main.PIPE
    rows = [("d1", 4001, "sent", 30, 30), ("d2", 4002, "booked", 20, 1)]
    leads = [{"id": 4001, "pipeline_id": P, "status_id": main.ST["sent"]}]
    sent, notes, patches, now = _rej_setup(monkeypatch, rows, leads)
    main.set_person(4001, "", "Бычков Виталий Сергеевич — Менеджер по продажам")
    main.set_person(4002, "https://hh.ru/resume/0123456789abcdef0123456789", "Бычков  Виталий Сергеевич")
    assert main.progressed_twin(4001) == 4002
    assert main.stale_rejections() == 0 and not sent
    assert patches == [(4001, main.ST["lost"])] and "Повторный отклик" in notes[-1][1]
    assert main.stale_rejections() == 0                                      # помечена — больше не проверяем
    called = []
    monkeypatch.setattr(main, "create_candidate", lambda *a, **k: called.append(a))
    r = main.hh_create("Менеджер", "Бычков Виталий Сергеевич", "https://hh.ru/resume/0123456789abcdef0123456789", "отклик", "", "")
    assert r["dup"] and r["lead_id"] == 4002 and not called
    main.hh_create("Менеджер", "Другой Человек", "", "отклик", "", "")
    assert called



def test_two_interviewers_split(monkeypatch):
    """Два календаря: слот свободен, если свободен хоть один; бронь — тому, кто свободен / у кого меньше интервью."""
    import importlib
    monkeypatch.setenv("INTERVIEWERS", "Григорий|g@x|14-17|https://t/g;Анастасия|a@x|14-17|https://t/a")
    import gcal as G
    importlib.reload(G)
    try:
        day = datetime(2026, 12, 8, tzinfo=G.TZ)
        busy = {"g@x": [(day.replace(hour=13, minute=30), day.replace(hour=17))], "a@x": []}   # Григорий занят весь день
        monkeypatch.setattr(G, "connected", lambda: True)
        monkeypatch.setattr(G, "_busy_all", lambda s, e: {k: [b for b in v if b[0] < e and b[1] > s] for k, v in busy.items()})
        s = G.free_slots(1, now=datetime(2026, 12, 7, 20, 0, tzinfo=G.TZ))
        assert s and s[0] == day.replace(hour=14)                       # свободна Анастасия
        s2 = G.free_slots(1, now=datetime(2026, 12, 7, 20, 0, tzinfo=G.TZ), taken=[(day.replace(hour=14), "a@x")])
        assert s2[0] == day.replace(hour=15)                            # её 14:00 уже занято нашей записью
        monkeypatch.setattr(G, "_token", lambda: "x")
        sent = []
        class R:
            def raise_for_status(self): pass
            def json(self): return {"htmlLink": "https://cal/ev"}
        monkeypatch.setattr(G.requests, "post", lambda url, **k: sent.append((url, k["json"])) or R())
        b = G.book(day.replace(hour=14), "t", "Ссылка: {meet}")
        assert b["cal"] == "a@x" and b["meet"] == "https://t/a" and "a@x" in sent[-1][0] and "https://t/a" in sent[-1][1]["description"]
        busy["g@x"] = []                                                 # оба свободны → кому меньше интервью
        b = G.book(day.replace(hour=15), "t", "d", counts={"g@x": 3, "a@x": 1})
        assert b["name"] == "Анастасия"
        b = G.book(day.replace(hour=15), "t", "d", counts={"g@x": 0, "a@x": 1})
        assert b["name"] == "Григорий"
    finally:
        monkeypatch.delenv("INTERVIEWERS")
        importlib.reload(G)



def test_interviewer_lunch_break():
    import gcal as G
    iv = {"name": "А", "cal": "a", "hours": G._hours("11-16:30"), "breaks": G._breaks("11-16:30/13-14"), "meet": ""}
    d = datetime(2026, 12, 8, tzinfo=G.TZ)
    gap = __import__("datetime").timedelta(minutes=30)
    assert G._free(iv, d.replace(hour=11), [], gap)
    assert G._free(iv, d.replace(hour=12, minute=30), [], gap)          # 12:30–13:00 — до обеда
    assert not G._free(iv, d.replace(hour=13), [], gap)                  # обед
    assert not G._free(iv, d.replace(hour=13, minute=30), [], gap)
    assert G._free(iv, d.replace(hour=14), [], gap)
    assert G._free(iv, d.replace(hour=16), [], gap)                      # 16:00 включительно (до 16:30)
    assert not G._free(iv, d.replace(hour=16, minute=30), [], gap)
    from datetime import time as T
    assert G._hours("11-16:30/13-14") == (T(11), T(16, 30)) and G._breaks("11-16:30/13-14") == [(T(13), T(14))] and G._breaks("14-17") == []
