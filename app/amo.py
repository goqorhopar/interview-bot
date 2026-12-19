"""Минимальный клиент amoCRM API v4 (долгосрочный токен)."""
import logging
import time

import requests

log = logging.getLogger(__name__)
CLOSED_STATUSES = {142, 143}
CALL_ENTITIES = ("leads", "contacts", "companies")


class AmoError(Exception):
    pass


class Amo:
    def __init__(self, subdomain, token, domain="amocrm.ru"):
        if not subdomain or not token:
            raise AmoError("Не заданы AMO_SUBDOMAIN и AMO_TOKEN в .env")
        self.base = f"https://{subdomain}.{domain}/api/v4"
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}"})
        self._last = 0.0
        self._users = None

    def _req(self, method, path, **kw):
        for attempt in range(5):
            wait = 0.17 - (time.time() - self._last)   # не больше ~6 запросов/сек
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            try:
                r = self.s.request(method, self.base + path, timeout=60, **kw)
            except requests.RequestException as e:
                log.warning("amoCRM: %s, повтор", e)
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 204:
                return {}
            if r.status_code == 401:
                raise AmoError("amoCRM: токен недействителен или истёк (401)")
            if r.status_code >= 400:
                raise AmoError(f"{method} {path} → {r.status_code}: {r.text[:500]}")
            return r.json() if r.content else {}
        raise AmoError(f"{method} {path}: amoCRM не отвечает")

    def _paginate(self, path, params, key):
        page = 1
        while True:
            data = self._req("GET", path, params={**params, "page": page, "limit": 250})
            items = (data.get("_embedded") or {}).get(key) or []
            yield from items
            if not items or not (data.get("_links") or {}).get("next"):
                break
            page += 1

    # --- чтение ---
    def call_notes(self, since_ts):
        """Все примечания-звонки (входящие/исходящие), изменённые после since_ts."""
        params = {"filter[note_type][]": ["call_in", "call_out"],
                  "filter[updated_at][from]": int(since_ts)}
        for entity in CALL_ENTITIES:
            for note in self._paginate(f"/{entity}/notes", params, "notes"):
                yield entity, note

    def lead_for(self, entity, entity_id):
        """Сделка, к которой относится звонок: открытая и самая свежая."""
        if entity == "leads":
            return entity_id
        data = self._req("GET", f"/{entity}/{entity_id}", params={"with": "leads"})
        ids = [l["id"] for l in (data.get("_embedded") or {}).get("leads", [])]
        if not ids:
            return None
        leads = list(self._paginate("/leads", {"filter[id][]": ids}, "leads"))
        pool = [l for l in leads if l.get("status_id") not in CLOSED_STATUSES] or leads
        return max(pool, key=lambda l: l.get("updated_at") or 0)["id"] if pool else None

    def prior_calls(self, entity, entity_id, before_ts):
        """Сколько звонков было с этим клиентом до указанного момента (до 50)."""
        try:
            data = self._req("GET", f"/{entity}/{entity_id}/notes",
                             params={"filter[note_type][]": ["call_in", "call_out"], "limit": 50})
        except AmoError:
            return None
        notes = (data.get("_embedded") or {}).get("notes") or []
        return sum(1 for n in notes if (n.get("created_at") or 0) < before_ts
                   and int((n.get("params") or {}).get("duration") or 0) > 0)

    def get_note(self, entity, entity_id, note_id):
        """Одно примечание по ID (нужно, чтобы взять свежую ссылку на запись звонка)."""
        return self._req("GET", f"/{entity}/{entity_id}/notes/{int(note_id)}")

    def calls_of(self, entity, entity_id):
        """Последние звонки по клиенту: [(id, начало, длительность)] — чтобы увидеть перезвон."""
        try:
            data = self._req("GET", f"/{entity}/{entity_id}/notes",
                             params={"filter[note_type][]": ["call_in", "call_out"], "limit": 50,
                                     "order[updated_at]": "desc"})
        except AmoError as e:
            log.warning("Звонки клиента не получены: %s", e)
            return []
        notes = (data.get("_embedded") or {}).get("notes") or []
        return [(n["id"], n.get("created_at") or 0, int((n.get("params") or {}).get("duration") or 0))
                for n in notes]

    def get_lead(self, lead_id):
        return self._req("GET", f"/leads/{lead_id}")

    def users(self):
        if self._users is None:
            try:
                self._users = {u["id"]: u.get("name") or str(u["id"])
                               for u in self._paginate("/users", {}, "users")}
            except AmoError as e:
                log.warning("Не удалось получить список пользователей: %s", e)
                self._users = {}
        return self._users

    def lead_fields(self):
        return list(self._paginate("/leads/custom_fields", {}, "custom_fields"))

    # --- запись ---
    def add_note(self, entity, entity_id, text):
        """Создать примечание. Возвращает его ID, чтобы потом можно было обновить текст."""
        d = self._req("POST", f"/{entity}/{entity_id}/notes",
                      json=[{"note_type": "common", "params": {"text": text}}])
        notes = (d.get("_embedded") or {}).get("notes") or []
        return notes[0]["id"] if notes else None

    def update_note(self, entity, entity_id, note_id, text):
        """Переписать текст уже существующего примечания — без создания второго."""
        self._req("PATCH", f"/{entity}/{entity_id}/notes",
                  json=[{"id": int(note_id), "note_type": "common", "params": {"text": text}}])

    def update_lead(self, lead_id, fields=None, tags=None):
        body = {}
        if fields:
            body["custom_fields_values"] = [
                {"field_id": fid, "values": [{"value": val}]} for fid, val in fields.items()]
        if tags:
            body["tags_to_add"] = [{"name": t} for t in tags]
        if body:
            self._req("PATCH", f"/leads/{lead_id}", json=body)

    def create_task(self, lead_id, user_id, text, hours=24):
        self._req("POST", "/tasks", json=[{
            "text": text, "complete_till": int(time.time()) + hours * 3600,
            "entity_id": lead_id, "entity_type": "leads",
            "responsible_user_id": user_id, "task_type_id": 1}])


def lead_field_values(lead):
    """{field_id: значение} для заполненных полей сделки."""
    out = {}
    for f in lead.get("custom_fields_values") or []:
        vals = f.get("values") or []
        if vals and vals[0].get("value") not in (None, ""):
            out[f["field_id"]] = vals[0]["value"]
    return out
