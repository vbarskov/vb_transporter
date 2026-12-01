# VB Transporter

Откройте репозиторий приложения и скажите **«Подготовь дистрибуцию этого проекта в App Store и Google Play»**. Плагин читает проект, уточняет аккаунты и цель релиза, составляет тексты витрин, подбирает кадры, оформляет покупки и сверяет результат с каждым магазином. Можно выбрать один магазин или отдельную операцию, например **«Проверь, какие скриншоты уже загружены в App Store»**.

## Установка в Codex

Из каталога этого репозитория выполните:

```sh
codex plugin marketplace add .
codex plugin add vb-transporter@vb-transporter-local
```

В новом чате проекта вызовите `@vb-transporter` или навык `$vb-transporter:distribute`. Для работы нужен локальный Python 3.10+. Для сетевых операций Google Play установите в выбранное виртуальное окружение `python -m pip install 'google-auth[requests]'`. Для преобразования изображений нужен Pillow. Для API Apple нужен OpenSSL, для передачи сборки — macOS с Xcode. [Установка локальных плагинов Codex](https://developers.openai.com/plugins/build/plugins)

## Подключение аккаунтов

Укажите путь к расположенному вне проекта JSON-профилю через `--profile` или переменную `VB_TRANSPORTER_PROFILE`. Один профиль соответствует выбранной паре аккаунтов. Можно указать только один магазин. Для нескольких клиентов используйте отдельные профили.

```json
{
  "apple": {
    "keyId": "YOUR_KEY_ID",
    "issuerId": "YOUR_ISSUER_ID",
    "keyPath": "/absolute/private/path/AuthKey.p8"
  },
  "google": {
    "serviceAccountPath": "/absolute/private/path/play-account.json"
  }
}
```

Альтернатива профилю — переменные `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_KEY_PATH` и `GOOGLE_APPLICATION_CREDENTIALS`. Пути к ключам должны быть абсолютными. Закрытые контакты App Review и демо-доступ при необходимости указывают в `apple.reviewContact` внешнего профиля. Публичные тексты, списки товаров и пути к графике хранятся в `distribution.json` в корне **продукта**. Поддерживаемые поля приведены в [справочнике Apple](references/apple.md) и [справочнике Google](references/google.md).

## Команды

Все команды доступны через `bin/vb-transporter --help` из установленного плагина. Пример подготовки:

```sh
bin/vb-transporter discover --project /path/to/product
bin/vb-transporter init --project /path/to/product
bin/vb-transporter intake --manifest /path/to/product/distribution.json
bin/vb-transporter plan --manifest /path/to/product/distribution.json
```

| Команда | Результат |
| --- | --- |
| `discover` / `init` | Факты из исходников и стартовый манифест. Повторный `init` сохраняет существующий файл. |
| `intake` / `plan` | Недостающие локальные поля и требования к подключению, затем инвентаризация материалов без доступа к аккаунту. |
| `asset` | Проверка изображения. С `--output` создаёт подготовленную копию. |
| `connect` | Проверка доступа к записи с выбранным bundle ID или package name. |
| `apply` | Запись карточек, графики и каталога товаров. У Google карточка находится во временном edit, а товары записываются непосредственно в каталог. |
| `verify` | Сравнение заявленных полей с фактическими ответами магазина. Проверяемый объём и расхождения выводятся отдельно для каждой платформы. |
| `verify --for-review` | Проверка конкретной версии и сборки перед ревью. Отчёт содержит состояние заявки или трека и действия в консоли магазина. |
| `upload` | Передача подписанной сборки. Обработку сборки проверяют отдельно. |
| `submit` | Отправка конкретной версии на проверку с контролем ручного выпуска, когда это поддерживает магазин. |

Например, `bin/vb-transporter verify --manifest /path/to/product/distribution.json --store apple` проверяет только App Store Connect. Профиль не нужен для локальных команд. При частичном результате CLI возвращает код 2 и JSON с состоянием каждого выбранного магазина. Для временных данных Play добавьте `.vb-transporter/` в исключения Git **продукта**.

Командой `bin/vb-transporter verify --for-review --store apple --manifest /path/to/product/distribution.json --receipt /path/to/review-status.json` можно сохранить результат проверки в новый JSON-файл. Для Google Play укажите `--store google`. Проверка готовности читает данные магазина и возвращает ссылки на разделы, которые проверяются в консоли.

В `plan` поле `unconfirmedReleaseInputs` перечисляет отсутствующие в манифесте сборку, её номер и скриншоты. При обновлении существующей карточки часть этих материалов уже может находиться в магазине. Перед записью CLI проверяет длину локализованных текстов, включая размер ключевых слов Apple в байтах. [Поля App Store](https://developer.apple.com/help/app-store-connect/reference/app-information/platform-version-information) · [Поля Google Play](https://support.google.com/googleplay/android-developer/answer/9859152)

При первом выпуске, заполнении анкет и операциях с соглашениями может потребоваться консоль магазина. Навык проводит этот этап в рамках предоставленного доступа. Автоматическая проверка CLI относится к полям адаптера. Принятые владельцем декларации и фактическую публикацию проверяют отдельно. [Рабочий процесс](skills/distribute/SKILL.md)

## Проверка разработки

```sh
python3 -m unittest discover -s tests
```

Тесты используют временные проекты и имитацию API. Тестовый прогон не обращается к аккаунтам издателей.
