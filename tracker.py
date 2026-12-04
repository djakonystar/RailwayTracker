#!/usr/bin/env python3
"""Следит за появлением свободных мест на поезда УТЙ (eticket.uzrailpass.uz).

Опрашивает POST /api/v3/handbook/trains/list и сообщает, когда у отслеживаемых
поездов меняется наличие мест. Только стандартная библиотека, Python 3.9+.

Два режима:

1. Конфиг (для GitHub Actions): все поездки из trips.json, один проход, выход.
    python3 tracker.py --config trips.json

2. Одна поездка из командной строки (для запуска у себя):
    python3 tracker.py --from toshkent --to nukus --date 2026-12-26
    python3 tracker.py --from 2900000 --to 2900970 --date 26.12.2026 --train 054Ф --car-type купе
    python3 tracker.py --from toshkent --to nukus --date 2026-12-26 --once
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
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
FETCH_ERRORS = (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError)


# ---------- уведомления ----------

def notify(text: str) -> None:
    """Единая точка вывода уведомлений. Сюда позже добавится отправка в Telegram."""
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {text}", flush=True)


def log(text: str) -> None:
    """Служебные сообщения: в лог, не в уведомления."""
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {text}", file=sys.stderr, flush=True)


# ---------- API ----------

def fetch_trains(dep: str, arv: str, date: dt.date, lang: str, timeout: float = 20) -> list[dict]:
    body = json.dumps({
        "directions": {"forward": {
            "date": date.isoformat(),
            "depStationCode": dep,
            "arvStationCode": arv,
        }},
        "routeType": "INTERCITY",
    }).encode()
    req = urllib.request.Request(API_URL, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Language": lang,  # обязателен, без него API отвечает 400
        "device-type": "BROWSER",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.load(resp)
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
        names = {v: k.capitalize() for k, v in STATIONS.items() if not k.isascii()}
        extra = ""
        if self.trains:
            extra += f", поезд {', '.join(sorted(self.trains))}"
        if self.car_types:
            extra += f", вагон {', '.join(self.car_types)}"
        return f"{names.get(self.dep, self.dep)} → {names.get(self.arv, self.arv)}, {self.date:%d.%m.%Y}{extra}"


# ---------- снимок наличия мест ----------

def snapshot(trains: list[dict], trip: Trip) -> dict:
    """{ключ поезда: {"title":…, "cars": {тип вагона: {"free": n, "price": сум}}}}.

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
        snap[key] = {
            "title": (f"{number} {t.get('brand', '')}: {t.get('departureDate')} → {t.get('arrivalDate')}"
                      f" ({route.get('depStationName', '')} → {route.get('arvStationName', '')})"),
            "cars": cars,
        }
    return snap


def total_free(entry: dict | None) -> int:
    return sum(c["free"] for c in (entry or {}).get("cars", {}).values())


def fmt_cars(cars: dict) -> str:
    if not cars:
        return "мест нет"
    parts = []
    for ctype, c in cars.items():
        price = ", от " + f"{c['price']:,}".replace(",", " ") + " сум" if c["price"] else ""
        parts.append(f"{ctype}: {c['free']}{price}")
    return "; ".join(parts)


def diff(old: dict | None, new: dict, min_seats: int) -> list[str]:
    """Сообщения о существенных изменениях между снимками."""
    if old is None:
        if not new:
            return ["Подходящих поездов на эту дату нет."]
        return ["Текущее состояние:"] + [f"  {e['title']} — {fmt_cars(e['cars'])}" for e in new.values()]

    msgs = []
    for key, e in new.items():
        before, now = total_free(old.get(key)), total_free(e)
        if key not in old:
            msgs.append(f"🆕 Новый поезд: {e['title']} — {fmt_cars(e['cars'])}")
        elif before < min_seats <= now:
            msgs.append(f"✅ Появились места: {e['title']} — {fmt_cars(e['cars'])}")
        elif now < min_seats <= before:
            msgs.append(f"❌ Места закончились: {e['title']}")
        elif now >= min_seats and e["cars"] != old[key]["cars"]:
            msgs.append(f"🔄 Изменилось: {e['title']} — {fmt_cars(e['cars'])}")
    for key in old.keys() - new.keys():
        msgs.append(f"⚠️ Поезд пропал из выдачи: {old[key]['title']}")
    return msgs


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


def check_trip(trip: Trip, state_path: Path, lang: str, prefix: str = "") -> None:
    """Один опрос одной поездки: запрос, сравнение с прошлым состоянием, уведомления."""
    trains = fetch_trains(trip.dep, trip.arv, trip.date, lang)
    snap = snapshot(trains, trip)
    old = load_state(state_path)
    msgs = diff(old, snap, trip.min_seats)
    if msgs:
        notify(prefix + "\n".join(msgs))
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
    """Один проход по всем поездкам из конфига. Код 1, если хоть одна не проверилась."""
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
            check_trip(trip, state_dir / f"{trip.slug}.json", lang, prefix=f"🚆 {trip.label}\n")
        except FETCH_ERRORS as e:
            failed += 1
            log(f"ОШИБКА: {trip.label}: {e}")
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
            notify(f"Дата {trip.date:%d.%m.%Y} прошла, отслеживание завершено.")
            return 0
        try:
            check_trip(trip, state_path, a.lang)
            errors_in_row = 0
        except FETCH_ERRORS as e:
            errors_in_row += 1
            log(f"ОШИБКА: запрос не удался ({errors_in_row} подряд): {e}")
            if a.once:
                return 1
            # при сбоях ждём дольше, но не больше часа
            time.sleep(min(interval * 2 ** min(errors_in_row - 1, 4), 3600))
            continue
        if a.once:
            return 0
        time.sleep(interval + random.uniform(0, interval * 0.1))


def main() -> int:
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="Трекер свободных мест на поезда УТЙ")
    p.add_argument("--config", type=Path, help="файл с поездками (trips.json): один проход и выход")
    p.add_argument("--state-dir", type=Path, default=here / "state", help="папка для файлов состояния")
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

    if a.config:
        return run_config(a.config, a.state_dir)
    if not (a.dep and a.arv and a.date):
        p.error("нужен --config или все три: --from, --to, --date")
    return run_single(a)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
