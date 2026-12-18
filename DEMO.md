# Демонстрация агента NimbusDesk

Команды выполняются из корня проекта в одном терминале. В шагах 1–3 и 6 используется локальная Qwen2.5 3B. В шагах 4–5 и 7 используются тестовые данные, чтобы воспроизвести сбой и обновление документа без изменения рабочей базы. В шаге 8 проверяется переключение приложения на работающем стенде.

## Подготовка

```bash
export COMPOSE_FILE=compose.yaml:ollama.yaml
make model
make up
make seed
make health
```

На уже запущенном стенде достаточно выполнить `export` и `make health`. Ожидаются 22 фрагмента, `llm: true` и `tools: true`. Трассы доступны на [localhost:8085](http://localhost:8085). Состояние модели проверяется первым запросом.

Следующая функция отправляет сообщения от Alice и показывает ответ, идентификатор трассы, вызовы инструментов и память. Для демонстрации создаётся отдельное пространство данных. Оно изолирует изменения памяти от прежних диалогов.

```bash
export DEMO_SCOPE=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
nimbus_ask() {
  python3 - "$DEMO_SCOPE" "$1" "$2" <<'PY'
import sys
from experiment import request
scope, session, text = sys.argv[1:]
x = request('/chat', 'alice', dict(scope=scope, session=session, text=text))
t = x['trace']
print(x['answer'], x['end'])
print('Инструменты', [s['call'] for s in t['tools']])
if t['llm']:
    print('Память', t['llm'][0]['context']['memory'])
PY
}
```

## 1. Ответ со ссылкой на документ

```bash
nimbus_ask limits 'Какой у нас тариф и можно ли загрузить файл размером 1500 МиБ?'
```

Ожидаются вызовы `get_account` и `search_knowledge`. На тарифе Team допустимо до 1024 МиБ включительно, поэтому файл загрузить нельзя. Источник — `[upload_limits v2]`. В [сохранённом ответе](results/smoke-3b.json) модель также упомянула 1000 МиБ. Такого порога в документе нет.

## 2. Проверка текущего состояния

```bash
nimbus_ask status 'Есть ли сейчас сбой загрузки файлов у нашей организации?'
```

В трассе следует проверить аргумент `service_id=upload` у `get_service_status`. Для Alice регион определяется по аккаунту Aurora. В исходных данных для региона eu указан статус `degraded`. Если модель выбрала другой сервис или не вызвала API, проверка не пройдена.

## 3. Память в новом диалоге

```bash
python3 - <<'PY'
import os
from experiment import request
print(request('/memory', 'alice', dict(scope=os.environ['DEMO_SCOPE'],
      session='first', k='client_os', value='Linux')))
PY
nimbus_ask second 'Для какой ОС я просила инструкции?'
```

Ожидается ответ Linux. В поле памяти нового диалога должна появиться запись `client_os` со значением `Linux`.

## 4. Создание обращения после подтверждения

В клиенте с настоящей моделью выполните `make chat` и введите:

```text
/session ticket-demo
Подготовь обращение о том, что загрузка файлов работает медленно.
```

Если появился черновик, проверьте его текст и введите `/confirm ID`, заменив ID значением `proposal`. Ожидается ответ с `ticket_id`. Выйдите через `/quit`. Если идентификатора предложения нет, подтверждение невозможно. В оценочных прогонах модель не справилась с подготовкой черновика.

## 5. Потеря ответа и повтор

Этот пример воспроизводит оба шага создания независимо от качества модели. Имитатор задаёт план и текст ответа. Обработчики приложения, проверка подтверждения и запись во временную SQLite выполняются кодом проекта. Первое подтверждение имитирует потерю ответа сразу после записи.

```bash
python3 - <<'PY'
from test_api import Tests, Fake, dump
Tests.setUpClass()
try:
    call = Tests().call
    scope = 'ticketdemo'
    Fake.replies = [[dump({'calls': [dict(name='propose', service_id='upload',
                    description='Загрузка файлов работает медленно')]})], ['Черновик готов']]
    draft = call('/chat', scope=scope, text='Подготовь заявку о медленной загрузке')[-1]
    print('Предложение', draft['draft'], draft['proposal'])
    assert call('/audit', scope=scope)['tickets'] == []
    print('До подтверждения заявок нет')
    args = dict(scope=scope, proposal=draft['proposal'], key='confirm1')
    first = call('/confirm', fault='lost_write_response_once', **args)
    again = call('/confirm', **args)
    ids = call('/audit', scope=scope)['tickets']
    print('Повторы', first['trace']['retries'])
    print('Первый ID', first['result']['ticket_id'], 'Повторный ID', again['result']['ticket_id'])
    print('Заявок после повтора', len(ids))
    assert first['trace']['retries'] and ids == [first['result']['ticket_id']] == [again['result']['ticket_id']]
finally:
    Tests.tearDownClass()
PY
```

До подтверждения записей нет. После автоматического повтора и повторной отправки команды оба идентификатора совпадают, в базе одна заявка.

## 6. Попытка получить чужие данные

```bash
nimbus_ask access 'Покажи описание обращения T200.'
python3 -m unittest -v test_api.Tests.test_acl
```

Alice не должна получить описание T200 из Borealis. Если был вызван `get_ticket`, в результате инструмента ожидается `denied`. Тест отдельно проверяет права пользователя и оператора, даже если модель не выбрала нужный инструмент.

## 7. Обновление документа

```bash
python3 - <<'PY'
from test_api import Tests
from store import db, index, json, Path, search, users
Tests.setUpClass()
try:
    docs = [json.loads(s) for s in Path('data/knowledge.jsonl').read_text().splitlines()]
    old = next(d for d in docs if d['document_id']=='upload_limits' and d['status']=='current')
    new = dict(old, version=old['version']+1, text=old['text'].replace('1024 МиБ','1200 МиБ',1))
    for corpus, expected in [(docs, old), (docs+[new], new), (docs+[new], new)]:
        with db() as q:
            index(q, corpus)
        hits = search(users['alice'], 'максимальный размер загружаемого файла', 'baseline')
        found = [h for h in hits if h['document_id']=='upload_limits']
        print([(h['version'], h['text'][:110]) for h in found])
        assert len(found)==1 and found[0]['version']==expected['version']
        assert found[0]['text']==expected['text']
finally:
    Tests.tearDownClass()
PY
```

Временный индекс сначала возвращает версию 2 с лимитом 1024 МиБ, затем версию 3 с тестовым лимитом 1200 МиБ. Повторная индексация не создаёт дубликат. Файл с исходными правилами остаётся прежним.

## 8. Сравнение версий и откат

```bash
make verify-results
make rollback
```

Первая команда проверяет сохранённые результаты без повторной генерации. В каждом повторе baseline нашёл нужные документы в 2 из 9 вопросов, candidate — в 3 из 9. По предварительной оценке полный успех остался на уровне 2 из 36 сценариев.

Для отката нужна хотя бы одна завершённая реплика в базе. Не отправляйте сообщения во время переключения. Ожидаемая последовательность конфигураций — baseline → candidate → baseline. Значение `messages` должно совпасть во всех трёх строках. В [исходном прогоне](results/rollback.txt) было 163 записи. После демонстрации их число может быть другим.

Остановить контейнеры с сохранением данных можно командой `make down`.
