# VB Transporter

Откройте репозиторий приложения и скажите **«Подготовь дистрибуцию этого проекта в App Store и Google Play»**. Плагин читает проект, уточняет аккаунты и цель релиза, составляет тексты витрин, подбирает кадры, оформляет покупки и сверяет результат с каждым магазином. Можно выбрать один магазин или отдельную операцию, например **«Проверь, какие скриншоты уже загружены в App Store»**.

## Установка в Codex

Из каталога этого репозитория выполните:

```sh
codex plugin marketplace add .
codex plugin add vb-transporter@vb-transporter-local
```

В новом чате проекта вызовите `@vb-transporter` или навык `$vb-transporter:distribute`. Для работы нужен локальный Python 3.10+. Для сетевых операций Google Play установите в выбранное виртуальное окружение `python -m pip install 'google-auth[requests]'`. Для преобразования изображений нужен Pillow. Для API Apple нужен OpenSSL, для передачи сборки — macOS с Xcode. [Установка локальных плагинов Codex](https://developers.openai.com/plugins/build/plugins)

## Установка в Cursor

Из каталога этого репозитория скопируйте плагин в локальный каталог Cursor. Симлинк на репозиторий вне этой папки клиент не загружает.

```sh
mkdir -p ~/.cursor/plugins/local
rsync -a --delete \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' --exclude '.DS_Store' \
  ./ ~/.cursor/plugins/local/vb-transporter/
```

Перезагрузите окно (**Developer: Reload Window**). В чате продукта вызовите `/distribute`, `/prepare-distribution` или `/check-store-materials`, либо напишите «Подготовь дистрибуцию этого приложения в App Store и Google Play». На Enterprise локальные плагины включаются в Dashboard → Settings → Marketplace and plugins → Allow local plugin imports. После изменений в репозитории повторите копирование и перезагрузку.

## Подключение аккаунтов

### Интерактивная настройка Apple

Чтобы создать локальный профиль Apple, запустите в терминале.

```sh
bin/vb-transporter account setup studio-apple
```

Команда запросит Issuer ID и Key ID и предложит путь `~/Downloads/AuthKey_<Key ID>.p8`. При необходимости укажите другой путь к скачанному файлу. Введите необязательный Team ID команды Apple Developer, если он известен. Профиль сохранится вне репозитория и будет доступен для разных приложений. [App Store Connect → Team Keys](https://appstoreconnect.apple.com/access/integrations/api) · [Apple Developer → Team ID](https://developer.apple.com/help/glossary/team-id/)

До выбора файла ключа можно выйти из мастера через `Ctrl+C` без сохранения.

Для привязки профиля к приложению добавьте `--manifest /path/to/product/distribution.json`. Команда запишет имя профиля в `platforms.apple.account`. При наличии Apple ID приложения команда сохранит его. Если поле `platforms.apple.appId` пустое, можно указать числовой ID карточки или пропустить ввод. [Apple ID приложения](https://developer.apple.com/help/app-store-connect/reference/app-information/app-information)

Для проверки доступа на чтение к карточке добавьте `--check` вместе с `--manifest`.

```sh
bin/vb-transporter account setup studio-apple \
  --manifest /path/to/product/distribution.json --check
```

### Настройка через аргументы

Создайте именованный профиль для каждого аккаунта или клиента. Один профиль может содержать данные Apple, Google или обоих магазинов. Повторный `account set` обновляет данные выбранного магазина.

```sh
bin/vb-transporter account set studio-apple --store apple \
  --issuer-id YOUR_ISSUER_ID --key-id YOUR_KEY_ID \
  --key-path /absolute/private/path/AuthKey.p8
bin/vb-transporter account set studio-play --store google \
  --service-account-path /absolute/private/path/play-account.json
bin/vb-transporter account list
```

Для Apple укажите Issuer ID и Key ID командного ключа App Store Connect и абсолютный путь к его файлу `.p8`. Если известен Team ID, добавьте `--team-id TEAM_ID`. Для Google укажите абсолютный путь к JSON-файлу сервисного аккаунта с доступом к приложению. Храните оба файла вне репозитория продукта. Передавайте в чате только идентификаторы и пути к файлам.

Каталог профилей по умолчанию — `~/.config/vb-transporter/`. Его можно изменить через `VB_TRANSPORTER_ACCOUNTS_DIR`. Существующие JSON-профили в этом каталоге доступны по имени файла без расширения. Например, `vbtech.json` доступен как `vbtech`. Команда `account list` показывает имена профилей и магазины, для которых они настроены.

Команды `account setup` и `account set --store apple` сохраняют закрытую копию `.p8` в папке `keys/<name>/` внутри каталога профилей. Профиль использует эту копию, поэтому после успешной настройки скачанный файл из `Downloads` можно удалить. Если существующий профиль Apple использует внешний путь, повторно сохраните его под тем же именем, пока исходный файл доступен.

В существующем `distribution.json` привяжите нужный профиль к каждому магазину через `platforms.apple.account` и `platforms.google.account`. Например, для привязки из команд выше добавьте эти поля к настройкам соответствующих магазинов.

```json
{
  "platforms": {
    "apple": { "account": "studio-apple" },
    "google": { "account": "studio-play" }
  }
}
```

Попросите VB Transporter проверить доступ к карточке конкретного приложения.

```sh
bin/vb-transporter connect --manifest /path/to/product/distribution.json --store apple
bin/vb-transporter connect --manifest /path/to/product/distribution.json --store google
```

`connect` проверяет чтение карточки с ожидаемым bundle ID или package name. Для разовой смены профиля добавьте `--account NAME`. Явный аргумент `--account NAME` или `--profile PATH` имеет приоритет над привязкой в манифесте. Эти два аргумента взаимоисключающие.

Если аккаунт и явный путь не заданы, CLI использует прежние настройки `VB_TRANSPORTER_PROFILE`, `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_KEY_PATH` и `GOOGLE_APPLICATION_CREDENTIALS`. Для именованного аккаунта все данные выбранного магазина берутся из его файла. Закрытые контакты App Review и демо-доступ при необходимости укажите в `apple.reviewContact` внешнего профиля. Поддерживаемые поля манифеста приведены в справочниках. [App Store Connect](references/apple.md) · [Google Play](references/google.md)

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
| `account setup` | Интерактивная настройка локального профиля Apple. `--manifest` привязывает профиль к приложению, `--check` проверяет доступ к карточке при указанном манифесте. |
| `account set` / `account list` | Настройка именованного аккаунта через аргументы и просмотр списка профилей с указанием магазинов. |
| `asset` | Проверка изображения. С `--output` создаёт подготовленную копию. |
| `connect` | Проверка доступа к записи с выбранным bundle ID или package name. |
| `apply` | Запись карточек, графики и каталога товаров. У Google карточка находится во временном edit, а товары записываются непосредственно в каталог. |
| `verify` | Сравнение заявленных полей с фактическими ответами магазина. Проверяемый объём и расхождения выводятся отдельно для каждой платформы. |
| `verify --for-review` | Проверка конкретной версии и сборки перед ревью. Отчёт содержит состояние заявки или трека и действия в консоли магазина. |
| `upload` | Передача подписанной сборки. Обработку сборки проверяют отдельно. |
| `release-draft` | Сохранение черновика со сборкой и проверка версии в магазине. С `--build` сначала выполняет настроенную в проекте сборку. |
| `submit` | Отправка конкретной версии на проверку с контролем ручного выпуска, когда это поддерживает магазин. |

Например, `bin/vb-transporter verify --manifest /path/to/product/distribution.json --store apple` проверяет только App Store Connect. Профиль не нужен для локальных команд. При частичном результате CLI возвращает код 2 и JSON с состоянием каждого выбранного магазина. Для временных данных Play добавьте `.vb-transporter/` в исключения Git **продукта**.

Командой `bin/vb-transporter verify --for-review --store apple --manifest /path/to/product/distribution.json --receipt /path/to/review-status.json` можно сохранить результат проверки в новый JSON-файл. Для Google Play укажите `--store google`. Проверка готовности читает данные магазина и возвращает ссылки на разделы, которые проверяются в консоли.

В `plan` поле `unconfirmedReleaseInputs` перечисляет отсутствующие в манифесте сборку, её номер и скриншоты. При обновлении существующей карточки часть этих материалов уже может находиться в магазине. Перед записью CLI проверяет длину локализованных текстов, включая размер ключевых слов Apple в байтах. [Поля App Store](https://developer.apple.com/help/app-store-connect/reference/app-information/platform-version-information) · [Поля Google Play](https://support.google.com/googleplay/android-developer/answer/9859152)

При первом выпуске, заполнении анкет и операциях с соглашениями может потребоваться консоль магазина. Навык проводит этот этап в рамках предоставленного доступа. Автоматическая проверка CLI относится к полям адаптера. Принятые владельцем декларации и фактическую публикацию проверяют отдельно. [Рабочий процесс](skills/distribute/SKILL.md)

## Сборка и черновик

Попросите «Сделай сборку и рабочую версию». Для Google Play плагин готовит черновик в Production, для App Store Connect создаёт или обновляет черновик версии и привязывает обработанную сборку. Команда сохраняет заметки к выпуску из манифеста. В Google Play результат `draft` означает, что черновик подтверждён чтением из нового edit и доступен в **Production → Выпуски**.

Команда для уже подписанного AAB.

```sh
bin/vb-transporter release-draft --manifest /path/to/distribution.json \
  --store google --track production --version 1.4.0 --version-code 57 \
  --aab build/releases/App-1.4.0-57.aab --receipt /path/to/draft.json
```

Для Apple используйте `--store apple --version 1.4.0 --build-number 12 --ipa build/releases/App.ipa`. Если параметры совпадают с манифестом, достаточно `--store` и `--manifest`. Указанные в команде версия, трек и путь применяются только к этому запуску. При обработке Apple или временной ошибке повторите команду с тем же номером и файлом. Для повторного отчёта выберите новый путь `--receipt`.

Чтобы запускать подписанную сборку из CLI, добавьте `build.argv` к нужному магазину и используйте `release-draft --build`. Команда должна создавать новый артефакт по пути `artifact`. Аргументы выполняются из каталога манифеста без shell. Допустимые подстановки — `{artifact}`, `{version}`, `{versionCode}` для Google и `{buildNumber}` для Apple. Храните ключи и пароли в локальной системе подписи. Например, настройка для подписи AAB скриптом проекта выглядит так.

```json
{
  "artifact": "build/releases/App.aab",
  "build": {
    "argv": ["./scripts/build-store-release", "--version", "{version}", "--code", "{versionCode}", "--output", "{artifact}"]
  }
}
```

Если Google возвращает `requiresAutomaticReviewApproval`, Play ещё не сохранил черновик. После явного согласия владельца на возможную отправку ожидающих изменений на ревью повторите команду с `--allow-automatic-review`, без `--build`. Статус выпуска остаётся `draft`. [Правила Google Play](https://developers.google.com/android-publisher/concurrency-considerations)

## Проверка разработки

```sh
python3 -m unittest discover -s tests
```

Тесты используют временные проекты и имитацию API. Тестовый прогон не обращается к аккаунтам издателей.
