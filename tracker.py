#!/usr/bin/env python3
"""Следит за появлением свободных мест на поезда УТЙ (eticket.uzrailpass.uz).

Опрашивает POST /api/v3/handbook/trains/list и сообщает, когда у отслеживаемых
поездов меняется наличие мест. Только стандартная библиотека, Python 3.9+.

Куда идут уведомления (каналы включаются переменными окружения):
  всегда          — stdout (лог Actions)
  Telegram        — все изменения с подробностями: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
  ntfy            — тревога только когда появились места: NTFY_TOPIC (и NTFY_SERVER, по умолчанию https://ntfy.sh)
Если доставка не удалась, состояние поездки не сохраняется и уведомление повторится в следующий запуск.

Режимы:
    python3 tracker.py --config trips.json                     # все поездки из конфига, один проход
    python3 tracker.py --from toshkent --to nukus --date 2026-12-26 [--once]
    python3 tracker.py --test-alert                            # тестовое сообщение в Telegram и тревога в ntfy
    python3 tracker.py --telegram-chats                        # показать chat_id тех, кто написал боту
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

API_URL = "https://eticket.uzrailpass.uz/api/v3/handbook/trains/list"

# Коды станций, проверенные на сайте. Остальные можно передать числом.
STATIONS = {
    "toshkent": "2900000",
    "tashkent": "2900000",
    "ташкент": "2900000",
    "nukus": "2900970",
    "нукус": "2900970",
}

MIN_INTERVAL = 60  # не чаще раза в минуту: лимиты API неизвестны


class DeliveryError(RuntimeError):
    """Не удалось доставить уведомление хотя бы в один настроенный канал."""


class Maintenance(RuntimeError):
    """Технический перерыв на сайте (ежедневно около 02:10–02:45): API отвечает 424. Не ошибка."""


FETCH_ERRORS = (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError)


def log(text: str) -> None:
    """Служебные сообщения: в лог, не в уведомления."""
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {text}", file=sys.stderr, flush=True)


# ---------- HTTP ----------

def post_json(url: str, data: dict, headers: dict | None = None, timeout: float = 20) -> dict:
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        **(headers or {}),
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def http_error_text(e: Exception) -> str:
    """Текст ошибки без URL (в URL Telegram лежит токен бота)."""
    if isinstance(e, urllib.error.HTTPError):
        detail = ""
        try:
            detail = json.loads(e.read() or b"{}").get("description") or ""
        except (ValueError, OSError):
            pass
        return f"HTTP {e.code}{': ' + detail if detail else ''}"
    if isinstance(e, urllib.error.URLError):
        return f"сеть: {e.reason}"
    return str(e)


# ---------- уведомления ----------

@dataclass
class Event:
    text: str
    alarm: bool = False  # будить: появились места
    time: str = ""       # время отправления поезда (ЧЧ:ММ) для заголовка; пусто — событие не про поезд


def env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def send_telegram(token: str, chat_id: str, text: str) -> None:
    resp = post_json(f"https://api.telegram.org/bot{token}/sendMessage", {
        "chat_id": chat_id,
        "text": text[:4096],
        "disable_web_page_preview": True,
    })
    if not resp.get("ok"):
        raise DeliveryError(f"Telegram: {resp.get('description', resp)}")


def send_ntfy(server: str, topic: str, title: str, text: str) -> None:
    # JSON-публикация: в HTTP-заголовках (Title) кириллица не проходит
    post_json(server.rstrip("/"), {
        "topic": topic,
        "title": title,
        "message": text,
        "priority": 5,  # max: с «Keep alerting» звонит, пока не смахнёшь
        "tags": ["rotating_light"],
        # Ни "click", ни кнопок: нажатие на пуш открывает приложение ntfy, и это гасит звон.
        # С "click" открывался сайт, а тревога звенела дальше; с кнопкой "view" пуш не приходил вовсе.
    })


def deliver(title: str, events: list[Event]) -> None:
    """Лог + Telegram (всё) + ntfy (только тревоги). DeliveryError, если какой-то канал не сработал."""
    body = "\n".join(e.text for e in events)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {title}\n{body}", flush=True)

    failures = []
    tg_token, tg_chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        try:
            send_telegram(tg_token, tg_chat, f"{title}\n{body}")
        except (urllib.error.URLError, OSError, ValueError, DeliveryError) as e:
            failures.append(f"Telegram: {http_error_text(e)}")
    elif tg_token or tg_chat:
        log("Telegram не настроен до конца: нужны и TELEGRAM_BOT_TOKEN, и TELEGRAM_CHAT_ID")

    alarms = [e.text for e in events if e.alarm]
    topic = env("NTFY_TOPIC")
    if alarms and topic:
        try:
            send_ntfy(env("NTFY_SERVER") or "https://ntfy.sh", topic, title, "\n".join(alarms))
        except (urllib.error.URLError, OSError, ValueError) as e:
            failures.append(f"ntfy: {http_error_text(e)}")

    if failures:
        raise DeliveryError("; ".join(failures))


# ---------- API поиска ----------

def fetch_trains(dep: str, arv: str, date: dt.date, lang: str) -> list[dict]:
    try:
        payload = post_json(API_URL, {
            "directions": {"forward": {
                "date": date.isoformat(),
                "depStationCode": dep,
                "arvStationCode": arv,
            }},
            "routeType": "INTERCITY",
        }, headers={
            "Accept-Language": lang,  # обязателен, без него API отвечает 400
            "device-type": "BROWSER",
        })
    except urllib.error.HTTPError as e:
        if e.code != 424:
            raise
        # {"messageRu":"Технический перерыв","startTime":"02:10","endTime":"02:45",...}
        try:
            body = json.loads(e.read() or b"{}")
        except (ValueError, OSError):
            body = {}
        when = f" {body['startTime']}–{body['endTime']}" if body.get("startTime") and body.get("endTime") else ""
        raise Maintenance(f"{body.get('messageRu') or 'технический перерыв'}{when}") from None
    if payload.get("error"):
        raise RuntimeError(f"API вернул ошибку: {payload['error']}")
    return (((payload.get("data") or {}).get("directions") or {}).get("forward") or {}).get("trains") or []


# ---------- поездка ----------

@dataclass
class Trip:
    dep: str
    arv: str
    date: dt.date
    trains: set[str] = field(default_factory=set)       # номера поездов, пусто = все
    car_types: list[str] = field(default_factory=list)  # подстроки типа вагона, пусто = все
    min_seats: int = 1

    @property
    def slug(self) -> str:
        return f"{self.dep}_{self.arv}_{self.date.isoformat()}"

    @property
    def label(self) -> str:
        return self.header()

    def header(self, time: str = "") -> str:
        """«Ташкент → Нукус, 26.12.2026 2️⃣3️⃣:1️⃣5️⃣, поезд …» — время поезда крупными цифрами сразу за датой."""
        names = {v: k.capitalize() for k, v in STATIONS.items() if not k.isascii()}
        extra = ""
        if self.trains:
            extra += f", поезд {', '.join(sorted(self.trains))}"
        if self.car_types:
            extra += f", вагон {', '.join(self.car_types)}"
        when = f" {keycaps(time)}" if time else ""
        return f"{names.get(self.dep, self.dep)} → {names.get(self.arv, self.arv)}, {self.date:%d.%m.%Y}{when}{extra}"


def keycaps(text: str) -> str:
    """'23:15' → '2️⃣3️⃣:1️⃣5️⃣'."""
    return "".join(f"{c}️⃣" if c.isdigit() else c for c in text)


# ---------- снимок наличия мест ----------

def snapshot(trains: list[dict], trip: Trip) -> dict:
    """{ключ поезда: {"name", "times", "title", "cars": {тип вагона: {"free": n, "price": сум}}}}.

    trainId в ответе всегда null, поэтому ключ = номер + время отправления.
    """
    snap = {}
    for t in trains:
        number = t.get("number", "?")
        if trip.trains and number.upper() not in trip.trains:
            continue
        key = f"{number} {t.get('departureDate')}"
        cars = {}
        for c in t.get("cars") or []:
            ctype = c.get("type", "?")
            if trip.car_types and not any(f in ctype.lower() for f in trip.car_types):
                continue
            prices = [x.get("tariff") for x in c.get("tariffs") or [] if x.get("tariff")]
            # freeSeats внутри tariffs всегда 0, берём уровень вагона
            cars[ctype] = {"free": int(c.get("freeSeats") or 0), "price": min(prices) if prices else None}
        route = t.get("originRoute") or {}
        name = f"{number} {t.get('brand', '')}".strip()
        times = (f"{t.get('departureDate')} → {t.get('arrivalDate')}"
                 f" ({route.get('depStationName', '')} → {route.get('arvStationName', '')})")
        snap[key] = {
            "name": name,
            "times": times,
            "title": f"{name}: {times}",  # одной строкой; в старых файлах состояния есть только оно
            "cars": cars,
        }
    return snap


def total_free(entry: dict | None) -> int:
    return sum(c["free"] for c in (entry or {}).get("cars", {}).values())


def fmt_cars(cars: dict) -> str:
    """По строке на тип вагона."""
    if not cars:
        return "Мест нет"
    lines = []
    for ctype, c in cars.items():
        price = ", от " + f"{c['price']:,}".replace(",", " ") + " сум" if c["price"] else ""
        lines.append(f"{ctype}: {c['free']}{price}")
    return "\n".join(lines)


def train_block(prefix: str, entry: dict, with_cars: bool = True) -> str:
    """«✅ Появились места: 127Ф Пассажирский:» / время и маршрут / вагоны — каждое с новой строки."""
    if "name" in entry:
        head = f"{prefix} {entry['name']}:\n{entry['times']}"
    else:  # запись из старого файла состояния
        head = f"{prefix} {entry['title']}"
    return f"{head}\n{fmt_cars(entry['cars'])}" if with_cars else head


def dep_time(key: str) -> str:
    """Ключ «127Ф 26.12.2026 23:15» → «23:15»."""
    last = key.rsplit(" ", 1)[-1]
    return last if ":" in last else ""


def diff(old: dict | None, new: dict, min_seats: int) -> list[Event]:
    """События по поездам. alarm=True — места стало достаточно (в т.ч. при первом запуске)."""
    if old is None:
        if not new:
            return [Event("Подходящих поездов на эту дату нет.")]
        events = []
        for key, e in new.items():
            has = total_free(e) >= min_seats
            events.append(Event(train_block("✅ Есть места:" if has else "📋 Сейчас:", e), alarm=has, time=dep_time(key)))
        return events

    events = []
    for key, e in new.items():
        before, now, t = total_free(old.get(key)), total_free(e), dep_time(key)
        if key not in old:
            events.append(Event(train_block("🆕 Новый поезд:", e), alarm=now >= min_seats, time=t))
        elif before < min_seats <= now:
            events.append(Event(train_block("✅ Появились места:", e), alarm=True, time=t))
        elif now < min_seats <= before:
            events.append(Event(train_block("❌ Места закончились:", e, with_cars=False), time=t))
        elif now >= min_seats and e["cars"] != old[key]["cars"]:
            events.append(Event(train_block("🔄 Изменилось:", e), time=t))
    for key in old.keys() - new.keys():
        events.append(Event(train_block("⚠️ Поезд пропал из выдачи:", old[key], with_cars=False), time=dep_time(key)))
    return events


# ---------- состояние между запусками ----------

def load_state(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log(f"не удалось прочитать {path}: {e}; начинаю заново")
        return None


def save_state(path: Path, snap: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def check_trip(trip: Trip, state_path: Path, lang: str) -> None:
    """Один опрос одной поездки. Состояние сохраняется только после успешной доставки."""
    trains = fetch_trains(trip.dep, trip.arv, trip.date, lang)
    snap = snapshot(trains, trip)
    # по сообщению на поезд, со временем отправления в заголовке
    failures = []
    for event in diff(load_state(state_path), snap, trip.min_seats):
        try:
            deliver(f"🚆 {trip.header(event.time)}", [event])
        except DeliveryError as e:
            failures.append(str(e))
    if failures:
        raise DeliveryError("; ".join(failures))
    save_state(state_path, snap)


# ---------- разбор параметров ----------

def parse_station(value: str) -> str:
    v = str(value).strip().lower()
    if v.isdigit():
        return v
    if v in STATIONS:
        return STATIONS[v]
    raise ValueError(f"неизвестная станция {value!r}: укажите код (например 2900000) "
                     f"или одно из {sorted(set(STATIONS))}")


def parse_date(value: str) -> dt.date:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(str(value), fmt).date()
        except ValueError:
            pass
    raise ValueError(f"дата {value!r}: нужен формат YYYY-MM-DD или DD.MM.YYYY")


def argtype(fn):
    def wrapped(value):
        try:
            return fn(value)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e))
    return wrapped


def load_config(path: Path) -> tuple[list[Trip], str]:
    """trips.json → список поездок и язык. Ошибки формата — с понятным текстом."""
    cfg = json.loads(path.read_text(encoding="utf-8"))
    lang = cfg.get("lang", "ru")
    if lang not in ("ru", "uz", "en"):
        raise ValueError(f"lang: нужен ru, uz или en, а не {lang!r}")
    trips = []
    for i, t in enumerate(cfg.get("trips") or [], 1):
        try:
            trips.append(Trip(
                dep=parse_station(t["from"]),
                arv=parse_station(t["to"]),
                date=parse_date(t["date"]),
                trains={str(n).upper() for n in t.get("trains") or []},
                car_types=[str(c).lower() for c in t.get("car_types") or []],
                min_seats=int(t.get("min_seats", 1)),
            ))
        except KeyError as e:
            raise ValueError(f"поездка №{i}: нет поля {e}")
        except ValueError as e:
            raise ValueError(f"поездка №{i}: {e}")
    return trips, lang


# ---------- режимы запуска ----------

def run_config(path: Path, state_dir: Path) -> int:
    """Один проход по всем поездкам из конфига. Код 1, если хоть одна не проверилась или не доставилась."""
    try:
        trips, lang = load_config(path)
    except (OSError, ValueError, KeyError) as e:
        log(f"ОШИБКА в {path}: {e}")
        return 2

    today = dt.date.today()
    active = [t for t in trips if t.date >= today]
    for t in trips:
        if t.date < today:
            log(f"пропускаю прошедшую поездку: {t.label}")
    if not active:
        log("активных поездок нет")
        return 0

    failed = 0
    for i, trip in enumerate(active):
        if i:
            time.sleep(2)  # не дёргать API пачкой
        try:
            check_trip(trip, state_dir / f"{trip.slug}.json", lang)
        except Maintenance as e:
            # перерыв общий для всего сайта: остальные поездки не дёргаем, запуск не считаем упавшим
            log(f"сайт на перерыве ({e}), проверю в следующий запуск")
            break
        except DeliveryError as e:
            failed += 1
            log(f"ОШИБКА доставки, состояние не сохранено, повторю в следующий раз: {trip.label}: {e}")
        except FETCH_ERRORS as e:
            failed += 1
            log(f"ОШИБКА: {trip.label}: {http_error_text(e)}")
    return 1 if failed else 0


def run_single(a: argparse.Namespace) -> int:
    trip = Trip(dep=a.dep, arv=a.arv, date=a.date,
                trains={t.upper() for t in a.train},
                car_types=[c.lower() for c in a.car_type],
                min_seats=a.min_seats)
    interval = max(a.interval, MIN_INTERVAL)
    state_path = a.state or a.state_dir / f"{trip.slug}.json"

    errors_in_row = 0
    while True:
        if trip.date < dt.date.today():
            log(f"Дата {trip.date:%d.%m.%Y} прошла, отслеживание завершено.")
            return 0
        try:
            check_trip(trip, state_path, a.lang)
            errors_in_row = 0
        except Maintenance as e:
            log(f"сайт на перерыве ({e}), проверю позже")
            if a.once:
                return 0
            time.sleep(interval)
            continue
        except FETCH_ERRORS as e:
            errors_in_row += 1
            log(f"ОШИБКА ({errors_in_row} подряд): {http_error_text(e)}")
            if a.once:
                return 1
            # при сбоях ждём дольше, но не больше часа
            time.sleep(min(interval * 2 ** min(errors_in_row - 1, 4), 3600))
            continue
        if a.once:
            return 0
        time.sleep(interval + random.uniform(0, interval * 0.1))


def run_test_alert() -> int:
    """Проверка каналов: сообщение в Telegram и тревога в ntfy с тем же приоритетом, что и настоящая."""
    configured = [name for name, ok in (
        ("Telegram", env("TELEGRAM_BOT_TOKEN") and env("TELEGRAM_CHAT_ID")),
        ("ntfy", env("NTFY_TOPIC")),
    ) if ok]
    if not configured:
        log("ни один канал не настроен: задайте TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID и/или NTFY_TOPIC")
        return 2
    try:
        sample = {
            "name": "000Ф Тестовый",
            "times": "26.12.2026 23:15 → 27.12.2026 16:46 (Андижан 1 → Кунград)",
            "cars": {"Плацкартный": {"free": 1, "price": 258610}, "Купе": {"free": 2, "price": 370489}},
        }
        deliver("🚆 ТЕСТ · Ташкент → Нукус, 26.12.2026 " + keycaps("23:15"),
                [Event(train_block("✅ Появились места:", sample), alarm=True)])
    except DeliveryError as e:
        log(f"ОШИБКА: {e}")
        return 1
    log(f"отправлено: {', '.join(configured)}")
    return 0


def run_telegram_chats() -> int:
    """Показывает chat_id тех, кто недавно писал боту (getUpdates)."""
    token = env("TELEGRAM_BOT_TOKEN")
    if not token:
        log("задайте TELEGRAM_BOT_TOKEN")
        return 2
    try:
        resp = post_json(f"https://api.telegram.org/bot{token}/getUpdates", {})
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"ОШИБКА: {http_error_text(e)}")
        return 1
    chats = {}
    for u in resp.get("result") or []:
        chat = (u.get("message") or u.get("my_chat_member") or {}).get("chat") or {}
        if chat.get("id"):
            chats[chat["id"]] = " ".join(filter(None, [chat.get("first_name"), chat.get("last_name"),
                                                        chat.get("title"), chat.get("username") and "@" + chat["username"]]))
    if not chats:
        log("сообщений нет: напишите боту /start и повторите")
        return 1
    for cid, name in chats.items():
        print(f"{cid}\t{name}")
    return 0


def main() -> int:
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="Трекер свободных мест на поезда УТЙ")
    p.add_argument("--config", type=Path, help="файл с поездками (trips.json): один проход и выход")
    p.add_argument("--state-dir", type=Path, default=here / "state", help="папка для файлов состояния")
    p.add_argument("--test-alert", action="store_true", help="отправить тестовое уведомление во все каналы")
    p.add_argument("--telegram-chats", action="store_true", help="показать chat_id тех, кто написал боту")
    g = p.add_argument_group("одна поездка (без --config)")
    g.add_argument("--from", dest="dep", type=argtype(parse_station), help="станция отправления: код или имя")
    g.add_argument("--to", dest="arv", type=argtype(parse_station), help="станция прибытия: код или имя")
    g.add_argument("--date", type=argtype(parse_date), help="дата отправления: YYYY-MM-DD или DD.MM.YYYY")
    g.add_argument("--train", action="append", default=[], help="номер поезда, например 054Ф (можно несколько)")
    g.add_argument("--car-type", action="append", default=[],
                   help="тип вагона, подстрока: купе, плацкарт, СВ… (можно несколько)")
    g.add_argument("--min-seats", type=int, default=1, help="сколько мест считать «есть места» (по умолчанию 1)")
    g.add_argument("--interval", type=int, default=300, help=f"секунд между опросами, не меньше {MIN_INTERVAL}")
    g.add_argument("--lang", default="ru", choices=["ru", "uz", "en"], help="язык названий в ответе")
    g.add_argument("--once", action="store_true", help="один опрос и выход")
    g.add_argument("--state", type=Path, help="файл состояния (вместо --state-dir)")
    a = p.parse_args()

    if a.test_alert:
        return run_test_alert()
    if a.telegram_chats:
        return run_telegram_chats()
    if a.config:
        return run_config(a.config, a.state_dir)
    if not (a.dep and a.arv and a.date):
        p.error("нужен --config, --test-alert, --telegram-chats или все три: --from, --to, --date")
    return run_single(a)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
