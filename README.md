# ЛР6 — Согласованное создание заказа (двухфазная фиксация, 2PC)

Учебная версия 2PC. Заказ подтверждается, только если **Catalog** смог зарезервировать товар **и**
**Payment** смог зарезервировать деньги. Если хотя бы один участник голосует **NO**, вся операция
отменяется. Состояние хранится в памяти.

```
                         Order Service :5003  (координатор)
                         transaction_id = tx1
              Фаза 1: PREPARE          │           Фаза 1: PREPARE
        ┌──────────────────────────────┴──────────────────────────────┐
        ▼                                                             ▼
  Catalog :5001 (участник 1)                               Payment :5004 (участник 2)
  хватает товара? -> резерв, YES                           хватает денег? -> резерв, YES
  не хватает      -> NO                                    не хватает     -> NO
        │                                                             │
        └──────── голоса ───────►  YES + YES -> COMMIT  ◄──── голоса ─┘
                                   иначе    -> ABORT
              Фаза 2: COMMIT / ABORT обоим участникам
  COMMIT: резерв применяется (stock и balance уменьшаются)
  ABORT:  резерв снимается (stock и balance не меняются)
```

| Сервис | Порт | Роль | Файл |
|---|---|---|---|
| Catalog Service | 5001 | участник 1: проверяет и резервирует товар | `catalog_service.py` |
| Order Service | 5003 | координатор: создаёт `transaction_id`, рассылает PREPARE, принимает решение | `orders_service.py` |
| Payment Service | 5004 | участник 2: проверяет и резервирует деньги | `payment_service.py` |

Начальные данные: Catalog — `product_id=1, stock=10, price=10000`; Payment — `user_id=1, balance=50000`.

## Запуск

```bash
python -m pip install -r requirements.txt
```

Три отдельных терминала в папке `lab6`:

```bash
python catalog_service.py --port 5001
```

```bash
python payment_service.py --port 5004
```

```bash
python orders_service.py --port 5003 --catalog-url http://127.0.0.1:5001 --payment-url http://127.0.0.1:5004 --decision-delay 1.5
```

`--decision-delay 1.5` — пауза координатора между фазой 1 и фазой 2. Она нужна только для показа: в эти
1.5 с видно, что резервы уже есть, а `stock` и `balance` ещё не изменились. Без ключа пауза 0.

Все три сценария одной командой (при запущенных сервисах):

```bash
python demo.py
```

`python demo.py --spawn` сам запускает три сервиса (журналы в `logs/`), проводит сценарии, печатает
итоговую таблицу и сводный журнал. Автотесты (8 штук, на настоящих процессах):
`python -m unittest -v test_2pc`.

## Протокол

| Кто | Запрос | Ответ |
|---|---|---|
| Клиент → Order | `POST /orders` `{"user_id": 1, "product_id": 1, "quantity": 2, "amount": 20000}` | `201` заказ `COMMITTED` или `409` заказ `ABORTED`; в ответе `transaction_id`, `votes`, `decision`, `acks` |
| Order → Catalog | `POST /prepare` `{"transaction_id": "tx1", "product_id": 1, "quantity": 2}` | `{"vote": "YES"}` или `{"vote": "NO", "reason": "..."}` |
| Order → Payment | `POST /prepare` `{"transaction_id": "tx1", "user_id": 1, "amount": 20000}` | `{"vote": "YES"}` или `{"vote": "NO", "reason": "..."}` |
| Order → оба | `POST /commit` `{"transaction_id": "tx1"}` | `{"status": "ACK"}` — резерв применён |
| Order → оба | `POST /abort` `{"transaction_id": "tx1"}` | `{"status": "ACK", "released": ...}` — резерв снят |
| — | `GET /products/1`, `GET /accounts/1` | `stock`/`balance`, а также `reserved` и `available` |
| — | `GET /transactions` (участники), `GET /orders` (координатор), `GET /health` | состояния транзакций и заказов |

Правила:
* **PREPARE** не меняет `stock` и `balance`, а только создаёт временный резерв: `available = stock − reserved`.
  Голос YES — если `available` хватает, иначе NO.
* Координатор опрашивает **обоих** участников. Решение: **COMMIT** только если оба YES; иначе **ABORT**.
  Нет ответа от участника за 2 с — считается голосом NO.
* Решение отправляется **обоим** участникам. **COMMIT** списывает резерв из `stock`/`balance`,
  **ABORT** снимает резерв (у того, кто голосовал NO, снимать нечего — он просто отвечает ACK).
* Повторный COMMIT той же транзакции не списывает второй раз; ABORT после COMMIT отклоняется (`409`).
* Статус заказа: `NEW` → `COMMITTED` или `ABORTED`. Номера транзакций: `tx1`, `tx2`, `tx3`, …

## Результаты

![Три сценария](screenshots/01_scenarios.png)

Сводный журнал трёх сценариев (строки демо-скрипта и трёх сервисов по времени, в каждой строке
`transaction_id`): [screenshots/02_combined_log.png](screenshots/02_combined_log.png), текстом —
[screenshots/logs/combined_log.txt](screenshots/logs/combined_log.txt).

### Сценарий 1. Успешный заказ (tx1): quantity 2, amount 20000

| Величина | До | Между фазами (после PREPARE) | После COMMIT |
|---|---|---|---|
| Catalog stock | 10 | 10 (reserved 2) | **8** |
| Payment balance | 50000 | 50000 (reserved 20000) | **30000** |
| Статус заказа | NEW | NEW | **COMMITTED** |

```
[CATALOG] tx1 PREPARE product=1 quantity=2 -> YES, резерв 2 шт. (stock=10 не меняется, reserved=2, available=8)
[PAYMENT] tx1 PREPARE user=1 amount=20000 -> YES, резерв 20000 (balance=50000 не меняется, ...)
[ORDERS]  tx1 голоса: catalog=YES, payment=YES -> решение COMMIT
[CATALOG] tx1 COMMIT -> резерв применён: stock 10 -> 8, reserved=0 -> ACK
[PAYMENT] tx1 COMMIT -> резерв применён: balance 50000 -> 30000, reserved=0 -> ACK
[ORDERS]  tx1 заказ 1: NEW -> COMMITTED
```

### Сценарий 2. Нет товара (tx2): quantity 20, amount 20000

```
[CATALOG] tx2 PREPARE product=1 quantity=20 -> NO (нужно 20, доступно 8)
[PAYMENT] tx2 PREPARE user=1 amount=20000 -> YES, резерв 20000
[ORDERS]  tx2 голоса: catalog=NO, payment=YES -> решение ABORT
[CATALOG] tx2 ABORT -> резерва не было, снимать нечего -> ACK
[PAYMENT] tx2 ABORT -> резерв 20000 снят: balance=30000, reserved=0 -> ACK
[ORDERS]  tx2 заказ 2: NEW -> ABORTED
```
Между фазами у Payment висел резерв 20000; после ABORT он снят. Stock 8 → 8, balance 30000 → 30000.

### Сценарий 3. Нет денег (tx3): quantity 2, amount 60000

```
[CATALOG] tx3 PREPARE product=1 quantity=2 -> YES, резерв 2 шт. (stock=8 не меняется, reserved=2)
[PAYMENT] tx3 PREPARE user=1 amount=60000 -> NO (нужно 60000, доступно 30000)
[ORDERS]  tx3 голоса: catalog=YES, payment=NO -> решение ABORT
[CATALOG] tx3 ABORT -> резерв 2 шт. снят: stock=8, reserved=0, available=8 -> ACK
[PAYMENT] tx3 ABORT -> резерва не было, снимать нечего -> ACK
[ORDERS]  tx3 заказ 3: NEW -> ABORTED
```
Между фазами у Catalog висел резерв 2 шт.; после ABORT он снят. Stock 8 → 8, balance 30000 → 30000.

### Итоговая таблица

| Сценарий | tx | Catalog | Payment | Order | Между фазами | После решения | Результат |
|---|---|---|---|---|---|---|---|
| Успешный | tx1 | YES | YES | **COMMIT** | stock 10 (res 2), balance 50000 (res 20000) | stock 8, balance 30000 | stock и balance изменились |
| Нет товара | tx2 | **NO** | YES | **ABORT** | stock 8 (res 0), balance 30000 (res 20000) | stock 8, balance 30000 | данные не изменились, резерв Payment снят |
| Нет денег | tx3 | YES | **NO** | **ABORT** | stock 8 (res 2), balance 30000 (res 0) | stock 8, balance 30000 | резерв Catalog снят |

После каждого сценария `reserved = 0` у обоих участников — резервов не остаётся.

## Ответы на вопросы

**1. Почему нельзя окончательно уменьшать stock до COMMIT?**
Во время PREPARE ещё неизвестно, согласится ли второй участник. Если Catalog сразу уменьшит stock, а
Payment скажет NO (нет денег), товар окажется списан за неоплаченный заказ, и его пришлось бы
возвращать отдельной операцией. Резерв же только «придерживает» товар: другие заказы его не займут, но
итоговые данные не меняются, пока координатор не решит COMMIT. При ABORT резерв просто снимается.

**2. Когда координатор выбирает COMMIT?**
Только когда **оба** участника проголосовали YES, то есть оба уже держат резерв и гарантируют, что смогут
выполнить операцию. Во всех остальных случаях (хотя бы один NO или нет ответа) — ABORT.

**3. Что происходит, если один участник голосует NO?**
Координатор принимает глобальное решение ABORT и отправляет его **обоим** участникам. Тот, кто голосовал
YES, снимает свой резерв; тот, кто голосовал NO, ничего не резервировал и просто подтверждает ABORT.
Заказ получает статус ABORTED, stock и balance не меняются (сценарии 2 и 3).

**4. Что должен сделать участник после ABORT?**
Снять временный резерв этой транзакции (`reserved` уменьшается, `available` возвращается), не трогая
`stock`/`balance`, пометить транзакцию как ABORTED и ответить ACK. ABORT должен быть безопасен
и тогда, когда резерва не было (участник голосовал NO).

**5. Каких функций промышленного 2PC нет в этой работе?**
* **Надёжного журнала** у координатора и участников (запись решения и голосов на диск до отправки):
  после перезапуска всё состояние теряется.
* **Восстановления после сбоев**: если координатор упадёт после PREPARE, участники останутся
  с резервами и не узнают решение (блокировка 2PC); нет протокола опроса координатора участником.
* **Повторной доставки решения**: если COMMIT/ABORT не дошёл до участника, координатор не повторяет его.
* **Таймаутов на резервы** — резерв может висеть вечно, если решение не пришло.
* Параллельной рассылки PREPARE, аутентификации, распределённых блокировок на уровне БД,
  а также 3PC/Saga как альтернатив для неблокирующей работы.

## Файлы

| Файл | Что это |
|---|---|
| `catalog_service.py` | Участник 1: `/prepare`, `/commit`, `/abort`, `/products/1`, `/transactions` |
| `payment_service.py` | Участник 2: то же для счёта, `/accounts/1` |
| `orders_service.py` | Координатор: `POST /orders`, фазы PREPARE и COMMIT/ABORT, `/orders` |
| `demo.py` | Три сценария с проверками, состоянием между фазами, таблицей и сводным журналом |
| `test_2pc.py` | Автотесты: начальные данные, PREPARE без изменения данных, COMMIT, два ABORT, участник недоступен, повторный COMMIT, неверные запросы |
| `samples/*.json` | Тела заказов для трёх сценариев (`curl.exe --data-binary "@samples/order_ok.json"`) |
| `screenshots/` | Скриншот сценариев и сводного журнала, тексты — в `screenshots/logs/` |
