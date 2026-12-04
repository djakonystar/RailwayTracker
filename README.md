# RailwayTracker

Следит за свободными местами на поезда АО «O'zbekiston Temir Yo'llari» и сообщает, когда они появляются
или заканчиваются. Данные берутся из того же запроса, что делает сайт
[eticket.uzrailpass.uz](https://eticket.uzrailpass.uz/uz/home) при поиске
(`POST /api/v3/handbook/trains/list`), без входа в аккаунт.

## Что отслеживается

Поездки описаны в [trips.json](trips.json):

```json
{
  "lang": "ru",
  "trips": [
    {
      "from": "toshkent",
      "to": "nukus",
      "date": "2026-12-26",
      "trains": ["054Ф"],
      "car_types": ["купе"],
      "min_seats": 1
    }
  ]
}
```

| Поле | Что значит |
|---|---|
| `from`, `to` | `toshkent`, `nukus` или код станции (`2900000`, `2900970`) |
| `date` | дата отправления, `YYYY-MM-DD` или `DD.MM.YYYY` |
| `trains` | номера поездов; пусто — все поезда на эту дату |
| `car_types` | часть названия типа вагона: `купе`, `плацкарт`, `СВ`…; пусто — все |
| `min_seats` | сколько мест считать «места есть», по умолчанию 1 |
| `lang` | язык названий: `ru`, `uz`, `en` |

Поездки с прошедшей датой пропускаются. Чтобы добавить или поменять поездку, достаточно
отредактировать `trips.json` прямо на GitHub.

Последнее известное состояние каждой поездки лежит в `state/` — workflow коммитит его после
каждого изменения, чтобы следующий запуск знал, что уже было.

## Запуск на GitHub Actions через cron-job.org

Workflow [tracker.yml](.github/workflows/tracker.yml) запускается только вызовом извне
(`workflow_dispatch`). Встроенный `schedule` не используется: он запаздывает, иногда пропускает
запуски и отключается в публичном репозитории после 60 дней без активности.

1. **Репозиторий.** Публичный: для публичных репозиториев минуты Actions бесплатны и не тратят
   лимит аккаунта.

2. **Токен для запуска.** GitHub → Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token:
   - Repository access: *Only select repositories* → этот репозиторий;
   - Permissions → Repository permissions → **Actions: Read and write** (остальное не нужно);
   - срок действия — позже последней поездки. Когда токен истечёт, cron-job.org начнёт получать 401.

3. **cron-job.org** → Create cronjob:
   - URL: `https://api.github.com/repos/<owner>/<repo>/actions/workflows/tracker.yml/dispatches`
   - Schedule: каждые 20 минут
   - Advanced → Request method: `POST`
   - Headers:
     - `Accept: application/vnd.github+json`
     - `Authorization: Bearer <токен>`
     - `X-GitHub-Api-Version: 2022-11-28`
     - `Content-Type: application/json`
   - Request body: `{"ref":"main"}`

   Успешный вызов возвращает `204 No Content`.

4. **Проверка.** Вкладка Actions → запуск `tracker` → шаг «Проверить места». При первом запуске
   там будет текущее состояние, дальше — только изменения. Запустить вручную можно кнопкой
   *Run workflow* там же.

Если API недоступен, запуск помечается как упавший, и GitHub пришлёт письмо об ошибке.

## Запуск у себя

```bash
python3 tracker.py --config trips.json                            # один проход по trips.json
python3 tracker.py --from toshkent --to nukus --date 26.12.2026   # одна поездка, опрос каждые 5 минут
```

Нужен только Python 3.9+, зависимостей нет. `python3 tracker.py --help` — все параметры.
